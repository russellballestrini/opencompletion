"""Regression tests for Pass-2 core backend & routes fixes (Worker B1)."""

import base64
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import gevent
import httpx
import openai
import pytest
from sqlalchemy.exc import IntegrityError

sys.path.insert(0, str(Path(__file__).parents[2]))

import app as app_module  # noqa: E402
import auth  # noqa: E402
import bedrock  # noqa: E402
import chain  # noqa: E402
import routes.code as code_routes  # noqa: E402
import routes.rooms as rooms_routes  # noqa: E402
import tools  # noqa: E402
from models import Message, OTPToken, Room, User, db  # noqa: E402


def _make_room(name, **fields):
    room = Room(name=name, **fields)
    db.session.add(room)
    db.session.commit()
    return room


def _chunk(content=None, reasoning=None, finish=None, calls=None):
    delta = SimpleNamespace(
        reasoning_content=reasoning,
        reasoning=None,
        content=content,
        tool_calls=calls,
    )
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


# ── Fix 1: model="" double-reserve room-brick & blank model normalization ────


def test_p2_1_blank_model_normalized_and_no_double_reserve(test_app, monkeypatch):
    room = _make_room("p2-blank-model")
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "emit", lambda *a, **k: None)

    ran = []

    def fake_reply(username, room_name, **kw):
        ran.append((username, room_name, kw.get("model_name")))
        # Never double-reserved even when model_name is empty/None (inflight_key=None)
        assert app_module.streaming_replies.get(room_name) == 1

    g = app_module._spawn_reply(fake_reply, "ada", room.name, model_name="")
    g.join(timeout=2)
    assert len(ran) == 1
    assert room.name not in app_module.streaming_replies
    assert room.name not in app_module.stop_requests

    # Blank / whitespace models are normalized to "None" and do not spend quota or spawn.
    assert app_module.spends_a_model_call(room, ["", "   ", None, "None"]) is False
    app_module.MESSAGE_THROTTLE.reset()
    assert app_module.message_limit_error(room, "hello", ["", "   "]) is None

    spawned = []
    monkeypatch.setattr(
        app_module, "_spawn_reply", lambda *a, **k: spawned.append((a, k))
    )
    app_module.dispatch_message(room, "ada", "hi", ["", "   "])
    assert spawned == []

    sock = app_module.socketio.test_client(test_app)
    try:
        sock.emit(
            "chat_message",
            {"room_name": room.name, "message": "plain chat", "model": "   "},
        )
    finally:
        sock.disconnect()
    assert spawned == []
    assert room.name not in app_module.streaming_replies


# ── Fix 2: notify_tool() outside app context & chain.py safe rollback ────────


def test_p2_2_notify_tool_outside_app_context_and_chain_safe_rollback(
    test_app, monkeypatch
):
    room = _make_room("p2-notify-ctx")
    msg = Message(username="qwen", content="", room_id=room.id)
    db.session.add(msg)
    db.session.commit()
    room_id, room_name, msg_id = room.id, room.name, msg.id

    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module.socketio, "sleep", lambda *a: None)

    reply = app_module.ReplyStream(
        "ada", room_name, "qwen", room_id, (msg_id, "hi", []), None, False, None, []
    )

    # Simulate a background greenlet running without an active Flask app context
    def run_without_ctx():
        # chain.append and chain.checkpoint outside app context never crash on rollback
        assert chain.append(room_id, room_name, "tool", tool="test") is None
        assert chain.checkpoint(room_id) is None

        # ReplyStream.notify_tool wraps chain.append in app.app_context()
        reply.notify_tool(
            {
                "tool": "sandbox_share_file",
                "label": "/tmp/out.txt",
                "where": "sandbox",
                "status": "done",
                "sources": [{"url": "/attachments/1/out.txt", "title": "out.txt"}],
            }
        )

    g = gevent.spawn(run_without_ctx)
    g.join(timeout=2)
    assert g.exception is None
    assert len(reply.tool_events) == 1
    events = chain.events(chain.chain_of(db.session.get(Room, room_id)))
    assert any(e.type == "tool" and e.message_id == msg_id for e in events)


# ── Fix 3: _inflight_replies queues follow-ups instead of dropping messages ──


def test_p2_3_pending_replies_queued_for_claude_and_startup_and_cleaned(
    test_app, monkeypatch
):
    room = _make_room("p2-pending")
    msg1 = Message(username="ada", content="first", room_id=room.id)
    msg2 = Message(username="bob", content="second", room_id=room.id)
    db.session.add_all([msg1, msg2])
    db.session.commit()

    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "emit", lambda *a, **k: None)
    monkeypatch.setenv("OPENCOMPLETION_BEDROCK_MODELS", "anthropic.claude-test")
    app_module._pending_replies.clear()

    gate = gevent.event.Event()
    calls = []

    def slow_claude(username, room_name, **kw):
        calls.append((username, room_name, kw.get("model_name")))
        if len(calls) == 1:
            gate.wait(timeout=2)

    monkeypatch.setattr(app_module, "chat_claude", slow_claude)

    # First message starts chat_claude
    app_module.dispatch_message(
        room, "ada", "first", ["anthropic.claude-test"], message_id=msg1.id
    )
    assert app_module._inflight_replies.get((room.name, "anthropic.claude-test")) == 1

    # Second real user message arrives while chat_claude is in-flight -> queued, not dropped!
    app_module.dispatch_message(
        room, "bob", "second", ["anthropic.claude-test"], message_id=msg2.id
    )
    assert (
        len(app_module._pending_replies.get((room.name, "anthropic.claude-test"), []))
        == 1
    )

    gate.set()
    gevent.sleep(0.1)
    assert len(calls) == 2
    assert calls[1][0] == "bob"
    assert (room.name, "anthropic.claude-test") not in app_module._pending_replies

    # Queue is bounded by STEER_QUEUE_MAX and cleared on stop_room
    for i in range(app_module.STEER_QUEUE_MAX + 5):
        app_module._queue_pending_reply(
            room.name, "qwen", 1000 + i, f"m{i}", "ada", True, None
        )
    assert (
        len(app_module._pending_replies[(room.name, "qwen")])
        == app_module.STEER_QUEUE_MAX
    )
    app_module.stop_room(room.name)
    assert (room.name, "qwen") not in app_module._pending_replies


def test_p2_3_startup_pending_message_drained_into_live_reply(test_app, monkeypatch):
    room = _make_room("p2-startup-drain")
    msg1 = Message(username="ada", content="first", room_id=room.id)
    msg2 = Message(username="bob", content="follow up", room_id=room.id)
    db.session.add_all([msg1, msg2])
    db.session.commit()

    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    app_module._pending_replies.clear()

    ctx = tools.ToolContext(sid="s1")
    app_module._queue_pending_reply(
        room.name, "qwen", msg1.id, "first", "ada", True, ctx
    )
    app_module._queue_pending_reply(
        room.name, "qwen", msg2.id, "follow up", "bob", True, ctx
    )

    reply = app_module.ReplyStream(
        "ada", room.name, "qwen", room.id, (901, "", []), None, True, None, []
    )
    reply.tool_context = ctx
    monkeypatch.setitem(app_module.live_replies, reply.msg_id, reply)

    # msg1 was already read by reply_history (in seen_ids); msg2 was not -> steered!
    app_module._drain_pending_to_reply(reply, seen_ids={msg1.id})
    assert [e[0] for e in reply.steering] == [msg2.id]
    assert (room.name, "qwen") not in app_module._pending_replies


# ── Fix 4: delete_room() does not leak idle rooms into stop_requests ─────────


def test_p2_4_delete_room_does_not_leak_idle_room_into_stop_requests(
    test_app, monkeypatch
):
    user = User(email="del@example.test", display_name="deleter")
    db.session.add(user)
    db.session.commit()
    idle_room = _make_room("p2-idle-del", owner_id=user.id)
    busy_room = _make_room("p2-busy-del", owner_id=user.id)

    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    app_module.stop_requests.discard(idle_room.name)
    app_module.stop_requests.discard(busy_room.name)

    client = test_app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = user.id

    res_idle = client.delete(f"/api/rooms/{idle_room.id}/delete")
    assert res_idle.status_code == 200
    assert idle_room.name not in app_module.stop_requests

    app_module.streaming_replies[busy_room.name] = 1
    app_module._queue_pending_reply(busy_room.name, "qwen", 55, "hi", "ada", True, None)
    try:
        res_busy = client.delete(f"/api/rooms/{busy_room.id}/delete")
        assert res_busy.status_code == 200
        assert busy_room.name in app_module.stop_requests
        assert (busy_room.name, "qwen") not in app_module._pending_replies
    finally:
        app_module.streaming_replies.pop(busy_room.name, None)
        app_module.stop_requests.discard(busy_room.name)


# ── Fix 5: TOCTOU room ownership hijack & IntegrityError handling ────────────


def test_p2_5_toctou_on_join_create_and_handle_message(test_app, monkeypatch):
    owner = User(email="owner@example.test", display_name="owner1")
    intruder = User(email="intruder@example.test", display_name="intruder1")
    db.session.add_all([owner, intruder])
    db.session.commit()

    # 1. on_join IntegrityError race against concurrent private room creation
    race_room_name = "p2-race-private"
    orig_commit = db.session.commit
    state = {"triggered": False}

    def commit_with_race():
        if not state["triggered"]:
            # Check if pending new room with race_room_name is in session.new
            if any(
                isinstance(obj, Room) and obj.name == race_room_name
                for obj in db.session.new
            ):
                state["triggered"] = True
                db.session.rollback()
                # Concurrent creator inserted a private room owned by `owner`
                winner = Room(name=race_room_name, is_private=True, owner_id=owner.id)
                db.session.add(winner)
                orig_commit()
                raise IntegrityError("INSERT INTO rooms", {}, Exception("UNIQUE"))
        return orig_commit()

    monkeypatch.setattr(db.session, "commit", commit_with_race)
    client = test_app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = intruder.id
    sock = app_module.socketio.test_client(test_app, flask_test_client=client)
    try:
        sock.emit("join", {"room_name": race_room_name, "username": "intruder1"})
        received = sock.get_received()
    finally:
        sock.disconnect()

    monkeypatch.setattr(db.session, "commit", orig_commit)
    assert any(ev["name"] == "access_denied" for ev in received)
    saved = Room.query.filter_by(name=race_room_name).one()
    assert saved.owner_id == owner.id
    assert saved.is_private is True

    # 2. create_room_api IntegrityError -> 400
    state_api = {"triggered": False}

    def commit_api_race():
        if not state_api["triggered"] and any(
            isinstance(obj, Room) and obj.name == "p2-api-race"
            for obj in db.session.new
        ):
            state_api["triggered"] = True
            raise IntegrityError("INSERT INTO rooms", {}, Exception("UNIQUE"))
        return orig_commit()

    monkeypatch.setattr(db.session, "commit", commit_api_race)
    res = client.post("/api/rooms/create", json={"name": "p2-api-race"})
    monkeypatch.setattr(db.session, "commit", orig_commit)
    assert res.status_code == 400
    assert "already exists" in res.get_json()["error"].lower()

    # 3. handle_message IntegrityError -> rollback + re-fetch + access check
    state_msg = {"triggered": False}

    def commit_msg_race():
        if not state_msg["triggered"] and any(
            isinstance(obj, Room) and obj.name == "p2-msg-race"
            for obj in db.session.new
        ):
            state_msg["triggered"] = True
            db.session.rollback()
            winner = Room(name="p2-msg-race", is_private=True, owner_id=owner.id)
            db.session.add(winner)
            orig_commit()
            raise IntegrityError("INSERT INTO rooms", {}, Exception("UNIQUE"))
        return orig_commit()

    monkeypatch.setattr(db.session, "commit", commit_msg_race)
    sock2 = app_module.socketio.test_client(test_app, flask_test_client=client)
    try:
        sock2.emit(
            "chat_message",
            {"room_name": "p2-msg-race", "message": "sneak in", "model": "None"},
        )
    finally:
        sock2.disconnect()
    monkeypatch.setattr(db.session, "commit", orig_commit)
    r_msg = Room.query.filter_by(name="p2-msg-race").one()
    assert r_msg.owner_id == owner.id
    assert Message.query.filter_by(room_id=r_msg.id).count() == 0


# ── Fix 6: CSRF Origin scheme validation ─────────────────────────────────────


def test_p2_6_csrf_origin_validates_scheme_and_host(test_app, monkeypatch):
    monkeypatch.delenv("OPENCOMPLETION_PUBLIC_URL", raising=False)
    client = test_app.test_client()

    # Same host, wrong scheme -> rejected
    res = client.post(
        "/api/rooms/create",
        json={"name": "p2-csrf-bad-scheme"},
        headers={"Origin": "https://localhost"},
    )
    assert res.status_code == 403

    # Same scheme + same host -> accepted
    res_ok = client.post(
        "/api/rooms/create",
        json={"name": "p2-csrf-good-origin"},
        headers={"Origin": "http://localhost"},
    )
    assert res_ok.status_code == 200

    # OPENCOMPLETION_PUBLIC_URL allows its exact (scheme, host) only
    monkeypatch.setenv("OPENCOMPLETION_PUBLIC_URL", "https://chat.example")
    res_pub_bad = client.post(
        "/api/rooms/create",
        json={"name": "p2-csrf-pub-http"},
        headers={"Origin": "http://chat.example"},
    )
    assert res_pub_bad.status_code == 403
    res_pub_ok = client.post(
        "/api/rooms/create",
        json={"name": "p2-csrf-pub-https"},
        headers={"Origin": "https://chat.example"},
    )
    assert res_pub_ok.status_code == 200


# ── Fix 7: code_exec_refused() "no" & whitespace parity ──────────────────────


def test_p2_7_code_exec_refused_handles_no_and_whitespace(test_app, monkeypatch):
    for disabled in ("no", " NO ", "off", " OFF ", "0", " false "):
        monkeypatch.setenv("OPENCOMPLETION_GUEST_CODE_EXEC", disabled)
        with test_app.test_request_context("/api/code/execute", method="POST"):
            refused = code_routes.code_exec_refused()
            assert refused is not None and refused[1] == 401

    for enabled in ("", "on", "yes", "1"):
        monkeypatch.setenv("OPENCOMPLETION_GUEST_CODE_EXEC", enabled)
        with test_app.test_request_context("/api/code/execute", method="POST"):
            assert code_routes.code_exec_refused() is None


# ── Fix 8: Cross-room private attachment leakage in _external_image_cache ────


def test_p2_8_external_image_cache_scoped_by_room_id(test_app, monkeypatch):
    room_a = _make_room("p2-priv-a", is_private=True)
    room_b = _make_room("p2-priv-b", is_private=True)
    monkeypatch.setattr(app_module, "_external_image_cache", app_module.Recent(32))

    secret_url = "https://private.example/secret-chart.png"
    secret_bytes = b"\x89PNG\r\n\x1a\nsecret"
    from blob_store import save_attachment

    save_attachment(
        room_a.id,
        secret_bytes,
        "secret-chart.png",
        "image/png",
        "alice",
        source_url=secret_url,
    )

    # Room A finds and caches its own attachment
    found_a = app_module.find_saved_base64_for_url(secret_url, room_a.id)
    assert found_a is not None and found_a.startswith("data:image/png;base64,")

    # Room B MUST NOT receive Room A's cached attachment!
    assert app_module.find_saved_base64_for_url(secret_url, room_b.id) is None

    # Saving fetched image for Room A also does not leak to Room B
    other_url = "https://private.example/other.png"
    other_data = "data:image/png;base64," + base64.b64encode(b"\x89PNGother").decode()
    app_module.save_fetched_image_as_message(other_url, other_data, room_a.id)
    assert app_module.find_saved_base64_for_url(other_url, room_a.id) == other_data
    assert app_module.find_saved_base64_for_url(other_url, room_b.id) is None


# ── Fix 9: Sanitized upstream provider errors ────────────────────────────────


def test_p2_9_safe_provider_error_sanitizes_upstream_exceptions(test_app, monkeypatch):
    req = httpx.Request("POST", "https://vllm-secret.internal:8000/v1/chat/completions")
    status_err = openai.InternalServerError(
        "Bearer sk-supersecret12345678 failed at https://vllm-secret.internal:8000",
        response=httpx.Response(502, request=req),
        body=None,
    )
    assert app_module._safe_provider_error(status_err) == "upstream HTTP 502"

    conn_err = openai.APIConnectionError(request=req)
    assert app_module._safe_provider_error(conn_err) == "upstream connection error"

    timeout_err = openai.APITimeoutError(request=req)
    assert app_module._safe_provider_error(timeout_err) == "upstream request timed out"

    class FakeBotocoreError(Exception):
        def __init__(self):
            super().__init__(
                "User: arn:aws:sts::123456789012:assumed-role/prod is not authorized"
            )
            self.response = {
                "Error": {"Code": "AccessDeniedException"},
                "ResponseMetadata": {"HTTPStatusCode": 403},
            }

    boto_safe = app_module._safe_provider_error(FakeBotocoreError())
    assert boto_safe == "upstream HTTP 403"
    assert "arn:aws" not in boto_safe

    raw_leak = RuntimeError(
        "Failed connecting to http://10.0.1.9:8080/v1 with key sk-proj-abcdef123456"
    )
    safe_raw = app_module._safe_provider_error(raw_leak)
    assert safe_raw == "upstream provider error"
    assert "10.0.1.9" not in safe_raw and "sk-proj" not in safe_raw

    # Benign short error strings remain readable (backwards-compatible)
    assert (
        app_module._safe_provider_error(RuntimeError("no credentials"))
        == "no credentials"
    )

    # ReplyStream.fail never emits leaked URLs/keys into DB or chat
    room = _make_room("p2-err-room")
    msg = Message(username="qwen", content="", room_id=room.id)
    db.session.add(msg)
    db.session.commit()
    emitted = []
    monkeypatch.setattr(
        app_module.socketio,
        "emit",
        lambda ev, data=None, **k: emitted.append((ev, data)),
    )
    reply = app_module.ReplyStream(
        "ada", room.name, "qwen", room.id, (msg.id, "", []), None, False, None, []
    )
    reply.fail(status_err)
    db.session.expire_all()
    saved = db.session.get(Message, msg.id)
    assert "upstream HTTP 502" in saved.content
    assert "sk-supersecret" not in saved.content
    assert "vllm-secret.internal" not in saved.content


# ── Fix 10: Track chat_claude in live_replies (steerable=False) ──────────────


def test_p2_10_chat_claude_tracked_in_live_replies_non_steerable(test_app, monkeypatch):
    room = _make_room("p2-claude-live")
    u_msg = Message(username="ada", content="hello claude", room_id=room.id)
    db.session.add(u_msg)
    db.session.commit()

    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module.socketio, "sleep", lambda *a: None)
    monkeypatch.setattr(app_module.gevent, "spawn", lambda *a, **k: None)

    observed = {}

    def fake_stream(model_name, history, profile, stopped):
        yield "Part 1 "
        # Mid-stream: reply MUST be in live_replies with steerable=False
        live = [r for r in app_module.live_replies.values() if r.room_name == room.name]
        assert len(live) == 1
        r = live[0]
        observed["msg_id"] = r.msg_id
        observed["steerable"] = r.steerable
        observed["snapshot"] = r.snapshot()
        # steer_running_reply skips non-steerable replies
        observed["steered"] = app_module.steer_running_reply(
            room.name,
            model_name,
            u_msg.id,
            "steer attempt",
            "ada",
            tools.ToolContext(sid="s1"),
        )
        yield "Part 2"

    monkeypatch.setattr(bedrock, "stream", fake_stream)
    model = "anthropic.claude-live-test"
    app_module.chat_claude("ada", room.name, model_name=model)

    assert observed["steerable"] is False
    assert observed["steered"] is None
    assert observed["snapshot"]["content"] == "Part 1 "
    assert observed["snapshot"]["streaming"] is True
    # Cleaned up after finish
    assert observed["msg_id"] not in app_module.live_replies


# ── Fix 11: handle_delete_message cancels in-flight ReplyStream ──────────────


def test_p2_11_delete_message_cancels_inflight_reply_stream(test_app, monkeypatch):
    room = _make_room("p2-del-cancel")
    msg = Message(username="qwen", content="partial", room_id=room.id)
    db.session.add(msg)
    db.session.commit()

    monkeypatch.setattr(app_module.socketio, "sleep", lambda *a: None)
    reply = app_module.ReplyStream(
        "ada",
        room.name,
        "qwen",
        room.id,
        (msg.id, "partial", []),
        None,
        False,
        None,
        [],
    )
    reply.prepare(tools.ToolContext(sid="s1"), None)
    monkeypatch.setitem(app_module.live_replies, msg.id, reply)

    sock = app_module.socketio.test_client(test_app)
    try:
        sock.emit("delete_message", {"room_name": room.name, "message_id": msg.id})
    finally:
        sock.disconnect()

    assert app_module.cancellation_requests.get(msg.id) is True
    assert reply.is_stopped() is True
    assert reply.tool_context.stopped() is True

    # consume() immediately stops and closes stream
    closed = []

    class FakeStream:
        def __iter__(self):
            yield _chunk(content="should not stream")

        def close(self):
            closed.append(True)

    reply.consume(FakeStream(), 0)
    assert closed == [True]
    assert "should not stream" not in reply.buffer

    # Cleanup on finish()
    reply.finish()
    assert msg.id not in app_module.cancellation_requests
    assert msg.id not in app_module.live_replies


# ── Fix 12: on_join re-join username leak ────────────────────────────────────


def test_p2_12_on_join_rejoin_same_room_new_username_removes_old(test_app):
    room = _make_room("p2-rejoin")
    sock1 = app_module.socketio.test_client(test_app)
    try:
        sock1.emit("join", {"room_name": room.name, "username": "alice"})
        db.session.expire_all()
        assert "alice" in db.session.get(Room, room.id).get_active_users()

        # Re-join same room with new username -> old username removed
        sock1.emit("join", {"room_name": room.name, "username": "alicia"})
        db.session.expire_all()
        active = db.session.get(Room, room.id).get_active_users()
        assert "alicia" in active
        assert "alice" not in active

        # If another socket holds "alicia", renaming sock1 keeps "alicia" active
        sock2 = app_module.socketio.test_client(test_app)
        try:
            sock2.emit("join", {"room_name": room.name, "username": "alicia"})
            sock1.emit("join", {"room_name": room.name, "username": "ally"})
            db.session.expire_all()
            active2 = db.session.get(Room, room.id).get_active_users()
            assert "ally" in active2
            assert "alicia" in active2
        finally:
            sock2.disconnect()
    finally:
        sock1.disconnect()


# ── Fix 13: open_with_failover() never silently returns None ─────────────────


def test_p2_13_open_with_failover_never_returns_none(monkeypatch):
    a_url, b_url = "http://ep-a.test/v1", "http://ep-b.test/v1"
    client_a = SimpleNamespace(base_url=a_url + "/")
    client_b = SimpleNamespace(base_url=b_url + "/")
    monkeypatch.setattr(
        app_module,
        "MODEL_ENDPOINTS",
        {"m-fail": [(client_a, a_url), (client_b, b_url)]},
    )
    monkeypatch.setattr(app_module, "_endpoint_health", {a_url: (False, time.time())})

    # First health check says b is healthy (so i==0 skips), then b flips unhealthy
    health_calls = iter([True, False])
    monkeypatch.setattr(
        app_module, "endpoint_is_healthy", lambda c, u: next(health_calls, False)
    )

    with pytest.raises(RuntimeError, match="No healthy model endpoint available"):
        app_module.open_with_failover(client_a, "m-fail", lambda c: "never")


# ── Fix 14: fork_conversation() title truncation ─────────────────────────────


def test_p2_14_fork_conversation_truncates_title_to_title_max(test_app):
    long_title = "T" * rooms_routes.TITLE_MAX
    src = _make_room("p2-fork-src", title=long_title)
    db.session.add(Message(username="ada", content="hello", room_id=src.id))
    db.session.commit()

    client = test_app.test_client()
    res = client.post(f"/api/rooms/{src.id}/fork", json={})
    assert res.status_code == 200
    forked_id = res.get_json()["room"]["id"]
    forked = db.session.get(Room, forked_id)
    assert forked.title.startswith("Fork of ")
    assert len(forked.title) == rooms_routes.TITLE_MAX


# ── Fix 15: Atomic OTP redemption & bounded _otp_failures ────────────────────


def test_p2_15_atomic_otp_redemption_and_bounded_otp_failures(test_app, monkeypatch):
    auth._otp_failures.clear()
    token = auth.create_otp_token("otp@example.test")

    # Simulate a concurrent loser where conditional UPDATE matches 0 rows
    orig_query = OTPToken.query

    class FakeFiltered:
        def __init__(self, real_q):
            self._real = real_q

        def first(self):
            return self._real.first()

        def all(self):
            return self._real.all()

        def update(self, values):
            return 0  # concurrent request already redeemed it

    class FakeQuery:
        def filter_by(self, **kw):
            return FakeFiltered(orig_query.filter_by(**kw))

    monkeypatch.setattr(OTPToken, "query", FakeQuery())
    assert auth.verify_otp("otp@example.test", token.otp_code) is None
    monkeypatch.undo()

    # Real redemption succeeds once, second attempt fails
    assert auth.verify_otp("otp@example.test", token.otp_code) is token
    assert auth.verify_otp("otp@example.test", token.otp_code) is None

    # Bounded _otp_failures: prunes expired & caps at MAX_OTP_FAILURE_ENTRIES
    monkeypatch.setattr(auth, "MAX_OTP_FAILURE_ENTRIES", 3)
    auth._otp_failures.clear()
    now = time.monotonic()
    auth._otp_failures["stale@example.test"] = (1, now - auth.OTP_FAILURE_TTL - 5)
    for i in range(5):
        auth._otp_failures[f"u{i}@example.test"] = (1, now)
    auth._prune_otp_failures(now)
    assert "stale@example.test" not in auth._otp_failures
    assert len(auth._otp_failures) <= 3
    auth._otp_failures.clear()


# ── Fix 16: backfill_blobs() skips soft-deleted messages ─────────────────────


def test_p2_16_backfill_blobs_skips_soft_deleted_messages(test_app):
    room = _make_room("p2-backfill-del")
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    b64 = base64.b64encode(png).decode()
    content = f'<img src="data:image/png;base64,{b64}">'
    msg = Message(username="ada", content=content, room_id=room.id)
    db.session.add(msg)
    db.session.commit()

    chain.append(
        room.id,
        room.name,
        "user",
        messageId=msg.id,
        username="ada",
        contentSha256=chain.sha256_text(content),
    )
    msg.deleted_at = int(time.time())
    msg.deleted_by = "ada"
    db.session.commit()
    chain.append(
        room.id,
        room.name,
        "delete",
        messageId=msg.id,
        username="ada",
        by="ada",
    )
    assert chain.verify(chain.chain_of(room))["ok"]

    moved, changed = app_module.backfill_blobs()
    assert (moved, changed) == (0, 0)
    db.session.expire_all()
    assert [e.type for e in chain.events(chain.chain_of(room))] == ["user", "delete"]
    assert chain.verify(chain.chain_of(room))["ok"]
