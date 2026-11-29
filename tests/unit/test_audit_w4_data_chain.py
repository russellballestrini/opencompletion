"""Regression tests for audit w4-data-chain fixes:
H15, H16, H17, H18, H19, H20, M25, M26, M29.
"""

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask
from flask_migrate import Migrate, downgrade

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import blob_store  # noqa: E402
import chain  # noqa: E402
import db_migrate  # noqa: E402
import provenance as P  # noqa: E402
from models import (  # noqa: E402
    Attachment,
    Blob,
    Message,
    Room,
    RoomCheckpoint,
    RoomEvent,
    db,
)

VERIFIER_JS = ROOT / "static" / "js" / "verify.js"


def _make_file_app(db_path):
    """Create a standalone Flask app bound to a file SQLite DB with Migrate."""
    flask_app = Flask(__name__)
    flask_app.config["TESTING"] = True
    flask_app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    flask_app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(flask_app)
    Migrate(flask_app, db, directory=str(ROOT / "migrations"))
    return flask_app


def _make_block(body, block_overrides=None, extra_lines=()):
    """Build a valid chained line + merkle proof block for testing verify_message."""
    line, digest = P.chain_line(body, None)
    hashes = [digest]
    for extra in extra_lines:
        _, h = P.chain_line(extra, hashes[-1])
        hashes.append(h)
    tree = P.MerkleTree.build(P.hash_leaf(bytes.fromhex(h)) for h in hashes)
    proof = P.proof_to_dict(tree.proof(0))
    block = {
        "messageId": body.get("messageId"),
        "event": digest,
        "line": line.decode("utf-8"),
        "contentSha256": body.get("contentSha256"),
        "proof": proof,
    }
    if block_overrides:
        block.update(block_overrides)
    return block, tree.root.hex()


def _run_js_verify_cases(tmp_path, message_cases=None, transcript_cases=None):
    """Execute static/js/verify.js under Node for parity testing."""
    node = shutil.which("node")
    if not node:
        if os.environ.get("GITHUB_ACTIONS"):
            pytest.fail("node is required to run static/js/verify.js")
        pytest.skip("node is required to run static/js/verify.js")
    runner = tmp_path / "run_w4_verify.js"
    runner.write_text(
        """
const fs = require('fs');
const verify = require(process.argv[2]);
(async () => {
    const payload = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
    const out = {messages: {}, transcripts: {}};
    for (const [name, c] of Object.entries(payload.messages || {})) {
        out.messages[name] = await verify.verifyMessage(c.content, c.block, c.root);
    }
    for (const [name, doc] of Object.entries(payload.transcripts || {})) {
        out.transcripts[name] = await verify.verifyTranscript(doc);
    }
    process.stdout.write(JSON.stringify(out));
})();
""",
        encoding="utf-8",
    )
    given = tmp_path / "w4_cases.json"
    given.write_text(
        json.dumps(
            {
                "messages": message_cases or {},
                "transcripts": transcript_cases or {},
            }
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, str(runner), str(VERIFIER_JS), str(given)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# H15 — Null-content / non-content-event verification bypass (Python + JS)
# ---------------------------------------------------------------------------


def test_h15_rejects_non_content_events_and_null_or_bad_inputs_in_parity(tmp_path):
    valid_words = "hello world"
    valid_hash = chain.sha256_text(valid_words)

    cases = {}

    # Valid content-bearing events should verify in both Python and JS
    for kind in ("user", "assistant", "edit", "restore"):
        block, root = _make_block(
            {"type": kind, "messageId": 7, "contentSha256": valid_hash}
        )
        cases[f"valid_{kind}"] = {
            "content": valid_words,
            "block": block,
            "root": root,
            "expect_ok": True,
            "expect_why": "verified",
        }

    # Valid fork event
    fork_block, fork_root = _make_block(
        {
            "type": "fork",
            "copied": [{"messageId": 42, "contentSha256": valid_hash}],
        },
        block_overrides={"messageId": 42, "contentSha256": valid_hash},
    )
    cases["valid_fork"] = {
        "content": valid_words,
        "block": fork_block,
        "root": fork_root,
        "expect_ok": True,
        "expect_why": "verified",
    }

    # Non-content event types must be rejected even with null content / matching messageId
    for kind in ("delete", "tool", "room_deleted", "attachment", "supersede", "custom"):
        block, root = _make_block({"type": kind, "messageId": 7})
        cases[f"non_content_{kind}_null"] = {
            "content": None,
            "block": block,
            "root": root,
            "expect_ok": False,
            "expect_why": "the event line does not record message words",
        }
        # Even if a non-content event carries a valid contentSha256
        block2, root2 = _make_block(
            {"type": kind, "messageId": 7, "contentSha256": valid_hash}
        )
        cases[f"non_content_{kind}_hash"] = {
            "content": valid_words,
            "block": block2,
            "root": root2,
            "expect_ok": False,
            "expect_why": "the event line does not record message words",
        }

    # Null content & null recorded digest on a user event (the original bypass)
    block, root = _make_block({"type": "user", "messageId": 7, "contentSha256": None})
    cases["user_null_content_null_digest"] = {
        "content": None,
        "block": block,
        "root": root,
        "expect_ok": False,
        "expect_why": "the words do not match the digest the chain recorded",
    }

    # Non-string content even when str(content) hashes to recorded digest
    num_hash = chain.sha256_text("123")
    block, root = _make_block(
        {"type": "user", "messageId": 7, "contentSha256": num_hash}
    )
    cases["non_string_int_content"] = {
        "content": 123,
        "block": block,
        "root": root,
        "expect_ok": False,
        "expect_why": "the words do not match the digest the chain recorded",
    }

    # Non-hex / uppercase / wrong-length contentSha256
    for label, bad_digest in (
        ("empty", ""),
        ("short", "a" * 63),
        ("upper", valid_hash.upper()),
        ("nonhex", "z" * 64),
    ):
        block, root = _make_block(
            {"type": "user", "messageId": 7, "contentSha256": bad_digest}
        )
        cases[f"bad_digest_{label}"] = {
            "content": valid_words,
            "block": block,
            "root": root,
            "expect_ok": False,
            "expect_why": "the words do not match the digest the chain recorded",
        }

    # Null / boolean / string messageId on non-fork event
    for label, bad_mid in (("null", None), ("bool", True), ("str", "7")):
        block, root = _make_block(
            {"type": "user", "messageId": bad_mid, "contentSha256": valid_hash}
        )
        cases[f"user_bad_mid_{label}"] = {
            "content": valid_words,
            "block": block,
            "root": root,
            "expect_ok": False,
            "expect_why": "the event line is about another message",
        }

    # Bool messageId trying to match integer 1 (in Python True == 1!)
    block, root = _make_block(
        {"type": "user", "messageId": 1, "contentSha256": valid_hash},
        block_overrides={"messageId": True},
    )
    cases["user_bool_matches_one"] = {
        "content": valid_words,
        "block": block,
        "root": root,
        "expect_ok": False,
        "expect_why": "the event line is about another message",
    }

    # Fork event with null/bool/missing messageId or missing copy
    for label, mid in (("null", None), ("bool", True), ("missing", 999)):
        block, root = _make_block(
            {
                "type": "fork",
                "copied": [{"messageId": 1, "contentSha256": valid_hash}],
            },
            block_overrides={"messageId": mid, "contentSha256": valid_hash},
        )
        cases[f"fork_bad_mid_{label}"] = {
            "content": valid_words,
            "block": block,
            "root": root,
            "expect_ok": False,
            "expect_why": "the event line is about another message",
        }

    # Check Python results
    for name, c in cases.items():
        ok, why = chain.verify_message(c["content"], c["block"], c["root"])
        assert (ok, why) == (c["expect_ok"], c["expect_why"]), name

    # Check JS parity on every single case + verifyTranscript entry.id mismatch
    same_text_block, same_root = _make_block(
        {"type": "user", "messageId": 10, "contentSha256": valid_hash}
    )
    transcript_cases = {
        "id_mismatch_same_content": {
            "$schema": "opencompletion-transcript/1",
            "chain": {"root": same_root, "chain": "1@0"},
            "messages": [
                {
                    "id": 11,  # disagrees with chain.messageId == 10
                    "username": "ada",
                    "role": "user",
                    "content": valid_words,
                    "chain": same_text_block,
                }
            ],
        },
        "id_null_transcript": {
            "$schema": "opencompletion-transcript/1",
            "chain": {"root": same_root, "chain": "1@0"},
            "messages": [
                {
                    "id": None,
                    "username": "ada",
                    "role": "user",
                    "content": valid_words,
                    "chain": same_text_block,
                }
            ],
        },
        "id_matches_transcript": {
            "$schema": "opencompletion-transcript/1",
            "chain": {"root": same_root, "chain": "1@0"},
            "messages": [
                {
                    "id": 10,
                    "username": "ada",
                    "role": "user",
                    "content": valid_words,
                    "chain": same_text_block,
                }
            ],
        },
    }

    js = _run_js_verify_cases(
        tmp_path,
        message_cases={
            name: {"content": c["content"], "block": c["block"], "root": c["root"]}
            for name, c in cases.items()
        },
        transcript_cases=transcript_cases,
    )
    for name, c in cases.items():
        got = js["messages"][name]
        assert (got["ok"], got["why"]) == (c["expect_ok"], c["expect_why"]), name

    assert js["transcripts"]["id_mismatch_same_content"]["verdict"] == "failed"
    assert (
        js["transcripts"]["id_mismatch_same_content"]["results"][0]["why"]
        == "the event line is about another message"
    )
    assert js["transcripts"]["id_null_transcript"]["verdict"] == "failed"
    assert js["transcripts"]["id_matches_transcript"]["verdict"] == "verified"


# ---------------------------------------------------------------------------
# H16 — Concurrency stale-read race in chain.evidence() and chain.proof()
# ---------------------------------------------------------------------------


def test_h16_evidence_rereads_events_after_concurrent_append_before_checkpoint(
    test_app, monkeypatch
):
    room = Room(name="race-room")
    db.session.add(room)
    db.session.commit()
    m1 = Message(username="ada", content="first", room_id=room.id)
    m2 = Message(username="ada", content="second", room_id=room.id)
    db.session.add_all([m1, m2])
    db.session.commit()
    chain.append(
        room.id,
        room.name,
        "user",
        messageId=m1.id,
        contentSha256=chain.sha256_text(m1.content),
    )

    real_checkpoint = chain.checkpoint

    def racy_checkpoint(rid):
        # Concurrent writer appends event seq 1 right before checkpoint runs!
        chain.append(
            rid,
            room.name,
            "user",
            messageId=m2.id,
            contentSha256=chain.sha256_text(m2.content),
        )
        return real_checkpoint(rid)

    monkeypatch.setattr(chain, "checkpoint", racy_checkpoint)

    ev = chain.evidence(room)
    assert ev is not None
    assert ev["uptoSeq"] == 1
    assert set(ev["messages"].keys()) == {m1.id, m2.id}
    for msg in (m1, m2):
        ok, why = chain.verify_message(msg.content, ev["messages"][msg.id], ev["root"])
        assert (ok, why) == (True, "verified")


def test_h16_proof_rereads_stale_events_and_orders_checkpoints_by_upto_seq(
    test_app, monkeypatch
):
    room = Room(name="proof-race")
    db.session.add(room)
    db.session.commit()
    h0 = chain.append(room.id, room.name, "user", messageId=1, contentSha256="a" * 64)
    h1 = chain.append(room.id, room.name, "user", messageId=2, contentSha256="b" * 64)
    key = chain.chain_of(room)

    # Create two checkpoints where the OLDER id covers upto_seq=1 and NEWER id covers upto_seq=0
    mark_hi = RoomCheckpoint(
        chain=key,
        room_id=room.id,
        upto_seq=1,
        root=P.session_root([h0, h1]),
    )
    db.session.add(mark_hi)
    db.session.commit()
    mark_lo = RoomCheckpoint(
        chain=key,
        room_id=room.id,
        upto_seq=0,
        root=P.session_root([h0]),
    )
    db.session.add(mark_lo)
    db.session.commit()
    assert mark_lo.id > mark_hi.id

    # Simulate stale first read of events() returning only seq 0
    real_events = chain.events
    calls = {"n": 0}

    def stale_first_events(k):
        calls["n"] += 1
        all_ev = real_events(k)
        return all_ev[:1] if calls["n"] == 1 else all_ev

    monkeypatch.setattr(chain, "events", stale_first_events)

    got = chain.proof(key, h0)
    assert got is not None
    assert got["checkpoint"]["upto_seq"] == 1
    assert got["checkpoint"]["root"] == mark_hi.root
    assert P.verify_proof(P.proof_from_dict(got["proof"]))
    assert calls["n"] == 2


# ---------------------------------------------------------------------------
# H17 — db_migrate.bring_up_to_date() leaves unstamped DBs strictly read-only
# ---------------------------------------------------------------------------


def test_h17_unstamped_db_is_not_mutated_by_create_all(tmp_path):
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE room (id INTEGER PRIMARY KEY, name TEXT)")
        con.execute("CREATE TABLE message (id INTEGER PRIMARY KEY, content TEXT)")

    flask_app = _make_file_app(db_path)
    line = db_migrate.bring_up_to_date(flask_app)
    assert line.startswith("[WARN]") and "no migration stamp" in line
    assert db_migrate.LAST["state"] == "unstamped"

    with sqlite3.connect(db_path) as con:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert tables == {"room", "message"}


# ---------------------------------------------------------------------------
# H18 — Downgrading 2026112501 or 2026111701 preserves AUTOINCREMENT & sequence
# ---------------------------------------------------------------------------


def test_h18_downgrades_preserve_autoincrement_and_sqlite_sequence(tmp_path):
    db_path = tmp_path / "seq.db"
    flask_app = _make_file_app(db_path)
    assert "new database created" in db_migrate.bring_up_to_date(flask_app)

    # Insert and delete rows so sqlite_sequence sits strictly above surviving max(id)
    with sqlite3.connect(db_path) as con:
        con.execute(
            "INSERT INTO room (id, name, is_private, is_archived, created_at, updated_at) "
            "VALUES (1, 'keep', 0, 0, '2026-11-25', 1)"
        )
        con.execute(
            "INSERT INTO room (id, name, is_private, is_archived, created_at, updated_at) "
            "VALUES (50, 'gone', 0, 0, '2026-11-25', 1)"
        )
        con.execute("DELETE FROM room WHERE id = 50")
        con.execute(
            "INSERT INTO message (id, username, content, room_id) "
            "VALUES (200, 'ada', 'gone', 1)"
        )
        # Delete ALL messages so surviving max(id) == 0 while prev_seq == 200
        con.execute("DELETE FROM message WHERE id = 200")
        seqs_before = dict(con.execute("SELECT name, seq FROM sqlite_sequence"))
        assert seqs_before["room"] == 50
        assert seqs_before["message"] == 200

    # Downgrade 2026112501 (drops message.created_at)
    with flask_app.app_context():
        downgrade(revision="2026112101")

    with sqlite3.connect(db_path) as con:
        msg_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='message'"
        ).fetchone()[0]
        assert "AUTOINCREMENT" in msg_sql.upper()
        msg_seq = con.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='message'"
        ).fetchone()[0]
        assert msg_seq >= 200
        con.execute(
            "INSERT INTO message (username, content, room_id) VALUES ('bo', 'next', 1)"
        )
        next_msg_id = con.execute("SELECT max(id) FROM message").fetchone()[0]
        assert next_msg_id == 201

    # Downgrade 2026111701 (drops room.creator_key)
    with flask_app.app_context():
        downgrade(revision="2026111201")

    with sqlite3.connect(db_path) as con:
        room_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='room'"
        ).fetchone()[0]
        assert "AUTOINCREMENT" in room_sql.upper()
        room_seq = con.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='room'"
        ).fetchone()[0]
        assert room_seq >= 50
        con.execute(
            "INSERT INTO room (name, is_private, is_archived, created_at, updated_at) "
            "VALUES ('after', 0, 0, '2026-11-25', 2)"
        )
        next_room_id = con.execute("SELECT max(id) FROM room").fetchone()[0]
        assert next_room_id == 51


# ---------------------------------------------------------------------------
# H19 — Blob store TOCTOU races
# ---------------------------------------------------------------------------


def test_h19_blob_put_handles_concurrent_insert_without_integrity_error(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "blobs.db"
    flask_app = _make_file_app(db_path)
    with flask_app.app_context():
        db.create_all()
        data = b"concurrent bytes"
        digest = blob_store.store.put(data)
        db.session.commit()

        # Simulate a true TOCTOU race: pre-check misses while row is already in DB,
        # so SqliteBlobStore.put() hits ON CONFLICT (sha256) DO NOTHING cleanly.
        real_query = db.session.query

        class _MissQuery:
            def filter_by(self, **kw):
                return self

            def first(self):
                return None

        monkeypatch.setattr(
            db.session,
            "query",
            lambda *a, **k: (
                _MissQuery() if a == (Blob.sha256,) else real_query(*a, **k)
            ),
        )
        assert blob_store.store.put(data) == digest
        db.session.commit()
        assert Blob.query.filter_by(sha256=digest).count() == 1
        assert blob_store.store.get(digest) == data

        # Also verify another connection inserting before put() works cleanly
        monkeypatch.undo()
        data2 = b"racy upload"
        expected2 = __import__("hashlib").sha256(data2).hexdigest()
        with sqlite3.connect(db_path) as con:
            con.execute(
                "INSERT INTO blob (sha256, size, data, created_at) "
                "VALUES (?, ?, ?, '2026-11-25 00:00:00')",
                (expected2, len(data2), data2),
            )
            con.commit()
        assert blob_store.store.put(data2) == expected2
        db.session.commit()
        assert Blob.query.filter_by(sha256=expected2).count() == 1


def test_h19_delete_room_attachments_atomic_orphan_cleanup_and_reput(test_app):
    r1 = Room(name="r1")
    r2 = Room(name="r2")
    db.session.add_all([r1, r2])
    db.session.commit()

    a1 = blob_store.save_attachment(r1.id, b"only-r1", "a.txt", "text/plain", "ada")
    shared1 = blob_store.save_attachment(r1.id, b"shared", "s.txt", "text/plain", "ada")
    shared2 = blob_store.save_attachment(r2.id, b"shared", "s.txt", "text/plain", "bo")
    assert shared1.sha256 == shared2.sha256

    # Load blobs into session identity map before deletion
    assert blob_store.store.get(a1.sha256) == b"only-r1"
    assert blob_store.store.get(shared1.sha256) == b"shared"

    blob_store.delete_room_attachments(r1.id)
    db.session.commit()

    assert Attachment.query.filter_by(room_id=r1.id).count() == 0
    assert db.session.get(Blob, a1.sha256) is None
    assert db.session.get(Blob, shared1.sha256) is not None

    # Re-uploading the deleted bytes in the same session still re-inserts the blob
    re_digest = blob_store.store.put(b"only-r1")
    db.session.commit()
    assert re_digest == a1.sha256
    assert blob_store.store.get(re_digest) == b"only-r1"


# ---------------------------------------------------------------------------
# H20 — Room.forked_from_id FK has ondelete="SET NULL"
# ---------------------------------------------------------------------------


def test_h20_room_forked_from_fk_ondelete_set_null(tmp_path):
    fks = list(Room.__table__.c.forked_from_id.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "room.id"
    assert fks[0].ondelete == "SET NULL"

    db_path = tmp_path / "fk.db"
    flask_app = _make_file_app(db_path)
    with flask_app.app_context():
        db.create_all()

    with sqlite3.connect(db_path) as con:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(
            "INSERT INTO room (id, name, is_private, is_archived, created_at, updated_at) "
            "VALUES (1, 'orig', 0, 0, '2026-11-25', 1)"
        )
        con.execute(
            "INSERT INTO room (id, name, is_private, is_archived, created_at, updated_at, forked_from_id) "
            "VALUES (2, 'forked', 0, 0, '2026-11-25', 1, 1)"
        )
        con.execute("DELETE FROM room WHERE id = 1")
        forked_from = con.execute(
            "SELECT forked_from_id FROM room WHERE id = 2"
        ).fetchone()[0]
        assert forked_from is None


# ---------------------------------------------------------------------------
# M25 — backup_sqlite() atomic 0o600 creation & partial file cleanup
# ---------------------------------------------------------------------------


def test_m25_backup_sqlite_atomic_mode_unique_suffix_and_cleanup_on_error(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "app.db"
    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        con.execute("INSERT INTO t VALUES (1)")

    fake_db = SimpleNamespace(
        engine=SimpleNamespace(
            url=SimpleNamespace(drivername="sqlite", database=str(db_path))
        )
    )

    observed_modes = []
    real_connect = sqlite3.connect

    def checking_connect(target, *args, **kwargs):
        if str(target).endswith(".bak"):
            observed_modes.append(os.stat(target).st_mode & 0o777)
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(db_migrate.sqlite3, "connect", checking_connect)

    # First backup uses default name and was ALREADY 0o600 before sqlite3.connect opened it
    first = db_migrate.backup_sqlite(fake_db, "rev1")
    assert first == f"{db_path}.before-rev1.bak"
    assert observed_modes == [0o600]
    assert os.stat(first).st_mode & 0o777 == 0o600

    # Calling again in the same second retries with unique suffixes without overwriting
    monkeypatch.setattr(db_migrate.time, "time", lambda: 1700000000)
    second = db_migrate.backup_sqlite(fake_db, "rev1")
    third = db_migrate.backup_sqlite(fake_db, "rev1")
    assert len({first, second, third}) == 3
    for path in (first, second, third):
        assert os.path.isfile(path)
        assert os.stat(path).st_mode & 0o777 == 0o600

    # On failure during backup, partial destination file is unlinked
    class FailingConn:
        def backup(self, target):
            raise sqlite3.OperationalError("disk full")

        def close(self):
            pass

    def failing_connect(target, *args, **kwargs):
        if str(target) == str(db_path):
            return FailingConn()
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(db_migrate.sqlite3, "connect", failing_connect)
    before_files = set(tmp_path.iterdir())
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        db_migrate.backup_sqlite(fake_db, "rev2")
    assert set(tmp_path.iterdir()) == before_files


# ---------------------------------------------------------------------------
# M26 — Concurrent writes to OPENCOMPLETION_CHAIN_MIRROR stay ordered & whole
# ---------------------------------------------------------------------------


def test_m26_mirror_concurrent_writes_not_reordered_or_interleaved(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "mirror.db"
    mirror_dir = tmp_path / "mirror"
    monkeypatch.setenv("OPENCOMPLETION_CHAIN_MIRROR", str(mirror_dir))

    flask_app = _make_file_app(db_path)
    with flask_app.app_context():
        db.create_all()
        room = Room(name="concurrent")
        db.session.add(room)
        db.session.commit()
        room_id = room.id
        room_name = room.name

    errors = []
    barrier = threading.Barrier(6)

    def worker(worker_idx):
        with flask_app.app_context():
            barrier.wait()
            for n in range(5):
                try:
                    digest = chain.append(
                        room_id,
                        room_name,
                        "user",
                        messageId=worker_idx * 100 + n + 1,
                        payload="x" * 4096,
                        contentSha256="a" * 64,
                    )
                    assert digest is not None
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
            db.session.remove()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    (mirrored,) = list(mirror_dir.glob("opencompletion-*.jsonl"))
    raw_lines = mirrored.read_bytes().splitlines()
    assert len(raw_lines) == 30
    seqs = [json.loads(line)["seq"] for line in raw_lines]
    assert seqs == list(range(30))
    verdict = P.verify_lines(raw_lines)
    assert verdict["state"] == P.OPEN and verdict["breaks"] == 0


def test_m26_mirror_loops_on_short_os_write_and_uses_flock(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCOMPLETION_CHAIN_MIRROR", str(tmp_path))
    flocks = []
    real_flock = fcntl.flock
    real_write = os.write

    def spy_flock(fd, op):
        flocks.append(op)
        return real_flock(fd, op)

    def short_write(fd, data):
        # Write at most 7 bytes per syscall to prove loop completes full payload
        return real_write(fd, bytes(data[:7]))

    monkeypatch.setattr(chain.fcntl, "flock", spy_flock)
    monkeypatch.setattr(chain.os, "write", short_write)

    line = b'{"type":"user","seq":0,"hash":"' + b"0" * 64 + b'"}'
    chain._mirror("1@2026-11-29", line)

    assert flocks == [fcntl.LOCK_EX, fcntl.LOCK_UN]
    (mirrored,) = list(tmp_path.glob("opencompletion-*.jsonl"))
    assert mirrored.read_bytes() == line + b"\n"


# ---------------------------------------------------------------------------
# M29 — chain.verify() verifies RoomEvent.hash / seq & missing/moved/deleted rows
# ---------------------------------------------------------------------------


def test_m29_verify_detects_tampered_row_hash_and_seq(test_app):
    room = Room(name="integrity")
    db.session.add(room)
    db.session.commit()
    m1 = Message(username="ada", content="hello", room_id=room.id)
    db.session.add(m1)
    db.session.commit()
    chain.append(
        room.id,
        room.name,
        "user",
        messageId=m1.id,
        contentSha256=chain.sha256_text(m1.content),
    )
    key = chain.chain_of(room)
    assert chain.verify(key)["ok"] is True

    # Tamper RoomEvent.hash without touching RoomEvent.line
    ev = RoomEvent.query.filter_by(chain=key).one()
    orig_hash = ev.hash
    ev.hash = "0" * 64
    db.session.commit()
    report = chain.verify(key)
    assert report["ok"] is False
    assert report["row_mismatches"] == [0]

    # Restore hash, then tamper e.seq inside body vs row (row seq=0, body seq=9 -> caught too)
    ev.hash = orig_hash
    # Re-chain a line with body["seq"] = 99 while DB row has seq = 0
    body = json.loads(ev.line)
    body["seq"] = 99
    new_line, new_digest = P.chain_line(body, None)
    ev.line = new_line.decode("utf-8")
    ev.hash = new_digest
    db.session.commit()
    report2 = chain.verify(key)
    assert report2["ok"] is False
    assert report2["row_mismatches"] == [0]


def test_m29_verify_flags_hard_deleted_moved_and_unchained_soft_deleted_messages(
    test_app,
):
    r1 = Room(name="live-room")
    r2 = Room(name="other-room")
    db.session.add_all([r1, r2])
    db.session.commit()

    m_hard = Message(username="ada", content="hard deleted", room_id=r1.id)
    m_moved = Message(username="ada", content="moved", room_id=r1.id)
    m_stealth = Message(username="ada", content="stealth soft deleted", room_id=r1.id)
    m_legit = Message(username="ada", content="legit deleted", room_id=r1.id)
    db.session.add_all([m_hard, m_moved, m_stealth, m_legit])
    db.session.commit()

    for m in (m_hard, m_moved, m_stealth, m_legit):
        chain.append(
            r1.id,
            r1.name,
            "user",
            messageId=m.id,
            contentSha256=chain.sha256_text(m.content),
        )

    # Legitimately delete m_legit (with a chain delete event)
    m_legit.deleted_at = int(time.time())
    db.session.commit()
    chain.append(r1.id, r1.name, "delete", messageId=m_legit.id)

    key = chain.chain_of(r1)
    assert chain.verify(key)["ok"] is True

    # 1) Hard-delete m_hard directly from DB
    hard_id = m_hard.id
    db.session.delete(m_hard)
    db.session.commit()

    # 2) Move m_moved to another room
    m_moved.room_id = r2.id
    db.session.commit()

    # 3) Soft-delete m_stealth directly without a chain delete event
    m_stealth.deleted_at = int(time.time())
    db.session.commit()

    report = chain.verify(key)
    assert report["ok"] is False
    assert set(report["content_mismatches"]) == {hard_id, m_moved.id, m_stealth.id}
    assert m_legit.id not in report["content_mismatches"]
