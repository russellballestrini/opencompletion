"""Rooms: browse, create, fork, archive & delete, search, history
downloads, and our one rule for who may open a private room."""

import json
from urllib.parse import quote
import time
import re
import secrets

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy.exc import IntegrityError

import activity_gallery
import auth
from models import (
    ActivityState,
    Attachment,
    Message,
    Room,
    Sandbox,
    UserSession,
    db,
    epoch_now,
)
from routes import DEPS
from blob_store import (
    ATTACHMENT_LINK,
    attachment_json,
    copy_attachments,
    delete_room_attachments,
    format_size,
)
from throttle import Throttle, client_ip, too_many
from tools.loop import bounded_detail, trail_lines
import chain

bp = Blueprint("rooms", __name__)


@bp.route("/browse")
def browse_rooms():
    """Our Rooms page: every room you may open, one list, filtered on the
    page (fox, 2026-11-01): yours (any you created, solo or public), solo
    (yours only, private) or public (everyone's). ?show= picks the filter
    it opens on; signed in it opens on yours, a guest on public."""
    user = auth.get_current_user()
    public_rooms = (
        Room.query.filter_by(is_private=False, is_archived=False)
        .order_by(Room.updated_at.desc())
        .all()
    )
    mine = []
    if user:
        mine = (
            Room.query.filter_by(is_archived=False, owner_id=user.id)
            .order_by(Room.updated_at.desc())
            .all()
        )
    seen, rooms = set(), []
    for room in sorted(mine + public_rooms, key=lambda r: -(r.updated_at or 0)):
        if room.id not in seen:
            seen.add(room.id)
            rooms.append(room)
    counts = {
        "mine": len(mine),
        "solo": sum(1 for room in mine if room.is_private),
        "public": len(public_rooms),
    }
    show = request.args.get("show")
    if show not in counts or (show != "public" and not user):
        show = "mine" if user else "public"
    # Search lives here too (fox, 2026-11-01): ?q= searches every message
    # of the rooms you may open (search_messages), shown above the list.
    query = request.args.get("q", "").strip()[:200]
    if query:
        refused = too_many(SEARCH_THROTTLE, "searches")
        if refused:
            return refused
    found = search_messages(query, user) if query else []
    return render_template(
        "browse.html",
        rooms=rooms,
        counts=counts,
        show=show,
        user=user,
        query=query,
        found=found,
    )


@bp.app_template_filter("ago")
def ago(epoch_seconds):
    """1793460000 -> "3h ago": how long since a room was active."""
    if not epoch_seconds:
        return ""
    seconds = max(0, int(time.time()) - int(epoch_seconds))
    for size, unit in (
        (86400 * 365, "y"),
        (86400 * 30, "mo"),
        (86400, "d"),
        (3600, "h"),
        (60, "m"),
    ):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return "just now"


def activity_cards():
    """Every activity this server can start, as our gallery's cards
    (activity_gallery: title, description & kind, each activity's own or
    derived from its YAML; no script is run, no model asked). One source
    for `/api/activities`, chat's chooser & our Activities page.

    That is research/*.yaml, the only place an activity loads from."""
    return [
        activity_gallery.local_card(path)
        for path in activity_gallery.local_paths("research")
    ]


@bp.route("/api/activities", methods=["GET"])
def get_activities():
    """Available activities: `activities` is every path `/activity` takes
    (chat's chooser reads it); `details` says more about each, in the same
    order: path, name, title, description, kind (game, lesson or tool) &
    readable (false for a file we could not read: its name only, no
    description & no kind)."""
    cards = activity_cards()
    return jsonify({"activities": [c["path"] for c in cards], "details": cards})


# Our gallery's filters, in order, & what each is called there.
ACTIVITY_KINDS = [("game", "Games"), ("lesson", "Lessons"), ("tool", "Tools")]


@bp.route("/activities")
def activities_page():
    """Our Activities gallery: a card per activity, Play opens a new
    public chatroom running it (static/js/activities.js). Only files named
    activity* are shown: research/SPEC.yaml is our format's reference, not
    something to play, though `/activity` still starts it. `listed: false`
    in a YAML keeps it off too (test fixtures)."""
    cards = [
        card
        for card in activity_cards()
        if card["name"].lower().startswith("activity") and card.get("listed", True)
    ]
    cards.sort(key=lambda card: card["title"].lower())
    counts = {kind: 0 for kind, _ in ACTIVITY_KINDS}
    for card in cards:
        if card["kind"] in counts:
            counts[card["kind"]] += 1
    # ?kind= opens on one kind; a kind with nothing in it opens on all.
    shown_kind = request.args.get("kind")
    return render_template(
        "activities.html",
        user=auth.get_current_user(),
        cards=cards,
        kinds=[(k, label) for k, label in ACTIVITY_KINDS if counts[k]],
        counts=counts,
        shown_kind=shown_kind if counts.get(shown_kind) else "all",
    )


@bp.route("/api/rooms", methods=["GET"])
def get_rooms_api():
    """Get list of rooms (public or user's private rooms)"""
    user = auth.get_current_user()

    # Get public rooms
    public_rooms = (
        Room.query.filter_by(is_private=False, is_archived=False)
        .order_by(Room.id.desc())
        .all()
    )

    # Get private rooms if authenticated
    private_rooms = []
    if user:
        private_rooms = (
            Room.query.filter_by(is_private=True, is_archived=False, owner_id=user.id)
            .order_by(Room.id.desc())
            .all()
        )

    return jsonify(
        {
            "public_rooms": [
                {
                    "id": r.id,
                    "name": r.name,
                    "title": r.title,
                    "active_users_count": len(r.get_active_users()),
                }
                for r in public_rooms
            ],
            "private_rooms": [
                {
                    "id": r.id,
                    "name": r.name,
                    "title": r.title,
                    "active_users_count": len(r.get_active_users()),
                }
                for r in private_rooms
            ],
        }
    )


def emit_room_list_update(room, room_data):
    """Tell sidebars about a new or retitled room.

    A public room goes to every client. A private room's name & title are
    its owner's business: they go only to our clients inside that room,
    never to the whole site.
    """
    if room.is_private:
        current_app.extensions["socketio"].emit(
            "update_room_list", room_data, room=room.name
        )
    else:
        current_app.extensions["socketio"].emit(
            "update_room_list", room_data, room=None
        )


# New rooms per client, however they are made (here, or a socket joining
# a name nobody has: app.py). OPENCOMPLETION_ROOM_LIMIT, "count/seconds".
ROOM_THROTTLE = Throttle("OPENCOMPLETION_ROOM_LIMIT", default=(30, 600))
# Refresh title asks a model each time: per address, like a message.
TITLE_THROTTLE = Throttle("OPENCOMPLETION_TITLE_LIMIT", default=(20, 600))


def download_as(room, suffix):
    """A download's Content-Disposition for `room`: an old room's name may
    hold anything (quotes, spaces, letters past ASCII; only new names are
    slugs), so the plain filename keeps safe characters only & the exact
    name goes in filename* (RFC 6266), which a header can't be broken by."""
    name = f"{room.name}{suffix}"
    plain = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


@bp.route("/api/rooms/create", methods=["POST"])
def create_room_api():
    """Create a new room"""
    user = auth.get_current_user()
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or not isinstance(data.get("name", ""), str):
        return jsonify({"error": "Room name is required"}), 400
    room_name = data.get("name", "").strip()
    # Only a real true makes a solo chat: "false" (a string) is truthy.
    is_private = data.get("is_private") is True

    if not room_name:
        return jsonify({"error": "Room name is required"}), 400
    if not valid_room_name(room_name):
        return (
            jsonify(
                {
                    "error": "Room names use lower case letters, digits, "
                    "- and _ (64 at most)"
                }
            ),
            400,
        )

    # Private rooms require authentication
    if is_private and not user:
        return (
            jsonify({"error": "Sign in to start a solo chat"}),
            401,
        )

    # Check if room already exists
    existing_room = Room.query.filter_by(name=room_name).first()
    if existing_room:
        return jsonify({"error": "Room name already exists"}), 400

    refused = too_many(ROOM_THROTTLE, "new rooms")
    if refused:
        return refused

    # Create room
    new_room = Room()
    new_room.name = room_name
    new_room.is_private = is_private
    auth.mark_new_room(new_room, user)

    db.session.add(new_room)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "Room name already exists"}), 400

    # Broadcast new room to all users so it appears in sidebar
    new_room_data = {
        "id": new_room.id,
        "name": new_room.name,
        "title": new_room.title,
        "is_private": new_room.is_private,
        "is_new": True,  # Flag to indicate this is a new room, not an update
        # What a sidebar row's ⋯ may offer someone who is not its owner
        "anyone_may_retitle": anyone_may_retitle(new_room),
    }
    emit_room_list_update(new_room, new_room_data)

    return jsonify(
        {
            "success": True,
            "room": {
                "id": new_room.id,
                "name": new_room.name,
                "is_private": new_room.is_private,
                "anyone_may_retitle": anyone_may_retitle(new_room),
                # This browser may archive or delete it (auth.may_remove)
                "may_remove": auth.may_remove(new_room, user),
            },
        }
    )


# Forks per client: a bot looping over every message of every chat would
# otherwise make rooms without end. OPENCOMPLETION_FORK_LIMIT, "count/seconds".
FORK_THROTTLE = Throttle("OPENCOMPLETION_FORK_LIMIT", default=(10, 600))


def fork_conversation(source_room, up_to=None, rows=None, allow_shared=False, **origin):
    """A new room holding a copy of `source_room`'s messages, in order,
    through message `up_to` (every message when None). `rows`, a Message
    query, copies those instead of what the room shows now (an earlier
    version: fork_from_version) & `origin` says so in the fork's chain
    event. `allow_shared=True` skips `room_access_denied` for verified
    unlisted share links (`/api/share/<token>/fork`). JSON response."""
    user = auth.get_current_user()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    make_private = data.get("private") is True

    if not allow_shared and room_access_denied(source_room, user):
        return jsonify({"error": "Room not found"}), 404
    if make_private and not user:
        return (
            jsonify({"error": "Sign in to start a solo chat"}),
            401,
        )

    retry_after = FORK_THROTTLE.hit(client_ip())
    if retry_after:
        minutes = -(-retry_after // 60)
        response = jsonify(
            {
                "error": f"Too many forks from your address: "
                f"{FORK_THROTTLE.count} per {FORK_THROTTLE.seconds // 60} minutes. "
                f"Try again in {minutes} minute{'' if minutes == 1 else 's'}."
            }
        )
        response.headers["Retry-After"] = str(retry_after)
        return response, 429

    # A random tail: no lookup per existing fork, and no guessing a name.
    base = f"{source_room.name[:48]}-fork"
    new_name = f"{base}-{secrets.token_hex(3)}"
    while Room.query.filter_by(name=new_name).first():
        new_name = f"{base}-{secrets.token_hex(3)}"

    new_room = Room()
    new_room.name = new_name
    new_room.title = f"Fork of {source_room.title or source_room.name}"[:TITLE_MAX]
    new_room.is_private = make_private
    auth.mark_new_room(new_room, user)
    new_room.forked_from_id = source_room.id
    # A fork keeps the source room's brief, and always starts unshared.
    new_room.instructions = source_room.instructions
    new_room.share_token = None
    new_room.share_created_at = None
    db.session.add(new_room)
    db.session.commit()

    copied = Message.visible(source_room.id) if rows is None else rows
    if up_to is not None:
        copied = copied.filter(Message.id <= up_to)
    relinked = {}
    pairs = []
    for msg in copied.order_by(Message.id).all():
        content = copy_attachments(msg.content, source_room.id, new_room.id, relinked)
        copy = Message(username=msg.username, content=content, room_id=new_room.id)
        copy.thinking = msg.thinking
        copy.created_at = msg.created_at  # a fork keeps our timeline
        # A trail's file links (run_code, sandbox_share_file) get the
        # fork's copies too, so they outlive the original chat.
        copy.tool_trail = msg.tool_trail and copy_attachments(
            msg.tool_trail, source_room.id, new_room.id, relinked
        )
        db.session.add(copy)
        pairs.append((copy, msg))
    db.session.commit()
    # The fork's chain begins where it came from (the source chain's head)
    source_head = chain.events(chain.chain_of(source_room))
    chain.append(
        new_room.id,
        new_room.name,
        "fork",
        fromRoomId=source_room.id,
        fromRoom=source_room.name,
        fromHead=source_head[-1].hash if source_head else None,
        uptoMessageId=up_to,
        **origin,
        copied=[
            {
                "messageId": copy.id,
                "fromMessageId": msg.id,
                "contentSha256": chain.sha256_text(copy.content),
            }
            for copy, msg in pairs
        ],
    )

    if not new_room.is_private:
        emit_room_list_update(
            new_room,
            {
                "id": new_room.id,
                "name": new_room.name,
                "title": new_room.title,
                "is_private": False,
                "is_new": True,
            },
        )

    return jsonify(
        {
            "success": True,
            "room": {
                "id": new_room.id,
                "name": new_room.name,
                "title": new_room.title,
                "is_private": new_room.is_private,
                "anyone_may_retitle": anyone_may_retitle(new_room),
                "may_remove": auth.may_remove(new_room, user),
            },
        }
    )


@bp.route("/api/rooms/<int:room_id>/fork", methods=["POST"])
def fork_room(room_id):
    """Fork a whole room (body: {"private": bool})."""
    source_room = db.session.get(Room, room_id)
    if not source_room or room_access_denied(source_room, auth.get_current_user()):
        return jsonify({"error": "Room not found"}), 404
    return fork_conversation(source_room)


@bp.route("/api/messages/<int:message_id>/fork", methods=["POST"])
def fork_from_message(message_id):
    """Fork a conversation at one message: a new room holding every message
    up to & including it (body: {"private": bool}). The message names its
    room, so a chat page needs no room id."""
    message = db.session.get(Message, message_id)
    source_room = db.session.get(Room, message.room_id) if message else None
    if (
        not source_room
        or message.superseded_by_id is not None
        or message.deleted_at is not None
        or room_access_denied(source_room, auth.get_current_user())
    ):
        # A private room's messages, ones an edit replaced & deleted ones
        # are as unknown as missing ones.
        return jsonify({"error": "Message not found"}), 404
    return fork_conversation(source_room, up_to=message.id)


@bp.route(
    "/api/messages/<int:message_id>/versions/<int:version>/fork", methods=["POST"]
)
def fork_from_version(message_id, version):
    """Continue from an earlier version: a new room holding the
    conversation as it stood in version `version` of this message (1 = the
    oldest, as chat's pager counts & as /versions lists them): every
    message the room showed before that version, then the version & what
    was said after it (Message.as_it_stood). Fork's rules, limit & copying
    (body: {"private": bool}); the room it came from is not changed."""
    message = db.session.get(Message, message_id)
    source_room = db.session.get(Room, message.room_id) if message else None
    if (
        not source_room
        or message.superseded_by_id is not None
        or message.deleted_at is not None
        or room_access_denied(source_room, auth.get_current_user())
    ):
        return jsonify({"error": "Message not found"}), 404
    branches = message.earlier_versions()
    if not 1 <= version <= len(branches):
        # Our current version is no earlier one: Fork continues from it.
        return jsonify({"error": "Version not found"}), 404
    branch = branches[version - 1]
    return fork_conversation(
        source_room,
        up_to=branch[-1].id,
        rows=Message.as_it_stood(branch),
        revisionId=message.id,
        version=version,
    )


@bp.route("/api/messages/<int:message_id>/versions")
def message_versions(message_id):
    """What Edit & resend replaced, for chat's version pager: each earlier
    version of this message with everything said after it, oldest first,
    under the room's access rule. Read only: nothing here changes what a
    room shows or what a model reads."""
    message = db.session.get(Message, message_id)
    room = db.session.get(Room, message.room_id) if message else None
    if (
        not room
        or message.superseded_by_id is not None
        or message.deleted_at is not None
        or room_access_denied(room, auth.get_current_user())
    ):
        return jsonify({"error": "Message not found"}), 404
    system_users = DEPS["system_users"]
    return jsonify(
        {
            "versions": [
                [
                    {
                        "id": row.id,
                        "username": row.username,
                        "content": row.content,
                        "from_model": row.username in system_users
                        and row.username != "system",
                    }
                    for row in branch
                ]
                for branch in message.earlier_versions()
            ]
        }
    )


def anyone_may_retitle(room):
    """True for an unowned public room: what a guest's browser records
    beside a room it opened, so its sidebar row offers Rename."""
    return bool(room) and not room.is_private and not room.owner_id


def may_retitle(room, user):
    """Who may rename a room or refresh its title: its owner, or anyone
    who may open an unowned public room (as /title new always allowed)."""
    if room_access_denied(room, user):
        return False
    if room.owner_id:
        return bool(user) and user.id == room.owner_id
    return True


# A title someone types: one line, as long as our column holds.
TITLE_MAX = 128
# Maximum length for a room's custom instructions ("Room Brief").
BRIEF_MAX = 8000


@bp.route("/api/rooms/<int:room_id>/instructions", methods=["GET"])
def get_room_instructions(room_id):
    """Read a room's custom brief alongside the server's base guidance."""
    user = auth.get_current_user()
    room = db.session.get(Room, room_id)
    if not room or room_access_denied(room, user):
        return jsonify({"error": "Room not found"}), 404
    base_guidance = DEPS.get("base_guidance")
    if callable(base_guidance):
        base_guidance = base_guidance()
    return jsonify(
        {
            "instructions": room.instructions or "",
            "base_guidance": base_guidance or "",
            "can_edit": may_retitle(room, user),
        }
    )


@bp.route("/api/rooms/<int:room_id>/instructions", methods=["POST"])
def set_room_instructions(room_id):
    """Update or clear a room's custom brief ({"instructions": str | null})."""
    user = auth.get_current_user()
    room = db.session.get(Room, room_id)
    if not room or room_access_denied(room, user):
        return jsonify({"error": "Room not found"}), 404
    if not may_retitle(room, user):
        return jsonify({"error": "Only the owner can edit this room's brief"}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Instructions must be a string or null"}), 400
    raw = data.get("instructions")
    if raw is not None and not isinstance(raw, str):
        return jsonify({"error": "Instructions must be a string or null"}), 400
    cleaned = raw.strip() if isinstance(raw, str) else ""
    if len(cleaned) > BRIEF_MAX:
        return (
            jsonify({"error": f"Room brief is limited to {BRIEF_MAX} characters"}),
            400,
        )

    room.instructions = cleaned or None
    db.session.commit()

    actor = user.display_name if user else "guest"
    chain.append(
        room.id,
        room.name,
        "room_instructions",
        instructionsSha256=chain.sha256_text(room.instructions),
        by=actor,
        byUserId=user.id if user else None,
    )

    socketio = current_app.extensions.get("socketio")
    if socketio is not None:
        socketio.emit(
            "room_instructions_updated",
            {
                "room_id": room.id,
                "room_name": room.name,
                "instructions": room.instructions or "",
                "by": actor,
            },
            room=room.name,
        )

    return jsonify({"instructions": room.instructions or ""})


# Acceptable characters for an unlisted share token (URL-safe base64 / slugs).
SHARE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _room_by_share_token(token):
    """Return the Room matching an active unlisted share token, or None."""
    if not isinstance(token, str) or not SHARE_TOKEN_RE.fullmatch(token):
        return None
    return Room.query.filter_by(share_token=token).first()


def _share_payload(room):
    token = room.share_token
    return {
        "shared": bool(token),
        "token": token,
        "url": f"/s/{token}" if token else None,
        "created_at": room.share_created_at,
    }


@bp.route("/api/rooms/<int:room_id>/share", methods=["GET"])
def get_room_share(room_id):
    """Inspect a room's unlisted read-only share link status."""
    user = auth.get_current_user()
    room = db.session.get(Room, room_id)
    if not room or room_access_denied(room, user):
        return jsonify({"error": "Room not found"}), 404
    if not auth.may_remove(room, user):
        return (
            jsonify({"error": "Only the owner can manage share links for this room"}),
            403,
        )
    return jsonify(_share_payload(room))


@bp.route("/api/rooms/<int:room_id>/share", methods=["POST"])
def create_room_share(room_id):
    """Enable or rotate a room's unlisted read-only share link."""
    user = auth.get_current_user()
    room = db.session.get(Room, room_id)
    if not room or room_access_denied(room, user):
        return jsonify({"error": "Room not found"}), 404
    if not auth.may_remove(room, user):
        return (
            jsonify({"error": "Only the owner can manage share links for this room"}),
            403,
        )

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    regenerate = data.get("regenerate") is True
    had_token = bool(room.share_token)

    if not had_token or regenerate:
        token = secrets.token_urlsafe(24)
        while Room.query.filter_by(share_token=token).first() is not None:
            token = secrets.token_urlsafe(24)
        room.share_token = token
        room.share_created_at = epoch_now()
        db.session.commit()

        actor = user.display_name if user else "guest"
        chain.append(
            room.id,
            room.name,
            "room_share",
            action="rotated" if had_token else "enabled",
            by=actor,
            byUserId=user.id if user else None,
        )

    return jsonify(_share_payload(room))


@bp.route("/api/rooms/<int:room_id>/share", methods=["DELETE"])
def revoke_room_share(room_id):
    """Revoke a room's unlisted share link so existing URLs immediately 404."""
    user = auth.get_current_user()
    room = db.session.get(Room, room_id)
    if not room or room_access_denied(room, user):
        return jsonify({"error": "Room not found"}), 404
    if not auth.may_remove(room, user):
        return (
            jsonify({"error": "Only the owner can manage share links for this room"}),
            403,
        )

    room.share_token = None
    room.share_created_at = None
    db.session.commit()

    actor = user.display_name if user else "guest"
    chain.append(
        room.id,
        room.name,
        "room_share",
        action="revoked",
        by=actor,
        byUserId=user.id if user else None,
    )

    return jsonify(_share_payload(room))


@bp.route("/api/rooms/<int:room_id>/title", methods=["POST"])
def retitle_room(room_id):
    """Rename a room ({"title": "..."}) or have a model title it afresh
    from its conversation ({"generate": true})."""
    user = auth.get_current_user()
    room = db.session.get(Room, room_id)
    if not room or room_access_denied(room, user):
        return jsonify({"error": "Room not found"}), 404
    if not may_retitle(room, user):
        return jsonify({"error": "Only this chat's owner can rename it"}), 403
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    # A browser's remembered id may outlive its room (SQLite reused ids
    # until migration 2026111201): a name sent along must still be this
    # room's, or nothing is renamed.
    if data.get("name") and data.get("name") != room.name:
        return jsonify({"error": "Room not found"}), 404
    if data.get("generate"):
        refused = too_many(TITLE_THROTTLE, "title refreshes")
        if refused:
            return refused
        title = DEPS["retitle_room"](room)
        if not title:
            return jsonify({"error": "No model could title this chat right now"}), 502
        return jsonify({"title": title})
    title = " ".join(str(data.get("title") or "").split())[:TITLE_MAX]
    if not title:
        return jsonify({"error": "Give this chat a title"}), 400
    DEPS["set_room_title"](room, title)
    return jsonify({"title": title})


@bp.route("/api/rooms/<int:room_id>/archive", methods=["POST"])
def archive_room(room_id):
    """Archive a room: its owner, or the browser that made a guest's room"""
    user = auth.get_current_user()
    room = db.session.get(Room, room_id)

    if not room or room_access_denied(room, user):
        return jsonify({"error": "Room not found"}), 404

    if not auth.may_remove(room, user):
        return jsonify({"error": "Only room owner can archive rooms"}), 403

    room.is_archived = True
    db.session.commit()

    return jsonify({"success": True})


@bp.route("/api/rooms/<int:room_id>/delete", methods=["DELETE"])
def delete_room(room_id):
    """Delete a room: its owner, or the browser that made a guest's room"""
    user = auth.get_current_user()
    room = db.session.get(Room, room_id)

    if not room or room_access_denied(room, user):
        return jsonify({"error": "Room not found"}), 404

    if not auth.may_remove(room, user):
        return jsonify({"error": "Only room owner can delete rooms"}), 403

    # Ask any in-flight streaming replies in this room to stop (without
    # leaking idle room names into stop_requests).
    stop_room = DEPS.get("stop_room")
    if stop_room is not None:
        stop_room(room.name)
    else:
        stop_requests = DEPS.get("stop_requests")
        streaming = DEPS.get("streaming_replies")
        if (
            stop_requests is not None
            and streaming is not None
            and streaming.get(room.name, 0) > 0
        ):
            stop_requests.add(room.name)

    # Its chain outlives it (forensics): say who deleted it (an account, or
    # null for the guest browser that made it), & close it on a root, while
    # the room is still here to name its chain.
    chain.append(
        room.id, room.name, "room_deleted", deletedBy=user.id if user else None
    )
    chain.checkpoint(room.id)

    # Detach child forks so deleting this room never breaks FK references.
    Room.query.filter_by(forked_from_id=room.id).update({Room.forked_from_id: None})

    # Delete all messages in the room
    Message.query.filter_by(room_id=room.id).delete()

    # Delete activity state if any
    ActivityState.query.filter_by(room_id=room.id).delete()

    # Delete user sessions
    UserSession.query.filter_by(room_id=room.id).delete()

    # Delete its files, & bytes no other room names
    delete_room_attachments(room.id)

    # Detach any sandbox row inside our DB transaction & revoke its proxy
    # token immediately; remote destruction runs AFTER commit so no SQLite
    # write lock is held across network I/O.
    sandbox = Sandbox.query.filter_by(room_id=room.id).first()
    sandbox_id = None
    if sandbox is not None:
        sandbox_id = sandbox.id
        sandbox.room_id = None
        if sandbox.state != "destroyed":
            sandbox.state = "destroy_pending"
        sandbox.token_sha256 = None

    # Delete the room
    db.session.delete(room)
    db.session.commit()

    # Destroy its sandbox (tools/sandbox.py), if it ever had one.
    from tools import sandbox as tool_sandbox

    if sandbox_id is not None:
        try:
            tool_sandbox.forget_room(room_id, sandbox_id=sandbox_id)
        except TypeError:
            detached = db.session.get(Sandbox, sandbox_id)
            if detached is not None:
                if detached.state == "destroyed" or tool_sandbox.destroy(
                    detached, "its chat was deleted"
                ):
                    db.session.delete(detached)
                    db.session.commit()
    else:
        tool_sandbox.forget_room(room_id)

    return jsonify({"success": True})


def _saved_trail(message, room_name):
    """A message's saved tool lines as the room's page shows them: a line a
    restart (a deploy) cut off while it ran reads "interrupted", not
    "running" forever (app.trail_as_of_now). An export used to carry the
    raw row, so a reply killed mid-tool downloaded as still running
    (2026-11-12). [] when unreadable."""
    as_of_now = DEPS.get("trail_as_of_now")
    try:
        if as_of_now:
            trail = as_of_now(
                message.tool_trail, room_name, resuming=bool(message.resume_state)
            )
        else:
            trail = json.loads(message.tool_trail or "[]")
    except ValueError:
        return []
    return trail if isinstance(trail, list) else []


def _trail(message, room_name):
    """A message's tool calls for a transcript, or [] when unreadable."""
    trail = _saved_trail(message, room_name)
    keep = ("tool", "label", "where", "status", "error", "sources")
    entries = []
    for e in trail:
        if not isinstance(e, dict):
            continue
        entry = {k: e[k] for k in keep if k in e}
        # What a code tool ran & what came back (code, stdout, stderr,
        # exit code): an export without it can't show what a run did, &
        # deleting the room deletes the only other copy (2026-11-12).
        detail = bounded_detail(e.get("detail"))
        if detail:
            entry["detail"] = detail
        entries.append(entry)
    return entries


@bp.route("/api/rooms/<int:room_id>/chain.jsonl")
def room_chain(room_id):
    """The room's hash-chained history (chain.py), its lines verbatim, under
    the room's own access rule: digests & tool outcomes, never its words."""
    room = db.session.get(Room, room_id)
    if not room or room_access_denied(room, auth.get_current_user()):
        return jsonify({"error": "Room not found"}), 404
    lines = "".join(e.line + "\n" for e in chain.events(chain.chain_of(room)))
    response = Response(lines, status=200, mimetype="application/jsonl")
    response.headers["Content-Disposition"] = download_as(room, ".chain.jsonl")
    return response


@bp.route("/api/rooms/<int:room_id>/chain/proof/<event_hash>")
def room_chain_proof(room_id, event_hash):
    """A merkle-v1 proof that one event is in the room's chain, against its
    latest checkpoint covering it (verifiable with uncloseai-cli's or
    unfirehose's provenance code)."""
    room = db.session.get(Room, room_id)
    if not room or room_access_denied(room, auth.get_current_user()):
        return jsonify({"error": "Room not found"}), 404
    proved = chain.proof(chain.chain_of(room), event_hash)
    if not proved:
        return jsonify({"error": "No such event, or no checkpoint covers it yet"}), 404
    return jsonify(proved)


def _build_transcript_json(room):
    """Build the Merkle-backed `opencompletion-transcript/1` dict for `room`.

    Returns `(transcript, None)` on success, or `(None, (error, status))`
    when the room has no exportable messages. Shared by
    `/download_chat_history` and `/s/<token>/download`."""
    messages = Message.visible(room.id).order_by(Message.id).all()
    if not messages:
        return None, ("No messages found", 404)

    # One document: the room, its chain's root, & each message with its
    # tool calls (what a reply was based on) & its chain block (its event
    # line & a merkle-v1 proof under that root, chain.evidence), so a
    # reader checks the words weren't changed without us
    # (chain.verify_message). A message's chain is null when not chained.
    proved = chain.evidence(room)
    proofs = (proved or {}).get("messages", {})
    system_users = DEPS.get("system_users") or ()
    chat_history = [
        {
            "id": message.id,
            "username": message.username,
            "role": "assistant" if message.username in system_users else "user",
            "content": message.content,
            **({"tools": _trail(message, room.name)} if message.tool_trail else {}),
            "chain": proofs.get(message.id),
        }
        for message in messages
        if not message.is_base64_image()
    ]
    if not chat_history:
        return None, ("No valid messages found", 404)

    room_info = {"id": room.id, "name": room.name, "title": room.title}
    if room.instructions:
        room_info["instructions"] = room.instructions

    transcript = {
        "$schema": "opencompletion-transcript/1",
        "room": room_info,
        "chain": proved
        and {
            "chain": proved["chain"],
            "root": proved["root"],
            "uptoSeq": proved["uptoSeq"],
            "rule": proved["rule"],
            "lines": f"/api/rooms/{room.id}/chain.jsonl",
        },
        "messages": chat_history,
    }
    return transcript, None


def _build_transcript_md(room):
    """Build the Markdown transcript string for `room`.

    Returns `(markdown_content, None)` on success, or
    `(None, (error, status))` when the room has no exportable messages.
    Shared by `/download_chat_history_md` and `/s/<token>/download`."""
    messages = Message.visible(room.id).order_by(Message.id).all()
    if not messages:
        return None, ("No messages found", 404)

    chat_history_md = []
    toc = []
    proved = chain.evidence(room) or {}
    proofs = proved.get("messages", {})
    system_users = DEPS.get("system_users") or ()
    for index, message in enumerate(messages):
        if not message.is_base64_image():
            role = "System" if message.username in system_users else "User"
            header = f"### {role}: {message.username} (Turn {index + 1})"
            toc.append(
                f"- [{role}: {message.username} (Turn {index + 1})](#{role.lower()}-{message.username.lower().replace(' ', '-')}-turn-{index + 1})"
            )
            # What its tools did, under the reply they served
            tools_md = "".join(
                f"\n- {line}"
                for line in trail_lines(json.dumps(_saved_trail(message, room.name)))
            )
            if tools_md:
                tools_md = f"\n\n**Tools:**{tools_md}"
            # Its chain event: the digest of these exact words, under the root
            block = proofs.get(message.id)
            chained = (
                f"\n\n<sub>chain event `{block['event']}` · sha256 "
                f"`{block['contentSha256']}`</sub>"
                if block
                else ""
            )
            chat_history_md.append(
                f"{header}\n\n{message.content}{tools_md}{chained}\n\n---\n"
            )

    if not chat_history_md:
        return None, ("No valid messages found", 404)

    brief_block = ""
    if room.instructions:
        brief_block = f"\n**Room brief:**\n\n{room.instructions}\n"

    markdown_content = (
        f"# Chat History for {room.name}\n{brief_block}\n## Table of Contents\n"
        + "\n".join(toc)
        + "\n\n"
        + "\n".join(chat_history_md)
    )

    if proved:
        # How a reader checks this transcript without us
        markdown_content += (
            "\n## Verification\n\n"
            f"Chain `{proved['chain']}`, root `{proved['root']}` "
            f"(merkle-v1 over events 0..{proved['uptoSeq']}, "
            "unfirehose-chain-v1 lines). Each turn's sha256 is of its words "
            "exactly as above; its event line & proof are in the JSON download, "
            "& the whole chain at "
            f"`/api/rooms/{room.id}/chain.jsonl`.\n"
        )
    return markdown_content, None


def _json_transcript_response(room, transcript):
    response = Response(
        response=json.dumps(transcript, indent=2, ensure_ascii=False),
        status=200,
        mimetype="application/json",
    )
    response.headers["Content-Disposition"] = download_as(room, ".json")
    return response


def _md_transcript_response(room, markdown_content):
    response = Response(response=markdown_content, status=200, mimetype="text/markdown")
    response.headers["Content-Disposition"] = download_as(room, ".md")
    return response


@bp.route("/download_chat_history", methods=["GET"])
def download_chat_history():
    room_name = request.args.get("room_name")
    room = Room.query.filter_by(name=room_name).first()

    # A private room answers 404 like a missing one: its name stays secret.
    if not room or room_access_denied(room, auth.get_current_user()):
        return jsonify({"error": "Room not found"}), 404

    transcript, err = _build_transcript_json(room)
    if err:
        return jsonify({"error": err[0]}), err[1]
    return _json_transcript_response(room, transcript)


@bp.route("/download_chat_history_md", methods=["GET"])
def download_chat_history_md():
    room_name = request.args.get("room_name")
    room = Room.query.filter_by(name=room_name).first()

    # A private room answers 404 like a missing one: its name stays secret.
    if not room or room_access_denied(room, auth.get_current_user()):
        return jsonify({"error": "Room not found"}), 404

    markdown_content, err = _build_transcript_md(room)
    if err:
        return jsonify({"error": err[0]}), err[1]
    return _md_transcript_response(room, markdown_content)


def _rewrite_shared_attachment_links(text, token, allowed_ids):
    """Rewrite `/attachments/<public_id>/` links belonging to this shared room
    to `/s/<token>/attachments/<public_id>/` so viewers can open its files."""
    if not text or not allowed_ids:
        return text
    encoded_token = quote(token, safe="")

    def _replace(match):
        public_id = match.group(1)
        if public_id in allowed_ids:
            return f"/s/{encoded_token}/attachments/{public_id}/"
        return match.group(0)

    return ATTACHMENT_LINK.sub(_replace, text)


def _rewrite_shared_value(value, token, allowed_ids):
    if isinstance(value, str):
        return _rewrite_shared_attachment_links(value, token, allowed_ids)
    if isinstance(value, list):
        return [_rewrite_shared_value(item, token, allowed_ids) for item in value]
    if isinstance(value, dict):
        return {
            k: _rewrite_shared_value(v, token, allowed_ids) for k, v in value.items()
        }
    return value


@bp.route("/s/<token>", methods=["GET"])
def view_shared_room(token):
    """Read-only unlisted snapshot of a room shared via `/s/<token>`."""
    room = _room_by_share_token(token)
    if room is None:
        return (
            render_template(
                "not_found.html",
                heading="This shared link is no longer available",
                detail="The link may be wrong or its owner may have revoked it.",
            ),
            404,
        )

    user = auth.get_current_user()
    messages = Message.visible(room.id).order_by(Message.id).all()
    attachments = (
        Attachment.query.filter_by(room_id=room.id)
        .order_by(Attachment.id.desc())
        .limit(200)
        .all()
    )
    allowed_ids = {
        pid
        for (pid,) in db.session.query(Attachment.public_id).filter_by(room_id=room.id)
    }
    encoded_token = quote(token, safe="")

    proved = chain.evidence(room)
    proofs = (proved or {}).get("messages", {})
    system_users = DEPS.get("system_users") or ()

    rendered_messages = []
    for msg in messages:
        if msg.is_base64_image():
            continue
        tools = (
            _rewrite_shared_value(_trail(msg, room.name), token, allowed_ids)
            if msg.tool_trail
            else []
        )
        rendered_messages.append(
            {
                "id": msg.id,
                "username": msg.username,
                "role": "assistant" if msg.username in system_users else "user",
                "from_model": msg.username in system_users and msg.username != "system",
                "content": _rewrite_shared_attachment_links(
                    msg.content, token, allowed_ids
                ),
                "thinking": msg.thinking or "",
                "tools": tools,
                "created_at": msg.created_at,
                "chain": proofs.get(msg.id),
            }
        )

    shared_attachments = []
    for a in attachments:
        info = attachment_json(a)
        info["url"] = (
            f"/s/{encoded_token}/attachments/{a.public_id}/{quote(a.filename)}"
        )
        info["markdown"] = _rewrite_shared_attachment_links(
            info["markdown"], token, allowed_ids
        )
        info["uploaded_by"] = a.username
        info["size_label"] = format_size(a.size)
        info["created_at"] = a.created_at.isoformat() if a.created_at else None
        shared_attachments.append(info)

    chain_info = (
        {
            "chain": proved["chain"],
            "root": proved["root"],
            "uptoSeq": proved["uptoSeq"],
            "rule": proved["rule"],
        }
        if proved
        else None
    )
    room_title = room.title or room.name
    shared_data = {
        "token": token,
        "signed_in": bool(user),
        "room": {
            "id": room.id,
            "name": room.name,
            "title": room_title,
            "instructions": room.instructions or "",
            "share_created_at": room.share_created_at,
        },
        "chain": chain_info,
        "download_url": f"/s/{encoded_token}/download?format=json",
        "download_json_url": f"/s/{encoded_token}/download?format=json",
        "download_md_url": f"/s/{encoded_token}/download?format=md",
        "fork_url": f"/api/share/{encoded_token}/fork",
        "messages": rendered_messages,
        "attachments": shared_attachments,
    }
    return render_template(
        "shared_room.html",
        user=user,
        room=room,
        room_title=room_title,
        share_token=token,
        message_count=len(rendered_messages),
        rendered_messages=rendered_messages,
        shared_attachments=shared_attachments,
        chain_root=chain_info["root"] if chain_info else None,
        shared_data=shared_data,
    )


@bp.route("/s/<token>/download", methods=["GET"])
def download_shared_room(token):
    """Download a Merkle-backed JSON or Markdown transcript of a shared room."""
    room = _room_by_share_token(token)
    if room is None:
        return jsonify({"error": "Shared room not found"}), 404

    fmt = (request.args.get("format") or "json").strip().lower()
    if fmt in ("md", "markdown"):
        markdown_content, err = _build_transcript_md(room)
        if err:
            return jsonify({"error": err[0]}), err[1]
        return _md_transcript_response(room, markdown_content)
    if fmt == "json":
        transcript, err = _build_transcript_json(room)
        if err:
            return jsonify({"error": err[0]}), err[1]
        return _json_transcript_response(room, transcript)
    return jsonify({"error": "Unsupported format; use json or md"}), 400


@bp.route("/api/share/<token>/fork", methods=["POST"])
def fork_shared_room(token):
    """Fork a room from its unlisted share link (body: {"private": bool})."""
    room = _room_by_share_token(token)
    if room is None:
        return jsonify({"error": "Shared room not found"}), 404
    return fork_conversation(room, allow_shared=True, fromShare=True)


@bp.route("/search")
def search_page():
    """Search moved into our Rooms page (?q=); old links still work. One
    hit still goes straight into that room, keeping model & voice."""
    user = auth.get_current_user()
    keywords = request.args.get("keywords", "").strip()[:200]
    if keywords:
        refused = too_many(SEARCH_THROTTLE, "searches")
        if refused:
            return refused
        results = search_messages(keywords, user)
        if len(results) == 1:
            redirect_params = {
                param: request.args[param]
                for param in ("model", "voice")
                if request.args.get(param)
            }
            return redirect(
                url_for("chat", room_name=results[0]["room_name"], **redirect_params)
            )
        return redirect(url_for("rooms.browse_rooms", q=keywords))
    return redirect(url_for("rooms.browse_rooms"))


# A search scans every message we keep: limited per address, a word
# under 3 characters (it matches nearly everything) finds no messages, &
# only the newest matches are read & ranked. OPENCOMPLETION_SEARCH_LIMIT.
SEARCH_THROTTLE = Throttle("OPENCOMPLETION_SEARCH_LIMIT", default=(60, 600))
SEARCH_WORD_MIN = 3
SEARCH_MATCH_LIMIT = 200


def _escape_like(text):
    """Escape SQL LIKE wildcards so `_`, `%`, and `\\` match literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_messages(keywords, user=None):
    """Rank rooms by keyword hits in their messages.

    Only rooms the caller may open are searched: public rooms that are not
    archived, plus the caller's own private rooms. A search must never
    reveal that someone else's private room exists.
    """
    sanitized_keywords = []
    for keyword in keywords.lower().split():
        # Keep word characters only & cap the length; the query is
        # parameterized either way, this just bounds the LIKE patterns.
        sanitized_keyword = "".join(c for c in keyword if c.isalnum() or c in "-_")[:50]
        if len(sanitized_keyword) >= SEARCH_WORD_MIN:
            sanitized_keywords.append(sanitized_keyword)

    if not sanitized_keywords:
        return []

    visible = db.and_(Room.is_private.is_(False), Room.is_archived.is_(False))
    if user:
        visible = db.or_(
            visible,
            db.and_(
                Room.is_private.is_(True),
                Room.is_archived.is_(False),
                Room.owner_id == user.id,
            ),
        )

    rows = (
        db.session.query(Message.content, Room)
        .join(Room, Message.room_id == Room.id)
        .filter(visible)
        .filter(Message.superseded_by_id.is_(None))
        .filter(Message.deleted_at.is_(None))
        .filter(
            db.or_(
                *[
                    Message.content.ilike(f"%{_escape_like(keyword)}%", escape="\\")
                    for keyword in sanitized_keywords
                ]
            )
        )
        .order_by(Message.id.desc())
        .limit(SEARCH_MATCH_LIMIT)
        .all()
    )

    search_results = {}
    for content, room in rows:
        score = sum(content.lower().count(keyword) for keyword in sanitized_keywords)
        result = search_results.setdefault(
            room.id,
            {
                "id": room.id,
                "room_id": room.id,
                "owner_id": room.owner_id,
                # Only auth.may_remove reads it (never shown, never sent)
                "creator_key": room.creator_key,
                "name": room.name,
                "title": room.title,
                "room_name": room.name,
                "room_title": room.title,
                "is_private": room.is_private,
                "score": 0,
            },
        )
        result["score"] += score

    return sorted(search_results.values(), key=lambda r: r["score"], reverse=True)


# What a new room may be called: what our slugify() makes of a typed name,
# lower case letters, digits, "-" & "_", at most 64 of them. Rooms that
# already exist keep opening whatever they are called; only creating one
# checks, so a scanner walking /chat/<payload> can't fill every sidebar.
ROOM_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def valid_room_name(name):
    """True when `name` may become a new room."""
    return isinstance(name, str) and ROOM_NAME_RE.fullmatch(name) is not None


def room_access_denied(room, user):
    """True when `user` may not see or post in `room`.

    Private rooms belong to their owner alone; every socket event & download
    applies our same rule the /chat page does, so knowing a private room's
    name never opens it.
    """
    return bool(room and room.is_private and (not user or room.owner_id != user.id))
