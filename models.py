from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.engine import Engine
import sqlite3
from datetime import datetime, timedelta, timezone
import time
import uuid

try:
    import tiktoken

    TIKTOKEN_AVAILABLE = True
except Exception:
    TIKTOKEN_AVAILABLE = False
    tiktoken = None

import json


def utcnow():
    """Now in UTC as a naive datetime, the form our DateTime columns hold.

    datetime.utcnow() is deprecated (removal scheduled); this is its exact
    replacement, so stored values & comparisons are unchanged.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def epoch_now():
    """Now as integer Unix seconds (Room.updated_at)."""
    return int(time.time())


db = SQLAlchemy()


@event.listens_for(Engine, "connect")
def _sqlite_pragmas(dbapi_connection, _record):
    """WAL lets chats keep reading while a large upload is written (default
    journaling locks readers out for the write); NORMAL sync is safe under
    WAL & skips an fsync per commit. A :memory: database ignores WAL."""
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


class User(db.Model):
    """User model for authentication and ownership"""

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    display_name = db.Column(db.String(50), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    last_login = db.Column(db.DateTime, default=utcnow, nullable=False)

    # Relationships
    owned_rooms = db.relationship(
        "Room", backref="owner", lazy="dynamic", foreign_keys="Room.owner_id"
    )

    def __repr__(self):
        return f"<User {self.display_name} ({self.email})>"


class OTPToken(db.Model):
    """One-Time Password tokens for email authentication"""

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), nullable=False, index=True)
    otp_code = db.Column(db.String(6), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used = db.Column(db.Boolean, default=False, nullable=False)

    def __init__(self, email, otp_code, expiration_minutes=10):
        self.email = email
        self.otp_code = otp_code
        self.created_at = utcnow()
        self.expires_at = self.created_at + timedelta(minutes=expiration_minutes)
        self.used = False

    def is_valid(self):
        """Check if the OTP is still valid (not used and not expired)"""
        return not self.used and utcnow() < self.expires_at

    def __repr__(self):
        return f"<OTPToken {self.email} expires_at={self.expires_at}>"


class Room(db.Model):
    # AUTOINCREMENT on SQLite: a deleted room's id is never given to a new
    # one (exports, links & chain lines name rooms by id; migration
    # 2026111201). Message, Attachment & Sandbox likewise.
    __table_args__ = {"sqlite_autoincrement": True}

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), nullable=False, unique=True)
    title = db.Column(db.String(128), nullable=True)
    active_users = db.Column(db.Text, default="")  # Store as a comma-separated string
    inactive_users = db.Column(db.Text, default="")  # Store as a comma-separated string
    is_private = db.Column(db.Boolean, default=False, nullable=False, index=True)
    is_archived = db.Column(db.Boolean, default=False, nullable=False, index=True)
    owner_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=True, index=True
    )
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.Integer, default=epoch_now, nullable=False)
    forked_from_id = db.Column(
        db.Integer, db.ForeignKey("room.id", ondelete="SET NULL"), nullable=True
    )
    # A guest's room: sha256 of the key kept in the session of the browser
    # that made it (auth.guest_room_key), which may archive or delete it &
    # claims it on signing in. Never set once a room has an owner.
    creator_key = db.Column(db.String(64), nullable=True, index=True)
    # Optional per-room system instructions ("Room Brief") layered beside our
    # base harness guidance. Visible to everyone in the room & copied on fork.
    instructions = db.Column(db.Text, nullable=True)
    # Optional unlisted read-only share link token (/s/<share_token>). Never
    # copied on fork; revoking clears it back to None.
    share_token = db.Column(db.String(64), nullable=True, unique=True, index=True)
    share_created_at = db.Column(db.Integer, nullable=True)

    def add_user(self, username):
        active_users = set(self.active_users.split(",")) if self.active_users else set()
        inactive_users = (
            set(self.inactive_users.split(",")) if self.inactive_users else set()
        )

        # Move from inactive to active if necessary
        if username in inactive_users:
            inactive_users.discard(username)

        active_users.add(username)
        self.active_users = ",".join(sorted(active_users))
        self.inactive_users = ",".join(sorted(inactive_users))

    def remove_user(self, username):
        active_users = set(self.active_users.split(",")) if self.active_users else set()
        inactive_users = (
            set(self.inactive_users.split(",")) if self.inactive_users else set()
        )

        if username in active_users:
            active_users.discard(username)
            inactive_users.add(username)  # Move to inactive users

        self.active_users = ",".join(sorted(active_users))
        self.inactive_users = ",".join(sorted(inactive_users))

    def get_active_users(self):
        return self.active_users.split(",") if self.active_users else []

    def get_inactive_users(self):
        return self.inactive_users.split(",") if self.inactive_users else []


class UserSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.String(128), unique=True, nullable=False)
    username = db.Column(db.String(128))
    room_name = db.Column(db.String(128))
    room_id = db.Column(db.Integer)


class Message(db.Model):
    """One message in a room.

    Edit & resend never deletes: the edited message & everything after it
    stay as rows, hidden by `superseded_by_id` (the revision that replaced
    them), & the revision names what it revises in `revision_of_id`. So
    every version of a conversation is kept as a tree of branches: a
    revision's hidden branch is the rows superseded by it, starting at its
    revision_of_id (earlier_versions(); chat's version pager shows them).
    Delete never deletes either: a deleted message stays as a row marked
    `deleted_at` & `deleted_by`, gone for every reader until someone
    restores it (app.handle_restore_message). Only deleting its room
    removes a row. Read a room through Message.visible().
    """

    __table_args__ = {"sqlite_autoincrement": True}

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(128), nullable=False)
    content = db.Column(db.Text, nullable=False)
    token_count = db.Column(db.Integer)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), nullable=False)
    superseded_by_id = db.Column(db.Integer, index=True)
    revision_of_id = db.Column(db.Integer)
    # Deleted (Unix seconds) & by whom (the name they joined under), until
    # restored: both empty for a message in its conversation.
    deleted_at = db.Column(db.Integer)
    deleted_by = db.Column(db.String(128))
    # A model's thinking, kept beside its reply (shown collapsed above it) &
    # never sent back to a model as history.
    thinking = db.Column(db.Text)
    # What a reply's tools did (tools/, docs/TOOLS.md), as JSON: a list of
    # {tool, label, where, asker, status, sources, error}, shown above it.
    tool_trail = db.Column(db.Text)
    # While a reply waits on a long tool (a delegate), where to pick it up
    # after a restart, as JSON (app.chat_gpt's checkpoint): the run in its
    # sandbox, the tool calls of that round & the conversation so far.
    # Cleared when the round ends; app.resume_interrupted_replies reads it.
    resume_state = db.Column(db.Text)
    # When it was written (Unix seconds): a person's message as it is sent,
    # a reply as it starts; our page shows it (migration 2026112501, none
    # on older rows).
    created_at = db.Column(db.Float, default=time.time)

    @classmethod
    def visible(cls, room_id):
        """A room's current conversation: no superseded branches, no
        deleted messages."""
        return cls.query.filter_by(
            room_id=room_id, superseded_by_id=None, deleted_at=None
        )

    def earlier_versions(self):
        """The branches this message's edits replaced, oldest first: each a
        list of rows, the version as it was & everything said after it. A
        version itself edited again leads one further back. A message
        deleted before its branch was replaced stays out."""
        branches, current = [], self
        while current is not None and current.revision_of_id:
            branch = (
                Message.query.filter_by(
                    room_id=self.room_id,
                    superseded_by_id=current.id,
                    deleted_at=None,
                )
                .order_by(Message.id)
                .all()
            )
            if branch:
                branches.insert(0, branch)
            current = db.session.get(Message, current.revision_of_id)
        return branches

    @classmethod
    def as_it_stood(cls, branch):
        """A room's conversation the moment before the edit that hid
        `branch` (one of earlier_versions()): what the room showed then,
        ending with that branch. Ids only grow & a row is hidden once, by
        the revision made at that moment, so with R the revision that hid
        this branch (its rows' superseded_by_id) a row was showing then
        when it is older than R (id < R) & nothing made before R had
        hidden it (superseded_by_id is None, or >= R). That is the branch
        itself (== R), what still shows from before it (None) & what an
        edit of an earlier message hid since (> R); a branch replaced
        before R (< R) was already hidden, so it stays out."""
        revision_id = branch[0].superseded_by_id
        return cls.query.filter(
            cls.room_id == branch[0].room_id,
            cls.id < revision_id,
            # A deleted message is gone from every copy, as visible() has it.
            cls.deleted_at.is_(None),
            db.or_(
                cls.superseded_by_id.is_(None),
                cls.superseded_by_id >= revision_id,
            ),
        )

    def version_count(self):
        """How many versions of this message exist, itself included (1 for
        a message never edited & resent)."""
        if not self.revision_of_id:
            return 1
        return len(self.earlier_versions()) + 1

    def __init__(self, username, content, room_id):
        self.username = username
        self.content = content
        self.room_id = room_id
        self.count_tokens()

    def count_tokens(self, fresh=False):
        """Its tokens, counted once & kept; fresh=True counts again (its
        words changed: a finished reply, an edit)."""
        if fresh or self.token_count is None:
            if self.is_base64_image():
                self.token_count = 0
            elif not TIKTOKEN_AVAILABLE:
                # Fallback: estimate ~4 chars per token when tiktoken unavailable
                self.token_count = len(self.content) // 4 + 1
            else:
                try:
                    encoding = tiktoken.encoding_for_model("gpt-4")
                    self.token_count = len(encoding.encode(self.content))
                except Exception:
                    # Fallback on any tiktoken error (network, SSL, etc.)
                    self.token_count = len(self.content) // 4 + 1
        return self.token_count

    def is_base64_image(self):
        """Check if message contains a base64-encoded image."""
        if not self.content:
            return False
        # Check for any base64 image (jpeg, png, gif, webp, etc.)
        return (
            "<img" in self.content
            and "data:image/" in self.content
            and ";base64," in self.content
        )


class Blob(db.Model):
    """Bytes of an uploaded file, stored once per content (SHA-256), so the
    same file posted twice, or in two rooms, costs its size once. Only
    blob_store.py reads & writes this table: swap that module's store for a
    document object store when SQLite is outgrown, and nothing else moves.
    """

    sha256 = db.Column(db.String(64), primary_key=True)
    size = db.Column(db.Integer, nullable=False)
    # Deferred: listing attachments (or joining to blob) never loads bytes.
    data = db.deferred(db.Column(db.LargeBinary, nullable=False))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class RoomEvent(db.Model):
    """One event in a room's append-only, hash-chained history (chain.py):
    a person's message, a tool call's result, a model's reply, an edit,
    a fork, a deletion. `line` is the exact unfirehose-chain-v1 bytes its
    `hash` covers. Insert-only. No foreign key on room_id: a room's chain
    outlives the room, as forensics (fox, 2026-11-02). `chain` names one
    room's life (id @ created_at): before migration 2026111201 SQLite
    handed a deleted room's id to the next room, which must start its own
    chain, not continue the old one."""

    __table_args__ = (db.UniqueConstraint("chain", "seq", name="uq_room_event_seq"),)

    id = db.Column(db.Integer, primary_key=True)
    chain = db.Column(db.String(64), nullable=False, index=True)
    room_id = db.Column(db.Integer, nullable=False, index=True)
    room_name = db.Column(db.String(128), nullable=False)
    seq = db.Column(db.Integer, nullable=False)
    type = db.Column(db.String(32), nullable=False)
    message_id = db.Column(db.Integer, nullable=True, index=True)
    line = db.Column(db.UnicodeText, nullable=False)
    hash = db.Column(db.String(64), nullable=False, index=True)
    created_at = db.Column(db.Float, nullable=False, default=time.time)


class RoomCheckpoint(db.Model):
    """A merkle-v1 root over a room's event hashes, seq 0..upto_seq
    (rootSemantics SEQUENCE): what a proof for one event is checked
    against. Insert-only, kept after its room, like RoomEvent."""

    id = db.Column(db.Integer, primary_key=True)
    chain = db.Column(db.String(64), nullable=False, index=True)
    room_id = db.Column(db.Integer, nullable=False, index=True)
    upto_seq = db.Column(db.Integer, nullable=False)
    root = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.Float, nullable=False, default=time.time)


class Attachment(db.Model):
    """One file as posted in one room: who, what name & type, which bytes.
    Served at /attachments/<public_id>/<filename> under the room's access
    rule."""

    __table_args__ = {"sqlite_autoincrement": True}

    id = db.Column(db.Integer, primary_key=True)
    # What its address carries instead of `id`: random, so knowing one
    # file's link never leads to another's (ids count up).
    public_id = db.Column(
        db.String(32),
        nullable=False,
        unique=True,
        index=True,
        default=lambda: uuid.uuid4().hex,
    )
    room_id = db.Column(
        db.Integer, db.ForeignKey("room.id"), nullable=False, index=True
    )
    sha256 = db.Column(db.String(64), db.ForeignKey("blob.sha256"), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(127), nullable=False)
    size = db.Column(db.Integer, nullable=False)
    username = db.Column(db.String(128))
    # An image a vision model fetched from the web keeps its address here,
    # so the next turn finds it by index instead of re-fetching.
    source_url = db.Column(db.String(2048), index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    @property
    def url(self):
        return f"/attachments/{self.public_id}/{self.filename}"


class Sandbox(db.Model):
    """A chat's unsandbox service (tools/sandbox.py): created on its first
    shell call, frozen when idle, never deleted by us. `token_sha256` is the
    hash of the token its uncloseai-cli uses for our model proxy
    (routes/sandbox_proxy.py); the token itself lives only in the sandbox's
    env vault."""

    __table_args__ = {"sqlite_autoincrement": True}

    id = db.Column(db.Integer, primary_key=True)
    # Empty only for a deleted chat's sandbox whose destroy failed: kept as
    # state "destroy_pending" so the hourly sweep retries it (2026-10-31).
    room_id = db.Column(
        db.Integer, db.ForeignKey("room.id"), nullable=True, unique=True
    )
    service_id = db.Column(db.String(128), nullable=False)
    name = db.Column(db.String(64), nullable=False)
    # running | frozen
    state = db.Column(db.String(16), nullable=False, default="running")
    token_sha256 = db.Column(db.String(64), index=True)
    # The model its proxy answers with: the one whose reply last delegated.
    model = db.Column(db.String(255))
    created_by = db.Column(db.String(255))
    last_used_at = db.Column(db.Float)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    # The uncloseai-cli session its delegates share: each new delegate in
    # this chat resumes it (`unclose --resume`), so it remembers the work
    # before; empty for a new sandbox (its sessions went with the old one).
    delegate_session_id = db.Column(db.String(128))


class ActivityState(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), nullable=False)
    section_id = db.Column(db.String(128), nullable=False)
    step_id = db.Column(db.String(128), nullable=False)
    attempts = db.Column(db.Integer, default=0)
    max_attempts = db.Column(db.Integer, default=3)
    s3_file_path = db.Column(db.String(256), nullable=False)
    json_metadata = db.Column(db.UnicodeText, default="{}")

    @property
    def dict_metadata(self):
        return json.loads(self.json_metadata) if self.json_metadata else {}

    @dict_metadata.setter
    def dict_metadata(self, value):
        self.json_metadata = json.dumps(value)

    def add_metadata(self, key, value):
        metadata = self.dict_metadata
        metadata[key] = value
        self.dict_metadata = metadata

    def remove_metadata(self, key):
        metadata = self.dict_metadata
        if key in metadata:
            del metadata[key]
        self.dict_metadata = metadata

    def clear_metadata(self):
        self.dict_metadata = {}
