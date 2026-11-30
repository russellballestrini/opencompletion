"""A room's history as an append-only, hash-chained, Merkle-rooted log.

Every event in a room is one unfirehose-chain-v1 line (provenance.py,
vendored from uncloseai-cli: the rule unfirehose & arborist verify too),
hash-linked to the room's previous event & kept in RoomEvent, insert-only:

    user        a person's message (its sha256, never its words)
    tool        a tool call's result, as the model was handed it, chained
                BEFORE the reply that cites it (resultSha256, status, error)
    assistant   a model's reply, naming the tool events it sat beside
    edit        a message changed in place; delete: one removed (its row
                stays, hidden); restore: a deleted one put back, with the
                digest of the words that returned
    supersede   an edit & resend: the revision & the messages it hid
    fork        the first event of a forked room: where it came from
    attachment  a file a message carries (its blob's sha256)
    room_instructions  a room's shared brief changed (instructionsSha256, by, byUserId)
    room_share  a room's unlisted read-only share link created or revoked (action, by, byUserId)
    room_deleted  the room is gone; its chain stays (forensics)

Lines carry digests, not text, so a chain can be shared or witnessed
without the conversation. A RoomCheckpoint is a merkle-v1 root over a
chain's event hashes, so one event can be proved without the rest.
fox, 2026-11-02: a model said a 404 repo was live; its tool's 404 is now
evidence chained before the claim, & a chain outlives its room so abuse
of our system can be looked into.

A chain is one room's life, `<room id>@<created_at>`: until migration
2026111201 (AUTOINCREMENT) SQLite gave a deleted room's id to the next
room, which starts its own chain.

Best effort, never in the way: a failure to chain logs & the action it
records goes on. Callers commit their own change first (append commits).
OPENCOMPLETION_CHAIN_MIRROR names a directory each line is also appended
to (<dir>/opencompletion-<chain>.jsonl), for an outside witness such as
unfirehose's ingester.
"""

import fcntl
import hashlib
import json
import os
import re
import threading
import weakref
from datetime import datetime, timezone

from flask import has_app_context
from sqlalchemy.exc import IntegrityError

import provenance as P
from models import Message, Room, RoomCheckpoint, RoomEvent, db

SCHEMA = "opencompletion-room/1"
ATTEMPTS = 5  # two writers racing for one seq: the loser re-reads the head
CONTENT_EVENT_TYPES = frozenset({"user", "assistant", "edit", "restore", "fork"})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_build = {}
_chain_locks_guard = threading.Lock()
_chain_locks = weakref.WeakValueDictionary()


class _LockHandle:
    __slots__ = ("lock", "__weakref__")

    def __init__(self):
        self.lock = threading.Lock()


def _chain_lock(chain):
    with _chain_locks_guard:
        handle = _chain_locks.get(chain)
        if handle is None:
            handle = _LockHandle()
            _chain_locks[chain] = handle
        return handle


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def sha256_text(text):
    """sha256 hex of text, or None for no text."""
    if text is None:
        return None
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def build_commit():
    """The commit we run from, as /version reports it."""
    if "commit" not in _build:
        try:
            from routes.status import running_commit

            _build["commit"] = running_commit(
                os.path.dirname(os.path.abspath(__file__))
            )["commit"]
        except Exception:  # noqa: BLE001 — a chain line goes on without it
            _build["commit"] = None
    return _build["commit"]


def chain_of(room):
    """The chain key of a room's life: `<id>@<created_at>`."""
    created = room.created_at.isoformat() if room.created_at else "0"
    return f"{room.id}@{created}"


def current_chain(room_id):
    """The chain of the room that holds `room_id` now, or None."""
    room = db.session.get(Room, room_id) if room_id is not None else None
    return chain_of(room) if room else None


def _head(chain):
    return RoomEvent.query.filter_by(chain=chain).order_by(RoomEvent.seq.desc()).first()


def _safe_rollback():
    """Roll back the active session when inside a Flask app context."""
    if not has_app_context():
        return
    try:
        db.session.rollback()
    except Exception:  # noqa: BLE001 — evidence, never an outage
        pass


def append(room_id, room_name, kind, **fields):
    """Chain one event into a room's history; its hash, or None when it
    couldn't be (logged). `fields` go into the hashed line as they are."""
    try:
        chain = current_chain(room_id)
    except Exception as e:  # noqa: BLE001 — evidence, never an outage
        _safe_rollback()
        print(f"[WARN] chain: {kind} event for room {room_id} not chained: {e}")
        return None
    if not chain:
        return None
    lock_handle = _chain_lock(chain)
    with lock_handle.lock:
        for _ in range(ATTEMPTS):
            try:
                if current_chain(room_id) != chain:
                    return None
                head = _head(chain)
                seq = head.seq + 1 if head else 0
                body = {
                    "$schema": SCHEMA,
                    "type": kind,
                    "timestamp": datetime.now(timezone.utc).isoformat(
                        timespec="milliseconds"
                    ),
                    "chain": chain,
                    "room": room_name,
                    "roomId": room_id,
                    "seq": seq,
                    "build": build_commit(),
                    **P.version_fields(),
                    **fields,
                }
                line, digest = P.chain_line(
                    body, head.hash if head else None, default=str
                )
                db.session.add(
                    RoomEvent(
                        chain=chain,
                        room_id=room_id,
                        room_name=room_name or "",
                        seq=seq,
                        type=kind,
                        message_id=fields.get("messageId"),
                        line=line.decode("utf-8"),
                        hash=digest,
                    )
                )
                db.session.commit()
            except IntegrityError:
                _safe_rollback()  # another writer took this seq: retry
                continue
            except Exception as e:  # noqa: BLE001 — evidence, never an outage
                _safe_rollback()
                print(f"[WARN] chain: {kind} event for room {room_id} not chained: {e}")
                return None
            _mirror(chain, line)
            return digest
    print(f"[WARN] chain: {kind} event for room {room_id} lost {ATTEMPTS} races")
    return None


def _mirror(chain, line):
    folder = os.environ.get("OPENCOMPLETION_CHAIN_MIRROR", "").strip()
    if not folder:
        return
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        name = re.sub(r"[^0-9A-Za-z@._-]", "_", chain)
        path = os.path.join(folder, f"opencompletion-{name}.jsonl")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                payload = line + b"\n"
                view = memoryview(payload)
                written = 0
                while written < len(payload):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError("short write to chain mirror")
                    written += n
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    except OSError as e:
        print(f"[WARN] chain mirror: {e}")


def events(chain):
    """A chain's events, oldest first."""
    return RoomEvent.query.filter_by(chain=chain).order_by(RoomEvent.seq).all()


def checkpoint(room_id):
    """A merkle-v1 root over the room's event hashes so far, kept; the
    RoomCheckpoint, or None for a room with no events."""
    try:
        chain = current_chain(room_id)
        chained = events(chain) if chain else []
        if not chained:
            return None
        mark = RoomCheckpoint(
            chain=chain,
            room_id=room_id,
            upto_seq=chained[-1].seq,
            root=P.session_root(e.hash for e in chained),
        )
        db.session.add(mark)
        db.session.commit()
        return mark
    except Exception as e:  # noqa: BLE001
        _safe_rollback()
        print(f"[WARN] chain: no checkpoint for room {room_id}: {e}")
        return None


def proof(chain, event_hash):
    """A merkle-v1 inclusion proof for one event against the chain's latest
    checkpoint that covers it: {"proof", "checkpoint"}, or None."""
    chained = events(chain)
    index = next((i for i, e in enumerate(chained) if e.hash == event_hash), None)
    if index is None:
        return None
    mark = (
        RoomCheckpoint.query.filter(
            RoomCheckpoint.chain == chain,
            RoomCheckpoint.upto_seq >= chained[index].seq,
        )
        .order_by(RoomCheckpoint.upto_seq.desc(), RoomCheckpoint.id.desc())
        .first()
    )
    if not mark:
        return None
    if mark.upto_seq > chained[-1].seq:
        chained = events(chain)
    covered = [e.hash for e in chained if e.seq <= mark.upto_seq]
    if len(covered) != mark.upto_seq + 1:
        chained = events(chain)
        covered = [e.hash for e in chained if e.seq <= mark.upto_seq]
        if len(covered) != mark.upto_seq + 1:
            return None
    if event_hash not in covered:
        return None
    tree = P.MerkleTree.build(P.hash_leaf(bytes.fromhex(h)) for h in covered)
    if tree.root.hex() != mark.root:
        return None
    return {
        "proof": P.proof_to_dict(tree.proof(covered.index(event_hash))),
        "checkpoint": {"upto_seq": mark.upto_seq, "root": mark.root},
    }


def verify(chain):
    """A chain checked: the line rule & links (ChainState), seq order, row
    integrity, every checkpoint's root, &, while its room lives, its messages
    against the digests their events recorded (a direct database edit shows)."""
    chained = events(chain)
    report = P.verify_lines(e.line.encode("utf-8") for e in chained)
    report["chain"] = chain
    report["room"] = chained[-1].room_name if chained else None
    report["seq_gaps"] = [e.seq for i, e in enumerate(chained) if e.seq != i]
    row_mismatches = []
    verified_hashes = []
    for e in chained:
        split = P.split_chained_line(e.line.encode("utf-8"))
        if split is None:
            row_mismatches.append(e.seq)
            verified_hashes.append(None)
            continue
        preimage, claimed = split
        computed = P.line_hash(preimage)
        try:
            body = json.loads(preimage)
        except ValueError:
            body = None
        body_seq = body.get("seq") if isinstance(body, dict) else None
        if (
            e.hash != computed
            or claimed != computed
            or not _is_int(body_seq)
            or e.seq != body_seq
        ):
            row_mismatches.append(e.seq)
        verified_hashes.append(computed)
    report["row_mismatches"] = row_mismatches
    bad_marks = []
    for mark in RoomCheckpoint.query.filter_by(chain=chain).all():
        covered = verified_hashes[: mark.upto_seq + 1]
        if (
            len(covered) != mark.upto_seq + 1
            or any(h is None for h in covered)
            or P.session_root(covered) != mark.root
        ):
            bad_marks.append(mark.upto_seq)
    report["bad_checkpoints"] = bad_marks
    room_id = chained[0].room_id if chained else None
    alive = room_id is not None and current_chain(room_id) == chain
    report["room_alive"] = alive
    report["content_mismatches"] = (
        _content_mismatches(chained, room_id) if alive else []
    )
    report["ok"] = (
        report["state"] in (P.OPEN, P.VERIFIED)
        and not report["seq_gaps"]
        and not row_mismatches
        and not bad_marks
        and not report["content_mismatches"]
    )
    return report


def _latest(chained):
    """messageId -> (RoomEvent, contentSha256) of the last event to record
    each message's words (user, assistant, edit, restore, or a fork's
    copy); a delete forgets it until a restore records it again."""
    latest = {}
    for e in chained:
        try:
            body = json.loads(e.line)
        except ValueError:
            continue
        kind = body.get("type")
        if kind in ("user", "assistant", "edit", "restore") and body.get("messageId"):
            latest[body["messageId"]] = (e, body.get("contentSha256"))
        elif kind == "fork":
            for copy in body.get("copied") or []:
                latest[copy["messageId"]] = (e, copy.get("contentSha256"))
        elif kind == "delete" and body.get("messageId"):
            latest.pop(body["messageId"], None)
    return latest


def _content_mismatches(chained, room_id):
    """Ids of the room's messages whose row is missing, moved to another
    room, soft-deleted without a chain delete event, or whose words no
    longer match the last digest chained for them."""
    latest = {mid: digest for mid, (_, digest) in _latest(chained).items()}
    mismatched = []
    for message_id, digest in latest.items():
        message = db.session.get(Message, message_id)
        if (
            message is None
            or message.room_id != room_id
            or message.deleted_at is not None
            or sha256_text(message.content) != digest
        ):
            mismatched.append(message_id)
    return mismatched


def evidence(room):
    """What a room's transcript carries so a reader can check it without
    us: the chain's root (a checkpoint, made now if the newest events
    lack one) & per message its event line (digests only) & a merkle-v1
    proof of that line under the root. None for a room with no chain.
    fox, 2026-11-02: downloads are Merkle-backed."""
    key = chain_of(room)
    chained = events(key)
    if not chained:
        return None
    mark = (
        RoomCheckpoint.query.filter_by(chain=key)
        .order_by(RoomCheckpoint.upto_seq.desc(), RoomCheckpoint.id.desc())
        .first()
    )
    made_checkpoint = False
    if mark is None or mark.upto_seq < chained[-1].seq:
        new_mark = checkpoint(room.id)
        if new_mark is not None:
            mark = new_mark
            made_checkpoint = True
    if mark is None:
        return None
    if made_checkpoint or mark.upto_seq > chained[-1].seq:
        chained = events(key)
    covered = [e.hash for e in chained if e.seq <= mark.upto_seq]
    if len(covered) != mark.upto_seq + 1:
        chained = events(key)
        covered = [e.hash for e in chained if e.seq <= mark.upto_seq]
        if len(covered) != mark.upto_seq + 1:
            return None
    tree = P.MerkleTree.build(P.hash_leaf(bytes.fromhex(h)) for h in covered)
    if tree.root.hex() != mark.root:
        return None
    where = {h: i for i, h in enumerate(covered)}
    messages = {}
    for message_id, (event, digest) in _latest(chained).items():
        if event.hash in where:
            messages[message_id] = {
                "messageId": message_id,
                "event": event.hash,
                "line": event.line,
                "contentSha256": digest,
                "proof": P.proof_to_dict(tree.proof(where[event.hash])),
            }
    return {
        "chain": key,
        "root": mark.root,
        "uptoSeq": mark.upto_seq,
        "rule": P.version_fields(),
        "messages": messages,
    }


def verify_message(content, block, root=None):
    """(ok, why) for one transcript message & its `chain` block, using only
    the shared provenance code, as any reader can: its words hash to the
    digest its event line recorded, the line hashes to its hash, & the
    proof leads from that hash to the root (`root`, when given, must be
    the root the reader trusts, e.g. from chain.jsonl or a witness)."""
    if not block:
        return False, "not chained"
    if not isinstance(block, dict):
        return False, "the chain block is malformed"
    line = block.get("line")
    event = block.get("event")
    if not isinstance(line, str) or not isinstance(event, str):
        return False, "the chain block is malformed"
    split = P.split_chained_line(line.encode("utf-8"))
    # Hashed afresh: the hash a line carries in its tail is only a claim
    # (a line rewritten around new words still carries the old one).
    if split is None or not (P.line_hash(split[0]) == split[1] == event):
        return False, "the event line does not hash to its event"
    try:
        body = json.loads(split[0])
    except ValueError:
        return False, "the chain block is malformed"
    if not isinstance(body, dict):
        return False, "the chain block is malformed"
    event_type = body.get("type")
    if event_type not in CONTENT_EVENT_TYPES:
        return False, "the event line does not record message words"
    block_mid = block.get("messageId")
    if event_type == "fork":  # a fork's event records every copy
        copied = body.get("copied")
        if not _is_int(block_mid) or not isinstance(copied, list):
            return False, "the event line is about another message"
        copy = next(
            (
                c
                for c in copied
                if isinstance(c, dict)
                and _is_int(c.get("messageId"))
                and c.get("messageId") == block_mid
            ),
            None,
        )
        if copy is None:
            return False, "the event line is about another message"
        recorded = copy.get("contentSha256")
    else:
        body_mid = body.get("messageId")
        if not (_is_int(body_mid) and _is_int(block_mid) and body_mid == block_mid):
            return False, "the event line is about another message"
        recorded = body.get("contentSha256")
    if (
        not isinstance(recorded, str)
        or not _HEX64.match(recorded)
        or recorded != block.get("contentSha256")
        or not isinstance(content, str)
        or sha256_text(content) != recorded
    ):
        return False, "the words do not match the digest the chain recorded"
    try:
        proof = P.proof_from_dict(block["proof"])
        if proof.leaf != P.hash_leaf(bytes.fromhex(event)):
            return False, "the proof is for another event"
        if not P.verify_proof(proof):
            return False, "the proof does not lead to its root"
    except (KeyError, TypeError, ValueError):
        return False, "the chain block is malformed"
    if root is not None and proof.root.hex() != root:
        return False, "the proof leads to another root"
    return True, "verified"


def chains():
    """Every chain, rooms long deleted included, oldest room first."""
    return [
        r[0]
        for r in db.session.query(RoomEvent.chain, db.func.min(RoomEvent.id))
        .group_by(RoomEvent.chain)
        .order_by(db.func.min(RoomEvent.id))
    ]
