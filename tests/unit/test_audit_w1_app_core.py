"""Regression tests for worker w1-app-core (app.py, fade.py, sampling.py, bedrock.py)."""

import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import gevent
import httpx
import openai
import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))

import app as app_module
import bedrock
import chain
import fade
import routes
import sampling
import tools
from models import ActivityState, Message, Room, User, UserSession, db


def _chunk(content=None, reasoning=None, finish=None, calls=None):
    delta = SimpleNamespace(
        reasoning_content=reasoning,
        reasoning=None,
        content=content,
        tool_calls=calls,
    )
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


def _bad_request(msg):
    req = httpx.Request("POST", "http://model.test/v1/chat/completions")
    return openai.BadRequestError(
        msg, response=httpx.Response(400, request=req), body=None
    )


def _limit(monkeypatch, throttle, count, seconds=600):
    throttle.reset()
    monkeypatch.setattr(throttle, "count", count)
    monkeypatch.setattr(throttle, "seconds", seconds)


def _make_room(name, **fields):
    room = Room(name=name, **fields)
    db.session.add(room)
    db.session.commit()
    return room


# ── C2: Base64 image data URLs counted as fixed estimate ─────────────────────


def test_c2_base64_image_data_url_uses_fixed_estimate():
    huge_b64 = "data:image/png;base64," + ("A" * 500_000)
    messages = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "describe this"},
                {"type": "image_url", "image_url": {"url": huge_b64}},
            ],
        },
    ]
    chars = sampling.prompt_chars({"messages": messages})
    assert chars < 10_000
    assert chars >= sampling.IMAGE_ESTIMATE_CHARS
    toks = fade.tokens(messages, None, 3.0)
    assert toks < 4_000
    # Conversation is NOT wiped out by a 500KB base64 image in a 16k window.
    out, step = fade.fit(messages, None, 16_000, 3.0)
    assert step == 0
    assert out == messages


# ── H1 (defensive) + H11: Bedrock & SYSTEM_USERS ─────────────────────────────


def test_h11_bedrock_messages_drops_leading_assistant_and_request_omits_top_p():
    history = [
        {"role": "assistant", "content": "orphan earlier reply"},
        {"role": "assistant", "content": "another orphan"},
        {"role": "user", "content": "real question"},
        {"role": "assistant", "content": "real answer"},
        {"role": "user", "content": "follow up"},
    ]
    cleaned = bedrock.messages(history)
    assert cleaned[0]["role"] == "user"
    assert cleaned == [
        {"role": "user", "content": "real question"},
        {"role": "assistant", "content": "real answer"},
        {"role": "user", "content": "follow up"},
    ]
    assert bedrock.messages([{"role": "assistant", "content": "only assistant"}]) == []

    req = bedrock.request("us.anthropic.claude-sonnet-4-5", history)
    body = json.loads(req["body"])
    assert "top_p" not in body
    assert "top_k" not in body
    assert body["temperature"] == 0


def test_h1_h11_bedrock_models_in_system_users_and_authenticated_name_guarded(
    test_app, monkeypatch
):
    monkeypatch.setenv("OPENCOMPLETION_BEDROCK_MODELS", "us.anthropic.claude-4-5")
    assert bedrock.models() == ["us.anthropic.claude-4-5"]
    assert app_module.is_system_user("us.anthropic.claude-4-5")

    monkeypatch.setattr(app_module, "SYSTEM_USERS", ["qwen-3", "system"])
    for bad_name in ("System", "qwen-3", "us.anthropic.claude-4-5"):
        user = SimpleNamespace(id=1, display_name=bad_name)
        monkeypatch.setattr(app_module.auth, "get_current_user", lambda u=user: u)
        resolved = app_module.resolve_username("ignored")
        assert resolved == f"{bad_name} (user)"

    good = SimpleNamespace(id=2, display_name="ada")
    monkeypatch.setattr(app_module.auth, "get_current_user", lambda: good)
    assert app_module.resolve_username("ignored") == "ada"


# ── H2: Cross-user browser-tool & CODE_THROTTLE steering hijacking ───────────


def test_h2_steering_blocks_cross_user_browser_and_unsandbox_hijack(
    test_app, monkeypatch
):
    _make_room("h2-room")
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)

    # Browser tool: different sid cannot read mid-reply, same sid can.
    reply_browser = app_module.ReplyStream(
        "ada", "h2-room", "qwen", 1, (10, "", []), None, False, None, []
    )
    reply_browser.tool_context = tools.ToolContext(sid="sid-ada", address="10.0.0.1")
    reply_browser.offered_where = {"web_search": "browser"}
    monkeypatch.setattr(
        tools, "offered", lambda ctx: {"web_search": "browser"} if ctx else {}
    )
    monkeypatch.setitem(app_module.live_replies, 10, reply_browser)

    app_module.steer_running_reply(
        "h2-room",
        "qwen",
        101,
        "from bob",
        "bob",
        tools.ToolContext(sid="sid-bob", address="10.0.0.2"),
    )
    assert reply_browser.steering[-1][4] is False

    app_module.steer_running_reply(
        "h2-room",
        "qwen",
        102,
        "from ada",
        "ada",
        tools.ToolContext(sid="sid-ada", address="10.0.0.1"),
    )
    assert reply_browser.steering[-1][4] is True

    # Unsandbox tool: different IP address cannot read mid-reply, same IP can.
    reply_code = app_module.ReplyStream(
        "ada", "h2-room", "qwen2", 1, (11, "", []), None, False, None, []
    )
    reply_code.tool_context = tools.ToolContext(sid="sid-ada", address="10.0.0.1")
    reply_code.offered_where = {"run_code": "unsandbox"}
    monkeypatch.setattr(
        tools, "offered", lambda ctx: {"run_code": "unsandbox"} if ctx else {}
    )
    monkeypatch.setitem(app_module.live_replies, 11, reply_code)

    app_module.steer_running_reply(
        "h2-room",
        "qwen2",
        201,
        "from bob",
        "bob",
        tools.ToolContext(sid="sid-bob", address="10.0.0.2"),
    )
    assert reply_code.steering[-1][4] is False

    app_module.steer_running_reply(
        "h2-room",
        "qwen2",
        202,
        "from same ip",
        "ada",
        tools.ToolContext(sid="sid-ada-2", address="10.0.0.1"),
    )
    assert reply_code.steering[-1][4] is True


# ── H4: Rate-limit bypasses in handle_message & handle_edit_and_resend ───────


def test_h4_multiline_model_command_and_edit_resend_limits(test_app, monkeypatch):
    spawned = []
    monkeypatch.setattr(
        app_module.gevent, "spawn", lambda fn, *a, **k: spawned.append((fn, a, k))
    )
    monkeypatch.setattr(app_module, "SYSTEM_USERS", ["m1", "m2", "m3", "system"])
    _limit(monkeypatch, app_module.MESSAGE_THROTTLE, 1)
    _make_room("h4-room")

    sock = app_module.socketio.test_client(
        app_module.app, flask_test_client=test_app.test_client()
    )
    sock.emit("join", {"room_name": "h4-room", "username": "ada"})
    sock.get_received()

    # Multi-line /title new must count against MESSAGE_THROTTLE even with model="None"
    sock.emit(
        "chat_message",
        {
            "room_name": "h4-room",
            "username": "ada",
            "message": "hello\n/title new",
            "model": "None",
        },
    )
    sock.get_received()
    sock.emit(
        "chat_message",
        {
            "room_name": "h4-room",
            "username": "ada",
            "message": "hello\n/activity info",
            "model": "None",
        },
    )
    events = [e["args"][0] for e in sock.get_received() if e["name"] == "chat_message"]
    assert any("Too many messages to models" in e["content"] for e in events)

    # edit_and_resend counts each distinct model (3 models > limit of 2 -> refused)
    _limit(monkeypatch, app_module.MESSAGE_THROTTLE, 2)
    room = Room.query.filter_by(name="h4-room").one()
    prompt = Message(username="ada", content="compare", room_id=room.id)
    db.session.add(prompt)
    db.session.commit()
    for m in ("m1", "m2", "m3"):
        db.session.add(Message(username=m, content=f"ans {m}", room_id=room.id))
    db.session.commit()

    sock.emit(
        "edit_and_resend",
        {"room_name": "h4-room", "message_id": prompt.id, "content": "compare again"},
    )
    refused = [
        e["args"][0] for e in sock.get_received() if e["name"] == "edit_resend_refused"
    ]
    assert refused and "Too many messages to models" in refused[0]["error"]

    # edit_and_resend with /title new counts against MESSAGE_THROTTLE even with model="None"
    _limit(monkeypatch, app_module.MESSAGE_THROTTLE, 1)
    p2 = Message(username="ada", content="plain", room_id=room.id)
    db.session.add(p2)
    db.session.commit()
    sock.emit(
        "edit_and_resend",
        {
            "room_name": "h4-room",
            "message_id": p2.id,
            "content": "x\n/title new",
            "model": "None",
        },
    )
    sock.get_received()
    p3 = Message.visible(room.id).order_by(Message.id.desc()).first()
    sock.emit(
        "edit_and_resend",
        {
            "room_name": "h4-room",
            "message_id": p3.id,
            "content": "y\n/title new",
            "model": "None",
        },
    )
    refused = [
        e["args"][0] for e in sock.get_received() if e["name"] == "edit_resend_refused"
    ]
    assert refused and "Too many messages to models" in refused[0]["error"]

    # edit_and_resend in an activity enforces ACTIVITY_THROTTLE
    _limit(monkeypatch, app_module.ACTIVITY_THROTTLE, 1)
    db.session.add(
        ActivityState(
            room_id=room.id,
            section_id="s",
            step_id="q",
            max_attempts=3,
            s3_file_path="research/x.yaml",
        )
    )
    db.session.commit()
    sock.emit(
        "edit_and_resend",
        {"room_name": "h4-room", "message_id": p3.id, "content": "answer 1"},
    )
    sock.get_received()
    p4 = Message.visible(room.id).order_by(Message.id.desc()).first()
    sock.emit(
        "edit_and_resend",
        {"room_name": "h4-room", "message_id": p4.id, "content": "answer 2"},
    )
    refused = [
        e["args"][0] for e in sock.get_received() if e["name"] == "edit_resend_refused"
    ]
    assert refused and "Too many activity answers" in refused[0]["error"]


# ── H6: /title new authorization, None guard, truncation & chaining ──────────


def test_h6_title_new_requires_owner_and_chains_confirmation(test_app, monkeypatch):
    owner = User(email="owner@example.test", display_name="owner")
    other = User(email="other@example.test", display_name="other")
    db.session.add_all([owner, other])
    db.session.commit()
    room = _make_room("owned-room", owner_id=owner.id)

    spawned = []
    monkeypatch.setattr(
        app_module.gevent, "spawn", lambda fn, *a, **k: spawned.append((fn, a, k))
    )

    def client_for(user):
        http = test_app.test_client()
        with http.session_transaction() as sess:
            sess["user_id"] = user.id
        s = app_module.socketio.test_client(app_module.app, flask_test_client=http)
        s.emit("join", {"room_name": "owned-room", "username": user.display_name})
        s.get_received()
        return s

    bob_sock = client_for(other)
    bob_sock.emit(
        "chat_message",
        {
            "room_name": "owned-room",
            "username": "other",
            "message": "/title new",
            "model": "None",
        },
    )
    msgs = [
        e["args"][0] for e in bob_sock.get_received() if e["name"] == "chat_message"
    ]
    assert any("owner can rename" in m["content"] for m in msgs)
    assert not any(fn is app_module.generate_new_title for fn, _, _ in spawned)

    owner_sock = client_for(owner)
    owner_sock.emit(
        "chat_message",
        {
            "room_name": "owned-room",
            "username": "owner",
            "message": "/title new",
            "model": "None",
        },
    )
    assert any(fn is app_module.generate_new_title for fn, _, _ in spawned)

    # Guard None content from model, truncate long titles, and chain confirmation.
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(
        app_module,
        "get_openai_client_and_model",
        lambda *a, **k: (object(), "m"),
    )
    monkeypatch.setattr(
        app_module,
        "create_completion_skip_thinking",
        lambda *a, **k: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=None))]
        ),
    )
    app_module.generate_new_title("owned-room", "owner")
    assert db.session.get(Room, room.id).title is None

    long_title = "Very Long Title " * 20
    monkeypatch.setattr(
        app_module,
        "create_completion_skip_thinking",
        lambda *a, **k: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=long_title))]
        ),
    )
    app_module.generate_new_title("owned-room", "owner")
    db.session.expire_all()
    saved_room = db.session.get(Room, room.id)
    assert saved_room.title and len(saved_room.title) <= 100
    assert chain.verify(chain.chain_of(saved_room))["ok"]


# ── H7: Deleted Solo room resurrection prevention ────────────────────────────


def test_h7_background_workers_do_not_resurrect_deleted_room(test_app, monkeypatch):
    assert routes.DEPS["stop_requests"] is app_module.stop_requests
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module.socketio, "sleep", lambda *a: None)

    ghost = "deleted-solo-room"
    assert Room.query.filter_by(name=ghost).first() is None

    assert app_module.reply_history(ghost, "qwen") == (None, [])
    app_module.generate_new_title(ghost, "ada")
    app_module.title_untitled_room(ghost)
    app_module.cancel_generation(ghost)
    app_module.generate_image(ghost, "draw a cat", "ada", "dall-e-3")

    reply = app_module.ReplyStream(
        "ada", ghost, "qwen", 999, (999, "", []), None, False, None, []
    )
    assert reply.still_said(1) is False
    reply.take_steer(1, "hello", "ada", tools.ToolContext(sid="s"), False)
    spawned = []
    monkeypatch.setattr(
        app_module.gevent, "spawn", lambda *a, **k: spawned.append((a, k))
    )
    app_module.follow_steering(reply, False)
    assert spawned == []
    assert Room.query.filter_by(name=ghost).first() is None


# ── H8: generate_image removes OpenAI() fallback & supports failover ─────────


def test_h8_generate_image_no_openai_fallback_and_fails_over(test_app, monkeypatch):
    room = _make_room("img-room")
    emitted = []
    monkeypatch.setattr(
        app_module.socketio, "emit", lambda *a, **k: emitted.append((a, k))
    )
    monkeypatch.setattr(app_module, "MODEL_CLIENT_MAP", {})
    monkeypatch.setattr(app_module, "MODEL_ENDPOINTS", {})
    monkeypatch.setattr(app_module, "_endpoint_health", {})
    monkeypatch.setattr(
        app_module,
        "OpenAI",
        lambda *a, **k: pytest.fail("bare OpenAI() fallback must not be called"),
    )

    # Unconfigured image model fails cleanly without calling OpenAI()
    app_module.generate_image("img-room", "a cat", "ada", "dall-e-3")
    msg = Message.query.filter_by(room_id=room.id, username="dall-e-3").one()
    assert "not configured" in msg.content
    assert chain.verify(chain.chain_of(room))["ok"]

    # Multi-endpoint failover for image generation
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()
    a_url, b_url = "http://img-a.test/v1", "http://img-b.test/v1"

    def fail_generate(**kw):
        raise openai.APIConnectionError(request=httpx.Request("POST", a_url))

    def ok_generate(**kw):
        return SimpleNamespace(
            output_format="png",
            data=[SimpleNamespace(b64_json=png_b64, revised_prompt="cute cat")],
        )

    client_a = SimpleNamespace(
        base_url=a_url + "/", images=SimpleNamespace(generate=fail_generate)
    )
    client_b = SimpleNamespace(
        base_url=b_url + "/", images=SimpleNamespace(generate=ok_generate)
    )
    monkeypatch.setattr(
        app_module,
        "MODEL_ENDPOINTS",
        {"dall-e-3": [(client_a, a_url), (client_b, b_url)]},
    )
    monkeypatch.setattr(app_module, "MODEL_CLIENT_MAP", {"dall-e-3": (client_a, a_url)})
    monkeypatch.setattr(app_module, "endpoint_is_healthy", lambda c, u: True)

    app_module.generate_image("img-room", "a cat", "ada", "dall-e-3")
    msgs = (
        Message.query.filter_by(room_id=room.id, username="dall-e-3")
        .order_by(Message.id)
        .all()
    )
    assert len(msgs) == 2
    assert "/attachments/" in msgs[-1].content
    assert "cute cat" in msgs[-1].content
    assert chain.verify(chain.chain_of(room))["ok"]


# ── H9: Stale finish_reason & closing stream on repetition guard ─────────────


def test_h9_finish_reason_reset_lost_call_guards_and_close_on_loop(
    test_app, monkeypatch
):
    _make_room("h9-room")
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module.socketio, "sleep", lambda *a: None)

    reply = app_module.ReplyStream(
        "ada", "h9-room", "qwen", 1, (50, "", []), None, True, None, []
    )
    reply.tool_calls = tools.ToolCallCollector()
    reply.finish_reason = "tool_calls"

    # consume() resets finish_reason so an empty/no-finish stream cannot reuse stale value
    reply.consume(iter([_chunk(content="hi")]), 0)
    assert reply.finish_reason is None
    assert reply.lost_call() is False

    # lost_call() returns False when stopped, looped, or notice is set
    reply.finish_reason = "tool_calls"
    app_module.stop_requests.add("h9-room")
    try:
        assert reply.lost_call() is False
    finally:
        app_module.stop_requests.discard("h9-room")
    reply.looped = ("reply", "x")
    assert reply.lost_call() is False
    reply.looped = None
    reply.notice = "broke"
    assert reply.lost_call() is False

    # carry_on() resets finish_reason
    reply.notice = ""
    reply.finish_reason = "tool_calls"
    reply.carry_on(RuntimeError("drop"), 0)
    assert reply.finish_reason is None

    # Guard triggers immediately close chunks
    class ClosingLoop:
        closed = False

        def __iter__(self):
            for _ in range(100):
                yield _chunk(content="- repeat line!\n")

        def close(self):
            self.closed = True

    stream = ClosingLoop()
    looped, _, _ = reply.consume(stream, 0)
    assert looped is not None and looped[0] == "reply"
    assert stream.closed is True


# ── H10: open_with_failover updates ReplyStream.openai_client & skips down pin ─


def test_h10_failover_updates_reply_client_and_skips_cached_unhealthy(
    test_app, monkeypatch
):
    a_url, b_url = "http://ep-a.test/v1", "http://ep-b.test/v1"
    a_calls, b_calls = [], []

    def fail_a(**kw):
        a_calls.append(kw)
        raise openai.APIConnectionError(request=httpx.Request("POST", a_url))

    def ok_b(**kw):
        b_calls.append(kw)
        return iter([_chunk(content="ok")])

    client_a = SimpleNamespace(
        base_url=a_url + "/",
        chat=SimpleNamespace(completions=SimpleNamespace(create=fail_a)),
    )
    client_b = SimpleNamespace(
        base_url=b_url + "/",
        chat=SimpleNamespace(completions=SimpleNamespace(create=ok_b)),
    )
    monkeypatch.setattr(
        app_module, "MODEL_ENDPOINTS", {"qwen": [(client_a, a_url), (client_b, b_url)]}
    )
    monkeypatch.setattr(app_module, "MODEL_CLIENT_MAP", {"qwen": (client_a, a_url)})
    monkeypatch.setattr(app_module, "_endpoint_health", {})
    monkeypatch.setattr(app_module, "endpoint_is_healthy", lambda c, u: u == b_url)

    reply = app_module.ReplyStream(
        "ada", "lobby", "qwen", 1, (60, "", []), None, False, client_a, []
    )
    reply.prepare(tools.ToolContext(sid="s"), None)

    seen_oversee_clients = []
    monkeypatch.setattr(
        app_module,
        "oversee_delegate",
        lambda c, m, d: seen_oversee_clients.append(c) or "CONTINUE",
    )

    reply.open_ask({"model": "qwen", "messages": []}, skip_thinking=True)
    assert reply.openai_client is client_b
    # Dynamic lambda in prepare() picks up updated self.openai_client!
    reply.tool_context.oversee({})
    assert seen_oversee_clients == [client_b]

    # Now a_url is cached unhealthy -> next open_with_failover skips i==0 without calling client_a
    a_calls.clear()
    b_calls.clear()
    app_module.open_with_failover(
        client_a, "qwen", lambda c: c.chat.completions.create(model="qwen")
    )
    assert a_calls == []
    assert len(b_calls) == 1


# ── H12: Bare models & tool-refusal retry strip tool_calls & role: tool ──────


def test_h12_bare_history_and_tool_refusal_retry_strip_tools(test_app, monkeypatch):
    room = _make_room("h12-room")
    monkeypatch.setenv("OPENCOMPLETION_WEB_SEARCH", "on")
    monkeypatch.setattr(app_module, "SYSTEM_USERS", ["qwen", "system"])
    trail = [
        {
            "tool": "web_search",
            "status": "done",
            "at": 8,
            "arguments": {"query": "elmo"},
            "result": {"results": []},
        }
    ]
    db.session.add(Message(username="ada", content="who is elmo?", room_id=room.id))
    assistant_msg = Message(
        username="qwen", content="Looking. Elmo is red.", room_id=room.id
    )
    assistant_msg.tool_trail = json.dumps(trail)
    db.session.add(assistant_msg)
    db.session.commit()

    # Non-bare includes tool turns; bare emits plain assistant text only
    _, rich = app_module.reply_history("h12-room", "qwen", bare=False)
    assert any(m.get("role") == "tool" for m in rich)
    _, plain = app_module.reply_history("h12-room", "qwen", bare=True)
    assert not any(m.get("role") == "tool" for m in plain)
    assert not any(m.get("tool_calls") for m in plain)
    assert plain[-1] == {"role": "assistant", "content": "Looking. Elmo is red."}

    # open_completion tool-refusal retry strips tool_calls and role: tool
    sent_asks = []

    def create(**kw):
        sent_asks.append(kw)
        if "tools" in kw:
            raise _bad_request("tools param requires --jinja flag")
        return "ok"

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    msgs = (
        [tools.guidance(tools.ToolContext(sid="s"))]
        + rich
        + [{"role": "user", "content": "and grover?"}]
    )
    out = app_module.open_completion(
        client, {"model": "qwen", "messages": msgs, "tools": [tools.WEB_SEARCH]}
    )
    assert out == "ok" and len(sent_asks) == 2
    retry_msgs = sent_asks[1]["messages"]
    assert not any(m.get("role") == "tool" for m in retry_msgs)
    assert not any(m.get("tool_calls") for m in retry_msgs)
    assert not any(tools.is_guidance(m) for m in retry_msgs)
    assert any(
        m.get("role") == "assistant" and "Elmo is red." in m.get("content", "")
        for m in retry_msgs
    )


# ── M1, M2, M3, M4, M5, M28: Socket validation, live edit, resume, order ─────


def test_m1_m28_socket_validation_session_upsert_and_ordered_history(
    test_app, monkeypatch
):
    r1 = _make_room("room-a")
    _make_room("room-b")
    for text in ("one", "two", "three"):
        db.session.add(Message(username="ada", content=text, room_id=r1.id))
    db.session.commit()

    sock = app_module.socketio.test_client(
        app_module.app, flask_test_client=test_app.test_client()
    )
    # Non-dict & malformed payloads never crash any handler
    for event in (
        "join",
        "chat_message",
        "stop_replies",
        "delete_message",
        "restore_message",
        "update_message",
        "edit_and_resend",
        "get_activity_status",
    ):
        for bad in (None, "str", 123, [], {"room_name": 42, "message_id": True}):
            sock.emit(event, bad)
    sock.get_received()

    # Join room-a, verify ordered history, then switch to room-b -> upsert UserSession
    sock.emit("join", {"room_name": "room-a", "username": "ada"})
    prev = [
        e["args"][0]["content"]
        for e in sock.get_received()
        if e["name"] == "previous_messages"
    ]
    assert prev == ["one", "two", "three"]
    assert UserSession.query.count() == 1

    sock.emit("join", {"room_name": "room-b", "username": "ada"})
    sock.get_received()
    sessions = UserSession.query.all()
    assert len(sessions) == 1 and sessions[0].room_name == "room-b"


def test_m2_m3_m4_m5_live_edit_refused_deleted_guard_resume_and_aside(
    test_app, monkeypatch
):
    room = _make_room("m2-room")
    msg = Message(username="qwen", content="partial", room_id=room.id)
    db.session.add(msg)
    db.session.commit()

    reply = app_module.ReplyStream(
        "ada", "m2-room", "qwen", room.id, (msg.id, "partial", []), None, True, None, []
    )
    monkeypatch.setitem(app_module.live_replies, msg.id, reply)

    sock = app_module.socketio.test_client(
        app_module.app, flask_test_client=test_app.test_client()
    )
    sock.emit("join", {"room_name": "m2-room", "username": "ada"})
    sock.get_received()

    # M2: update_message refused while message_id is in live_replies
    sock.emit(
        "update_message",
        {"room_name": "m2-room", "message_id": msg.id, "content": "hijacked"},
    )
    assert not [e for e in sock.get_received() if e["name"] == "message_updated"]
    db.session.expire_all()
    assert db.session.get(Message, msg.id).content == "partial"

    # M4: thinking_parts appended BEFORE socketio.emit / sleep(0)
    seen_during_emit = []
    monkeypatch.setattr(
        app_module.socketio,
        "emit",
        lambda *a, **k: seen_during_emit.append(list(reply.thinking_parts)),
    )
    monkeypatch.setattr(app_module.socketio, "sleep", lambda *a: None)
    reply.consume(iter([_chunk(reasoning="deep thought")]), 0)
    assert seen_during_emit == [["deep thought"]]

    # M5: aside_now filters out deleted queued steering messages
    steered_msg = Message(username="bob", content="secret steer", room_id=room.id)
    db.session.add(steered_msg)
    db.session.commit()
    reply.take_steer(
        steered_msg.id, "secret steer", "bob", tools.ToolContext(sid="sb"), False
    )
    assert "secret steer" in (app_module.aside_now("m2-room") or "")
    steered_msg.deleted_at = 100
    db.session.commit()
    assert "secret steer" not in (app_module.aside_now("m2-room") or "")

    # M2: deleted row blocks save_progress, fail, finish
    msg.deleted_at = 100
    msg.resume_state = json.dumps({"calls": [{"id": "c1"}]})
    db.session.commit()
    reply.buffer = "overwritten"
    reply.save_progress([{"tool": "web_search", "status": "done"}])
    reply.finish()
    db.session.expire_all()
    assert db.session.get(Message, msg.id).content == "partial"

    # M3: resume_interrupted_replies skips superseded rows, and delete clears resume_state
    sup = Message(username="qwen", content="old", room_id=room.id)
    sup.superseded_by_id = msg.id
    sup.resume_state = json.dumps({"calls": [{"id": "c1"}]})
    db.session.add(sup)
    db.session.commit()
    spawned = []
    monkeypatch.setattr(
        app_module.gevent, "spawn", lambda *a, **k: spawned.append((a, k))
    )
    assert app_module.resume_interrupted_replies() == 0
    assert spawned == []

    active = Message(username="qwen", content="running", room_id=room.id)
    active.resume_state = json.dumps({"calls": [{"id": "c2"}]})
    db.session.add(active)
    db.session.commit()
    sock.emit("delete_message", {"room_name": "m2-room", "message_id": active.id})
    db.session.expire_all()
    assert db.session.get(Message, active.id).resume_state is None


# ── M6: Synchronous streaming_replies reservation & duplicate suppression ────


def test_m6_synchronous_reservation_blocks_duplicate_concurrent_reply(
    test_app, monkeypatch
):
    room = _make_room("m6-room")
    gate = gevent.event.Event()
    calls = []

    def slow_reply(username, room_name, **kw):
        calls.append((username, room_name, kw.get("model_name")))
        gate.wait(timeout=2)

    monkeypatch.setattr(app_module, "chat_gpt", slow_reply)
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "emit", lambda *a, **k: None)

    app_module.dispatch_message(room, "ada", "first", ["qwen"])
    # Reserved synchronously before greenlet even runs!
    assert app_module.streaming_replies.get("m6-room") == 1
    assert app_module._inflight_replies.get(("m6-room", "qwen")) == 1

    # Second concurrent dispatch for same (room, model) is suppressed
    app_module.dispatch_message(room, "bob", "second", ["qwen"])
    assert app_module.streaming_replies.get("m6-room") == 1

    gate.set()
    gevent.sleep(0.05)
    assert len(calls) == 1
    assert "m6-room" not in app_module.streaming_replies
    assert ("m6-room", "qwen") not in app_module._inflight_replies


# ── M7: Auto-title deduplication & failure cooldown ──────────────────────────


def test_m7_titling_dedup_and_failure_cooldown(test_app, monkeypatch):
    _make_room("m7-room")
    monkeypatch.setattr(app_module, "_titling_rooms", set())
    monkeypatch.setattr(app_module, "_titling_failed_at", app_module.Recent(100))

    attempts = []

    def fail_title(msgs):
        attempts.append(1)
        return None

    monkeypatch.setattr(app_module, "gpt_generate_room_title", fail_title)
    app_module.title_untitled_room("m7-room")
    app_module.title_untitled_room("m7-room")  # within cooldown -> skipped
    assert len(attempts) == 1
    assert not app_module._should_auto_title("m7-room")


# ── M8 & M9: newest_image_id excludes assistant; next_reply_size no probe ────


def test_m8_m9_newest_image_excludes_assistant_and_stats_no_probe(
    test_app, monkeypatch
):
    room = _make_room("m8-room")
    monkeypatch.setattr(app_module, "SYSTEM_USERS", ["qwen", "dall-e-3", "system"])
    monkeypatch.setattr(app_module, "CONTEXT_WINDOWS", {"qwen": (4096, 3.0)})

    u_msg = Message(
        username="ada",
        content='look <img src="https://example.test/user.png">',
        room_id=room.id,
    )
    a_msg = Message(
        username="dall-e-3",
        content='made <img src="data:image/png;base64,AAAA">',
        room_id=room.id,
    )
    db.session.add_all([u_msg, a_msg])
    db.session.commit()

    msgs = Message.visible(room.id).order_by(Message.id.desc()).all()
    assert app_module.newest_image_id(msgs, room.id) == u_msg.id

    # M9: next_reply_size never calls sees_images or fetch_external_image_as_base64
    monkeypatch.setattr(
        app_module,
        "sees_images",
        lambda m: pytest.fail("next_reply_size must not probe vision"),
    )
    monkeypatch.setattr(
        app_module,
        "fetch_external_image_as_base64",
        lambda url: pytest.fail("next_reply_size must not fetch external images"),
    )
    db.session.add(Message(username="qwen", content="nice", room_id=room.id))
    db.session.commit()
    stats = app_module.next_reply_size(room)
    assert stats["window"] == 4096 and stats["next"] > 0


# ── M10: sees_images concurrency dedup & never clobber definitive entry ──────


def test_m10_sees_images_dedup_and_preserves_definitive(monkeypatch):
    monkeypatch.setenv("OPENCOMPLETION_VISION_PROBE", "on")
    monkeypatch.setattr(app_module, "SEES_IMAGES", {})
    monkeypatch.setattr(app_module, "_sees_images_inflight", {})
    monkeypatch.setattr(
        app_module, "get_openai_client_and_model", lambda name=None: (object(), name)
    )

    gate = gevent.event.Event()
    calls = []

    def slow_probe(client, **kw):
        calls.append(kw["model"])
        gate.wait(timeout=2)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="red"))]
        )

    monkeypatch.setattr(app_module, "create_completion_skip_thinking", slow_probe)
    g1 = gevent.spawn(app_module.sees_images, "concurrent-vision")
    gevent.sleep(0.01)
    g2 = gevent.spawn(app_module.sees_images, "concurrent-vision")
    gevent.sleep(0.01)
    gate.set()
    assert g1.get(timeout=2) is True
    assert g2.get(timeout=2) is True
    assert len(calls) == 1
    assert app_module.SEES_IMAGES["concurrent-vision"] == (True, 0)


# ── M11: _resolve_model_num without API key & uses _endpoint_models ──────────


def test_m11_resolve_model_num_default_api_key_and_endpoint_models(monkeypatch):
    url = "http://local-vllm.test/v1"
    monkeypatch.setenv("MODEL_ENDPOINT_77", url)
    monkeypatch.delenv("MODEL_API_KEY_77", raising=False)
    monkeypatch.delenv("MODEL_NAME_77", raising=False)
    monkeypatch.setattr(app_module, "_endpoint_models", {url: ["cached-model"]})
    monkeypatch.setattr(app_module, "MODEL_CLIENT_MAP", {})

    seen_keys = []

    def make_client(endpoint, api_key):
        seen_keys.append(api_key)
        return SimpleNamespace(
            models=SimpleNamespace(
                list=lambda: pytest.fail("should use _endpoint_models first")
            )
        )

    monkeypatch.setattr(app_module, "get_client_for_endpoint", make_client)
    monkeypatch.setattr(app_module, "endpoint_is_healthy", lambda c, u: True)

    client, model = app_module._resolve_model_num("77")
    assert client is not None and model == "cached-model"
    assert seen_keys == ["not-needed"]


# ── M12: open_stream records sent & add_closing_notices handles popped cap ───


def test_m12_open_stream_populates_sent_and_popped_max_tokens_notice(monkeypatch):
    calls = []

    def create(**kw):
        calls.append(kw)
        if "max_tokens" in kw:
            raise _bad_request("This model's maximum context length is 32768 tokens")
        return iter([_chunk(content="cut", finish="length")])

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    reply = app_module.ReplyStream(
        "ada", "lobby", "qwen", 1, (70, "", []), None, False, client, []
    )
    reply.prepare(None, None)
    reply.cap = 24576
    reply.open_stream(client)
    assert "max_tokens" in reply.sent and reply.sent["max_tokens"] is None

    reply.cut_at_limit = True
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    reply.add_closing_notices()
    assert "context limit" in reply.notice
    assert "OPENCOMPLETION_MAX_TOKENS" not in reply.notice


# ── M24: oversee_delegate guards malformed digest/vitals/plan/files ──────────


def test_m24_oversee_delegate_handles_malformed_types(monkeypatch):
    monkeypatch.setattr(
        app_module,
        "create_completion_skip_thinking",
        lambda *a, **k: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="CONTINUE"))]
        ),
    )
    assert app_module.oversee_delegate(object(), "m", "not-a-dict") == "CONTINUE"
    assert (
        app_module.oversee_delegate(
            object(), "m", {"vitals": ["bad"], "task": 123, "log_tail": None}
        )
        == "CONTINUE"
    )
    assert (
        app_module.oversee_delegate(
            object(), "m", {"vitals": {"plan": "bad", "files": 99}}
        )
        == "CONTINUE"
    )


# ── M27: backfill_blobs chains edit event so chain.verify stays ok ───────────


def test_m27_backfill_blobs_chains_edit_event(test_app):
    room = _make_room("backfill-room")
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
    assert chain.verify(chain.chain_of(room))["ok"]

    moved, changed = app_module.backfill_blobs()
    assert (moved, changed) == (1, 1)
    db.session.expire_all()
    assert chain.verify(chain.chain_of(room))["ok"]
    assert [e.type for e in chain.events(chain.chain_of(room))] == [
        "user",
        "attachment",
        "edit",
    ]


# ── L1: cancel_generation uses stop_requests & bounds cancellation_requests ──


def test_l1_cancel_generation_routes_through_stop_requests(test_app, monkeypatch):
    _make_room("cancel-room")
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setitem(app_module.streaming_replies, "cancel-room", 1)
    reply = app_module.ReplyStream(
        "ada", "cancel-room", "qwen", 1, (88, "", []), None, False, None, []
    )
    monkeypatch.setitem(app_module.live_replies, 88, reply)
    try:
        app_module.cancel_generation("cancel-room")
        assert "cancel-room" in app_module.stop_requests
        assert app_module.cancellation_requests.get(88) is True
    finally:
        app_module.stop_requests.discard("cancel-room")
        app_module.cancellation_requests.pop(88, None)


# ── L2: Cold-start /models dedup & open_completion learns context w/o cap ───


def test_l2_cold_start_models_dedup_and_learn_context_without_max_tokens(monkeypatch):
    monkeypatch.setattr(app_module, "_model_map_refreshed_at", 0.0)
    monkeypatch.setattr(app_module, "_model_map_refresh", None)
    monkeypatch.setattr(app_module, "_model_map_building", None)

    gate = gevent.event.Event()
    builds = []

    def slow_refresh():
        builds.append(1)
        gate.wait(timeout=2)
        app_module.MODEL_CLIENT_MAP["dedup-model"] = (object(), "http://x")
        app_module._model_map_refreshed_at = app_module.time.time()

    monkeypatch.setattr(app_module, "refresh_model_map", slow_refresh)

    def fetch():
        return app_module.app.test_client().get("/models").get_json()["models"]

    g1 = gevent.spawn(fetch)
    gevent.sleep(0.01)
    g2 = gevent.spawn(fetch)
    gevent.sleep(0.01)
    gate.set()
    assert "dedup-model" in g1.get(timeout=2)
    assert "dedup-model" in g2.get(timeout=2)
    assert len(builds) == 1

    # open_completion learns CONTEXT_WINDOWS on CONTEXT_LENGTH refusal even without max_tokens
    monkeypatch.setattr(app_module, "CONTEXT_WINDOWS", {})
    asks = []

    def create(**kw):
        asks.append(kw)
        if len(asks) == 1:
            raise _bad_request(
                "This model's maximum context length is 16384 tokens. "
                "However, your request has 20000 input tokens."
            )
        return "ok"

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    long_history = [
        {"role": "user", "content": "first"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "t1",
                    "type": "function",
                    "function": {"name": "web_fetch", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "t1", "content": "page " * 12000},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "next"},
    ]
    assert (
        app_module.open_completion(
            client, {"model": "nocap-model", "messages": long_history}
        )
        == "ok"
    )
    assert "nocap-model" in app_module.CONTEXT_WINDOWS
    assert app_module.CONTEXT_WINDOWS["nocap-model"][0] == 16384
    # Faded rather than crude drop: tool result stubbed
    assert any(
        m.get("role") == "tool" and str(m.get("content", "")).startswith("[faded:")
        for m in asks[1]["messages"]
    )


# ── L6: CSRF before_request & security headers after_request ─────────────────


def test_l6_csrf_rejection_sandbox_exemption_and_security_headers(test_app):
    client = test_app.test_client()

    # GET sets security headers
    res = client.get("/health")
    assert res.headers.get("X-Content-Type-Options") == "nosniff"
    assert res.headers.get("X-Frame-Options") == "DENY"

    # Cross-site POST rejected
    r_fetch = client.post(
        "/api/rooms/create",
        json={"name": "csrf-room"},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r_fetch.status_code == 403

    r_origin = client.post(
        "/api/rooms/create",
        json={"name": "csrf-room"},
        headers={"Origin": "https://evil.example"},
    )
    assert r_origin.status_code == 403

    r_null = client.post(
        "/api/rooms/create",
        json={"name": "csrf-room"},
        headers={"Origin": "null"},
    )
    assert r_null.status_code == 403

    # Same-origin POST allowed
    r_same = client.post(
        "/api/rooms/create",
        json={"name": "same-origin-room"},
        headers={"Sec-Fetch-Site": "same-origin", "Origin": "http://localhost"},
    )
    assert r_same.status_code == 200

    # /api/sandbox/v1/ is exempted from CSRF check (reaches bearer-auth 401 instead of 403)
    r_sandbox = client.post(
        "/api/sandbox/v1/chat/completions",
        json={},
        headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"},
    )
    assert r_sandbox.status_code == 401
