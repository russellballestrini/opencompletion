"""Integration tests for Room Brief, Unlisted Share Links (/s/<token>),
Room Files listing, Fork & Transcript integration, and Command Palette APIs."""

import io
import json
import re

import pytest

import chain

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def reset_throttles():
    from routes import files, rooms

    rooms.FORK_THROTTLE.reset()
    files.UPLOAD_THROTTLE.reset()
    yield
    rooms.FORK_THROTTLE.reset()
    files.UPLOAD_THROTTLE.reset()


def make_user(email, name):
    from models import User, db

    user = User(email=email, display_name=name)
    db.session.add(user)
    db.session.commit()
    return user


def make_room(
    name,
    owner=None,
    private=False,
    archived=False,
    title=None,
    instructions=None,
    lines=(),
):
    from models import Message, Room, db

    room = Room(
        name=name,
        title=title,
        is_private=private,
        is_archived=archived,
        owner_id=owner.id if owner else None,
        instructions=instructions,
    )
    db.session.add(room)
    db.session.commit()
    msg_ids = []
    for who, text in lines:
        msg = Message(username=who, content=text, room_id=room.id)
        db.session.add(msg)
        db.session.commit()
        msg_ids.append(msg.id)
    return room, msg_ids


def client_for(test_app, user=None, ip="203.0.113.10"):
    client = test_app.test_client()
    client.environ_base["HTTP_X_FORWARDED_FOR"] = ip
    if user:
        with client.session_transaction() as sess:
            sess["user_id"] = user.id
            sess["user_email"] = user.email
            sess["display_name"] = user.display_name
    return client


def upload_file(client, room_name, data, filename, mime="text/plain"):
    return client.post(
        f"/api/rooms/{room_name}/attachments",
        data={"file": (io.BytesIO(data), filename, mime)},
        content_type="multipart/form-data",
    )


# ---------------------------------------------------------------------------
# 1. Room Brief API (/api/rooms/<id>/instructions)
# ---------------------------------------------------------------------------


def test_instructions_get_and_set_by_owner(test_app, monkeypatch):
    from models import Room, db
    from routes import DEPS

    monkeypatch.setitem(DEPS, "base_guidance", "Base harness guidance.")
    emitted = []
    socketio = test_app.extensions.get("socketio")
    if socketio is not None:
        monkeypatch.setattr(socketio, "emit", lambda *a, **k: emitted.append((a, k)))

    alice = make_user("alice@example.test", "alice")
    room, _ = make_room("brief-room", owner=alice, private=True)
    client = client_for(test_app, alice)

    res = client.get(f"/api/rooms/{room.id}/instructions")
    assert res.status_code == 200
    assert res.json == {
        "instructions": "",
        "base_guidance": "Base harness guidance.",
        "can_edit": True,
    }

    res = client.post(
        f"/api/rooms/{room.id}/instructions",
        json={"instructions": "  Answer concisely in bullet points.  "},
    )
    assert res.status_code == 200
    assert res.json == {"instructions": "Answer concisely in bullet points."}

    refreshed = db.session.get(Room, room.id)
    assert refreshed.instructions == "Answer concisely in bullet points."

    events = chain.events(chain.chain_of(refreshed))
    assert events[-1].type == "room_instructions"
    body = json.loads(events[-1].line)
    assert body["instructionsSha256"] == chain.sha256_text(refreshed.instructions)
    assert body["by"] == "alice"
    assert body["byUserId"] == alice.id

    if socketio is not None:
        brief_emits = [
            (a, k) for a, k in emitted if a and a[0] == "room_instructions_updated"
        ]
        assert len(brief_emits) == 1
        assert brief_emits[0][0][1] == {
            "room_id": room.id,
            "room_name": room.name,
            "instructions": "Answer concisely in bullet points.",
            "by": "alice",
        }
        assert brief_emits[0][1]["room"] == room.name

    # Whitespace-only or null clears the brief back to None.
    res = client.post(
        f"/api/rooms/{room.id}/instructions", json={"instructions": "   "}
    )
    assert res.status_code == 200
    assert res.json == {"instructions": ""}
    assert db.session.get(Room, room.id).instructions is None

    res = client.post(f"/api/rooms/{room.id}/instructions", json={"instructions": None})
    assert res.status_code == 200
    assert res.json == {"instructions": ""}
    assert db.session.get(Room, room.id).instructions is None


def test_instructions_access_control(test_app):
    alice = make_user("alice@example.test", "alice")
    bob = make_user("bob@example.test", "bob")
    solo, _ = make_room("alice-solo", owner=alice, private=True, instructions="Secret")
    owned_pub, _ = make_room(
        "alice-pub", owner=alice, private=False, instructions="Public brief"
    )
    open_pub, _ = make_room("open-pub", owner=None, private=False)

    guest = client_for(test_app)
    bob_client = client_for(test_app, bob)

    # Missing room -> 404.
    assert guest.get("/api/rooms/999999/instructions").status_code == 404
    assert (
        guest.post(
            "/api/rooms/999999/instructions", json={"instructions": "x"}
        ).status_code
        == 404
    )

    # Solo room -> 404 to guest and non-owner.
    for stranger in (guest, bob_client):
        assert stranger.get(f"/api/rooms/{solo.id}/instructions").status_code == 404
        assert (
            stranger.post(
                f"/api/rooms/{solo.id}/instructions", json={"instructions": "hack"}
            ).status_code
            == 404
        )

    # Owned public room -> readable with can_edit=False, write returns 403.
    for other in (guest, bob_client):
        got = other.get(f"/api/rooms/{owned_pub.id}/instructions")
        assert got.status_code == 200
        assert got.json["instructions"] == "Public brief"
        assert got.json["can_edit"] is False

        denied = other.post(
            f"/api/rooms/{owned_pub.id}/instructions", json={"instructions": "nope"}
        )
        assert denied.status_code == 403
        assert denied.json["error"] == "Only the owner can edit this room's brief"

    # Unowned public room -> anyone may edit.
    got = guest.get(f"/api/rooms/{open_pub.id}/instructions")
    assert got.status_code == 200
    assert got.json["can_edit"] is True
    ok = guest.post(
        f"/api/rooms/{open_pub.id}/instructions",
        json={"instructions": "Community rules"},
    )
    assert ok.status_code == 200
    assert ok.json["instructions"] == "Community rules"


def test_instructions_validation(test_app):
    from routes.rooms import BRIEF_MAX

    alice = make_user("alice@example.test", "alice")
    room, _ = make_room("val-room", owner=alice, private=True)
    client = client_for(test_app, alice)

    for bad_body in (["not-a-dict"], "raw-string"):
        res = client.post(f"/api/rooms/{room.id}/instructions", json=bad_body)
        assert res.status_code == 400

    for bad_val in (123, True, ["a"], {"a": 1}):
        res = client.post(
            f"/api/rooms/{room.id}/instructions", json={"instructions": bad_val}
        )
        assert res.status_code == 400

    too_long = "a" * (BRIEF_MAX + 1)
    assert (
        client.post(
            f"/api/rooms/{room.id}/instructions", json={"instructions": too_long}
        ).status_code
        == 400
    )

    exact = "b" * BRIEF_MAX
    ok = client.post(f"/api/rooms/{room.id}/instructions", json={"instructions": exact})
    assert ok.status_code == 200
    assert len(ok.json["instructions"]) == BRIEF_MAX


# ---------------------------------------------------------------------------
# 2. Fork & Transcript Integration
# ---------------------------------------------------------------------------


def test_fork_copies_instructions_and_never_copies_share_token(test_app):
    from models import Room, db

    alice = make_user("alice@example.test", "alice")
    room, msg_ids = make_room(
        "src-brief",
        owner=alice,
        private=True,
        instructions="Always respond with examples.",
        lines=[("alice", "Hello"), ("qwen", "Hi there")],
    )
    client = client_for(test_app, alice)
    share = client.post(f"/api/rooms/{room.id}/share", json={})
    assert share.status_code == 200
    assert share.json["shared"] is True

    # Whole-room fork.
    whole_res = client.post(f"/api/rooms/{room.id}/fork", json={"private": True})
    assert whole_res.status_code == 200
    whole_fork = db.session.get(Room, whole_res.json["room"]["id"])
    assert whole_fork.instructions == "Always respond with examples."
    assert whole_fork.share_token is None
    assert whole_fork.share_created_at is None

    # Message-level fork.
    msg_res = client.post(f"/api/messages/{msg_ids[0]}/fork", json={"private": True})
    assert msg_res.status_code == 200
    msg_fork = db.session.get(Room, msg_res.json["room"]["id"])
    assert msg_fork.instructions == "Always respond with examples."
    assert msg_fork.share_token is None
    assert msg_fork.share_created_at is None


def test_transcript_exports_include_room_brief(test_app, quiet):
    alice = make_user("alice@example.test", "alice")
    room, msg_ids = make_room(
        "export-brief",
        owner=alice,
        private=True,
        instructions="Use SI units only.",
        lines=[("alice", "How fast is light?"), ("qwen", "299,792,458 m/s")],
    )
    chain.append(
        room.id,
        room.name,
        "user",
        messageId=msg_ids[0],
        username="alice",
        contentSha256=chain.sha256_text("How fast is light?"),
    )
    chain.append(
        room.id,
        room.name,
        "assistant",
        messageId=msg_ids[1],
        username="qwen",
        contentSha256=chain.sha256_text("299,792,458 m/s"),
    )
    chain.checkpoint(room.id)

    client = client_for(test_app, alice)

    jres = client.get(f"/download_chat_history?room_name={room.name}")
    assert jres.status_code == 200
    data = json.loads(jres.data.decode("utf-8"))
    assert data["$schema"] == "opencompletion-transcript/1"
    assert data["room"]["instructions"] == "Use SI units only."
    for msg in data["messages"]:
        ok, why = chain.verify_message(
            msg["content"], msg["chain"], root=data["chain"]["root"]
        )
        assert ok, why

    mres = client.get(f"/download_chat_history_md?room_name={room.name}")
    assert mres.status_code == 200
    md = mres.data.decode("utf-8")
    assert "**Room brief:**" in md
    assert "Use SI units only." in md

    # Without instructions, neither JSON instructions key nor Room brief block appears.
    plain, _ = make_room(
        "export-plain",
        owner=alice,
        private=True,
        lines=[("alice", "Plain chat")],
    )
    jplain = json.loads(
        client.get(f"/download_chat_history?room_name={plain.name}").data.decode(
            "utf-8"
        )
    )
    assert "instructions" not in jplain["room"]
    mplain = client.get(
        f"/download_chat_history_md?room_name={plain.name}"
    ).data.decode("utf-8")
    assert "**Room brief:**" not in mplain


# ---------------------------------------------------------------------------
# 3. Unlisted Share Link Management & /s/<token>
# ---------------------------------------------------------------------------


def test_share_lifecycle_enable_idempotent_rotate_revoke(test_app):
    alice = make_user("alice@example.test", "alice")
    room, _ = make_room("shareable", owner=alice, private=True, lines=[("alice", "Hi")])
    client = client_for(test_app, alice)
    guest = client_for(test_app)

    # Initially unshared.
    init = client.get(f"/api/rooms/{room.id}/share")
    assert init.status_code == 200
    assert init.json == {
        "shared": False,
        "token": None,
        "url": None,
        "created_at": None,
    }

    # Enable share.
    enabled = client.post(f"/api/rooms/{room.id}/share", json={})
    assert enabled.status_code == 200
    token1 = enabled.json["token"]
    assert enabled.json["shared"] is True
    assert token1 and enabled.json["url"] == f"/s/{token1}"
    assert isinstance(enabled.json["created_at"], int)

    # Idempotent without regenerate.
    again = client.post(f"/api/rooms/{room.id}/share", json={})
    assert again.status_code == 200
    assert again.json["token"] == token1

    # Rotate with regenerate=True.
    rotated = client.post(f"/api/rooms/{room.id}/share", json={"regenerate": True})
    assert rotated.status_code == 200
    token2 = rotated.json["token"]
    assert token2 != token1
    assert rotated.json["url"] == f"/s/{token2}"
    assert guest.get(f"/s/{token1}").status_code == 404
    assert guest.get(f"/s/{token2}").status_code == 200

    # Revoke.
    revoked = client.delete(f"/api/rooms/{room.id}/share")
    assert revoked.status_code == 200
    assert revoked.json == {
        "shared": False,
        "token": None,
        "url": None,
        "created_at": None,
    }
    assert guest.get(f"/s/{token2}").status_code == 404
    assert guest.get(f"/s/{token2}/download").status_code == 404
    assert guest.post(f"/api/share/{token2}/fork", json={}).status_code == 404

    actions = [
        json.loads(e.line)["action"]
        for e in chain.events(chain.chain_of(room))
        if e.type == "room_share"
    ]
    assert actions == ["enabled", "rotated", "revoked"]


def test_share_management_access_control(test_app):
    alice = make_user("alice@example.test", "alice")
    bob = make_user("bob@example.test", "bob")
    solo, _ = make_room("solo-share", owner=alice, private=True)
    pub, _ = make_room("pub-share", owner=alice, private=False)

    guest = client_for(test_app)
    bob_client = client_for(test_app, bob)

    # Private room -> 404 to non-owner & guest.
    for stranger in (guest, bob_client):
        assert stranger.get(f"/api/rooms/{solo.id}/share").status_code == 404
        assert stranger.post(f"/api/rooms/{solo.id}/share", json={}).status_code == 404
        assert stranger.delete(f"/api/rooms/{solo.id}/share").status_code == 404

    # Owned public room -> 403 to non-owner & guest.
    for other in (guest, bob_client):
        assert other.get(f"/api/rooms/{pub.id}/share").status_code == 403
        assert other.post(f"/api/rooms/{pub.id}/share", json={}).status_code == 403
        assert other.delete(f"/api/rooms/{pub.id}/share").status_code == 403

    # Guest browser that created a room may manage its share link; another guest cannot.
    creator = client_for(test_app, ip="198.51.100.21")
    created = creator.post("/api/rooms/create", json={"name": "guest-made"})
    assert created.status_code == 200
    room_id = created.json["room"]["id"]

    assert creator.post(f"/api/rooms/{room_id}/share", json={}).status_code == 200
    other_guest = client_for(test_app, ip="198.51.100.22")
    assert other_guest.get(f"/api/rooms/{room_id}/share").status_code == 403
    assert other_guest.post(f"/api/rooms/{room_id}/share", json={}).status_code == 403
    assert other_guest.delete(f"/api/rooms/{room_id}/share").status_code == 403


def test_shared_room_view_renders_brief_messages_files_and_rewrites_links(
    test_app, quiet
):
    from models import Message, db

    alice = make_user("alice@example.test", "alice")
    room, _ = make_room(
        "solo-snap",
        owner=alice,
        private=True,
        title="Quarterly Notes",
        instructions="Keep summaries concise.",
    )
    alice_client = client_for(test_app, alice)
    up = upload_file(alice_client, room.name, b"hello attachment", "notes.txt")
    assert up.status_code == 201
    att_url = up.json["url"]
    att_id = up.json["id"]

    # Visible messages (one with attachment link + </script> payload, one model reply with tool trail).
    m1 = Message(
        username="alice",
        content=f"See [notes]({att_url}) and </script><script>alert(1)</script>",
        room_id=room.id,
    )
    m2 = Message(username="qwen", content="Reviewed the file.", room_id=room.id)
    m2.tool_trail = json.dumps(
        [{"tool": "sandbox_share_file", "label": f"shared {att_url}", "status": "done"}]
    )
    # Hidden messages: deleted & superseded must never show on /s/<token>.
    m_del = Message(username="alice", content="deleted secret", room_id=room.id)
    m_del.deleted_at = 1700000000
    m_sup = Message(username="alice", content="superseded secret", room_id=room.id)
    m_sup.superseded_by_id = 9999

    db.session.add_all([m1, m2, m_del, m_sup])
    db.session.commit()

    chain.append(
        room.id,
        room.name,
        "user",
        messageId=m1.id,
        username="alice",
        contentSha256=chain.sha256_text(m1.content),
    )
    chain.append(
        room.id,
        room.name,
        "assistant",
        messageId=m2.id,
        username="qwen",
        contentSha256=chain.sha256_text(m2.content),
    )
    chain.checkpoint(room.id)

    token = alice_client.post(f"/api/rooms/{room.id}/share", json={}).json["token"]

    guest = client_for(test_app)
    res = guest.get(f"/s/{token}")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    assert "Quarterly Notes" in html
    assert "Shared snapshot (read-only)" in html
    assert "Keep summaries concise." in html
    assert 'id="shared-fork-btn"' in html
    assert 'id="shared-verify-btn"' in html
    assert f"/s/{token}/download?format=json" in html
    assert f"/s/{token}/download?format=md" in html
    assert "deleted secret" not in html
    assert "superseded secret" not in html
    assert "<style" not in html
    assert "</script><script>alert(1)</script>" not in html

    # Parse embedded JSON payload.
    match = re.search(
        r'<script id="shared-room-data" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    assert match is not None
    payload = json.loads(match.group(1))
    assert payload["token"] == token
    assert payload["room"]["instructions"] == "Keep summaries concise."
    assert payload["chain"] is not None and payload["chain"]["root"]
    assert len(payload["messages"]) == 2
    expected_prefix = f"/s/{token}/attachments/{att_id}/"
    assert expected_prefix in payload["messages"][0]["content"]
    assert expected_prefix in payload["messages"][1]["tools"][0]["label"]
    assert len(payload["attachments"]) == 1
    assert payload["attachments"][0]["url"] == f"{expected_prefix}notes.txt"


def test_shared_room_download_json_and_md(test_app, quiet):
    alice = make_user("alice@example.test", "alice")
    room, msg_ids = make_room(
        "dl-shared",
        owner=alice,
        private=True,
        instructions="Show all work.",
        lines=[("alice", "2+2?"), ("qwen", "4")],
    )
    chain.append(
        room.id,
        room.name,
        "user",
        messageId=msg_ids[0],
        username="alice",
        contentSha256=chain.sha256_text("2+2?"),
    )
    chain.append(
        room.id,
        room.name,
        "assistant",
        messageId=msg_ids[1],
        username="qwen",
        contentSha256=chain.sha256_text("4"),
    )
    chain.checkpoint(room.id)

    alice_client = client_for(test_app, alice)
    token = alice_client.post(f"/api/rooms/{room.id}/share", json={}).json["token"]

    guest = client_for(test_app)
    jres = guest.get(f"/s/{token}/download")
    assert jres.status_code == 200
    assert jres.mimetype == "application/json"
    transcript = json.loads(jres.data.decode("utf-8"))
    assert transcript["room"]["instructions"] == "Show all work."
    for msg in transcript["messages"]:
        ok, why = chain.verify_message(
            msg["content"], msg["chain"], root=transcript["chain"]["root"]
        )
        assert ok, why

    mres = guest.get(f"/s/{token}/download?format=md")
    assert mres.status_code == 200
    assert mres.mimetype == "text/markdown"
    md = mres.data.decode("utf-8")
    assert "**Room brief:**" in md
    assert "Show all work." in md
    assert "## Verification" in md

    assert guest.get(f"/s/{token}/download?format=xml").status_code == 400
    assert guest.get("/s/nonexistent-token-123/download").status_code == 404


def test_shared_room_fork_copies_messages_attachments_and_brief(test_app):
    from models import Attachment, Message, Room, db

    alice = make_user("alice@example.test", "alice")
    bob = make_user("bob@example.test", "bob")
    room, _ = make_room(
        "shared-fork-src",
        owner=alice,
        private=True,
        title="Original Solo",
        instructions="Speak like a pirate.",
    )
    alice_client = client_for(test_app, alice)
    up = upload_file(alice_client, room.name, b"treasure map", "map.txt")
    att_url = up.json["url"]
    att_id = up.json["id"]

    msg = Message(username="alice", content=f"Here is {att_url}", room_id=room.id)
    db.session.add(msg)
    db.session.commit()

    token = alice_client.post(f"/api/rooms/{room.id}/share", json={}).json["token"]

    # Guest cannot fork directly via /api/rooms/<id>/fork (private room -> 404).
    guest = client_for(test_app, ip="198.51.100.30")
    assert guest.post(f"/api/rooms/{room.id}/fork", json={}).status_code == 404

    # Guest cannot request a private fork via share link (401).
    assert (
        guest.post(f"/api/share/{token}/fork", json={"private": True}).status_code
        == 401
    )

    # Guest forks into a public room via share link.
    fork_res = guest.post(f"/api/share/{token}/fork", json={})
    assert fork_res.status_code == 200, fork_res.json
    fork_room = db.session.get(Room, fork_res.json["room"]["id"])
    assert not fork_room.is_private
    assert fork_room.forked_from_id == room.id
    assert fork_room.instructions == "Speak like a pirate."
    assert fork_room.share_token is None
    assert fork_room.share_created_at is None

    copied_msgs = Message.visible(fork_room.id).all()
    assert len(copied_msgs) == 1
    # Attachment was copied into the fork with a brand-new public_id.
    fork_att = Attachment.query.filter_by(room_id=fork_room.id).one()
    assert fork_att.public_id != att_id
    assert fork_att.url in copied_msgs[0].content

    # Fork chain records fromShare=True.
    fork_events = chain.events(chain.chain_of(fork_room))
    assert fork_events[0].type == "fork"
    assert json.loads(fork_events[0].line)["fromShare"] is True

    # Signed-in user (Bob) can fork into a Solo room.
    bob_client = client_for(test_app, bob, ip="198.51.100.31")
    bob_fork_res = bob_client.post(f"/api/share/{token}/fork", json={"private": True})
    assert bob_fork_res.status_code == 200
    bob_fork = db.session.get(Room, bob_fork_res.json["room"]["id"])
    assert bob_fork.is_private and bob_fork.owner_id == bob.id
    assert bob_fork.instructions == "Speak like a pirate."
    assert bob_fork.share_token is None


# ---------------------------------------------------------------------------
# 4. Shared Attachments & Room Files Listing API (routes/files.py)
# ---------------------------------------------------------------------------


def test_shared_attachment_serving_and_cross_room_isolation(test_app):
    alice = make_user("alice@example.test", "alice")
    bob = make_user("bob@example.test", "bob")
    room_a, _ = make_room("solo-a", owner=alice, private=True)
    room_b, _ = make_room("solo-b", owner=bob, private=True)

    alice_client = client_for(test_app, alice)
    bob_client = client_for(test_app, bob)
    guest = client_for(test_app)

    a_txt = upload_file(
        alice_client, room_a.name, b"public via share", "notes.txt"
    ).json
    a_svg = upload_file(
        alice_client,
        room_a.name,
        b"<svg><script>1</script></svg>",
        "pic.svg",
        "image/svg+xml",
    ).json
    b_txt = upload_file(bob_client, room_b.name, b"top secret bob", "secret.txt").json

    token_a = alice_client.post(f"/api/rooms/{room_a.id}/share", json={}).json["token"]

    # Direct /attachments/... still blocks guest with 403.
    assert guest.get(a_txt["url"]).status_code == 403

    # Shared route serves room A's files with identical ETag / disposition / CSP rules.
    got = guest.get(f"/s/{token_a}/attachments/{a_txt['id']}/notes.txt")
    assert got.status_code == 200
    assert got.data == b"public via share"
    assert got.headers["X-Content-Type-Options"] == "nosniff"
    assert got.headers["Content-Disposition"].startswith("inline")
    assert "sandbox" in got.headers["Content-Security-Policy"]
    etag = got.headers["ETag"]
    assert (
        guest.get(
            f"/s/{token_a}/attachments/{a_txt['id']}/notes.txt",
            headers={"If-None-Match": etag},
        ).status_code
        == 304
    )

    got_svg = guest.get(f"/s/{token_a}/attachments/{a_svg['id']}/pic.svg")
    assert got_svg.status_code == 200
    assert got_svg.headers["Content-Disposition"].startswith("attachment")
    assert got_svg.mimetype == "application/octet-stream"
    assert "sandbox" in got_svg.headers["Content-Security-Policy"]

    # Cross-room attachment is strictly blocked (404).
    assert (
        guest.get(f"/s/{token_a}/attachments/{b_txt['id']}/secret.txt").status_code
        == 404
    )
    # Mismatched filename within room A redirects to room A's file of that name.
    redir = guest.get(f"/s/{token_a}/attachments/{a_svg['id']}/notes.txt")
    assert redir.status_code == 302
    assert redir.headers["Location"].endswith(
        f"/s/{token_a}/attachments/{a_txt['id']}/notes.txt"
    )
    # Mismatched filename from room B never resolves in room A.
    assert (
        guest.get(f"/s/{token_a}/attachments/{a_txt['id']}/secret.txt").status_code
        == 404
    )

    # Revoking token immediately blocks shared attachment access.
    alice_client.delete(f"/api/rooms/{room_a.id}/share")
    assert (
        guest.get(f"/s/{token_a}/attachments/{a_txt['id']}/notes.txt").status_code
        == 404
    )


def test_list_room_attachments_api(test_app):
    alice = make_user("alice@example.test", "alice")
    bob = make_user("bob@example.test", "bob")
    solo, _ = make_room("files-solo", owner=alice, private=True)
    pub, _ = make_room("files-pub", owner=None, private=False)

    alice_client = client_for(test_app, alice)
    bob_client = client_for(test_app, bob)
    guest = client_for(test_app)

    upload_file(alice_client, solo.name, b"first", "one.txt")
    upload_file(alice_client, solo.name, b"second", "two.txt")
    upload_file(guest, pub.name, b"shared", "pub.txt")

    # Solo room: owner sees files newest-first; others get 404.
    res = alice_client.get(f"/api/rooms/{solo.name}/attachments")
    assert res.status_code == 200
    items = res.json["attachments"]
    assert [a["filename"] for a in items] == ["two.txt", "one.txt"]
    assert items[0]["uploaded_by"] == "alice"
    assert items[0]["created_at"] is not None
    assert items[0]["url"].startswith("/attachments/")

    assert guest.get(f"/api/rooms/{solo.name}/attachments").status_code == 404
    assert bob_client.get(f"/api/rooms/{solo.name}/attachments").status_code == 404
    assert guest.get("/api/rooms/no-such-room/attachments").status_code == 404

    # Public room: guest can list attachments.
    pub_res = guest.get(f"/api/rooms/{pub.name}/attachments")
    assert pub_res.status_code == 200
    assert len(pub_res.json["attachments"]) == 1
    assert pub_res.json["attachments"][0]["filename"] == "pub.txt"
    assert pub_res.json["attachments"][0]["uploaded_by"] == "guest"


# ---------------------------------------------------------------------------
# 5. Command Palette Data API (GET /api/palette/items)
# ---------------------------------------------------------------------------


def test_palette_items_respects_privacy_and_archives(test_app):
    alice = make_user("alice@example.test", "alice")
    bob = make_user("bob@example.test", "bob")

    make_room("alice-solo", owner=alice, private=True, title="Alice Secret")
    make_room("alice-public", owner=alice, private=False, title="Alice Public")
    make_room("alice-archived", owner=alice, private=True, archived=True, title="Old")
    make_room("bob-solo", owner=bob, private=True, title="Bob Secret")
    make_room("open-lobby", owner=None, private=False, title="Open Lobby")
    make_room("archived-pub", owner=None, private=False, archived=True, title="Closed")

    # Guest: no your_rooms, only non-archived public rooms, zero private rooms.
    guest_data = client_for(test_app).get("/api/palette/items").json
    assert guest_data["your_rooms"] == []
    guest_pub_names = {r["name"] for r in guest_data["public_rooms"]}
    assert guest_pub_names == {"alice-public", "open-lobby"}
    for room_item in guest_data["public_rooms"]:
        assert set(room_item.keys()) == {"id", "name", "title", "is_private", "url"}
        assert room_item["url"] == f"/chat/{room_item['name']}"
    assert isinstance(guest_data["activities"], list)
    for act in guest_data["activities"]:
        assert set(act.keys()) == {"title", "path", "kind", "description"}

    # Alice: sees her Solo + her public room under your_rooms, not duplicated in public_rooms,
    # never sees Bob's Solo room or archived rooms.
    alice_data = client_for(test_app, alice).get("/api/palette/items").json
    alice_yours = {r["name"] for r in alice_data["your_rooms"]}
    alice_pubs = {r["name"] for r in alice_data["public_rooms"]}
    assert alice_yours == {"alice-solo", "alice-public"}
    assert alice_pubs == {"open-lobby"}
    assert "bob-solo" not in alice_yours | alice_pubs
    assert "alice-archived" not in alice_yours | alice_pubs
    assert "archived-pub" not in alice_yours | alice_pubs

    # Bob: sees his Solo room only under your_rooms, never Alice's Solo room.
    bob_data = client_for(test_app, bob).get("/api/palette/items").json
    assert {r["name"] for r in bob_data["your_rooms"]} == {"bob-solo"}
    assert {r["name"] for r in bob_data["public_rooms"]} == {
        "alice-public",
        "open-lobby",
    }
