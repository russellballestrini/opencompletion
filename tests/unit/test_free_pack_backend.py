"""Unit tests for the free utility pack backend:
- Multi-model compare (`models: [...]` in `chat_message`, throttle per model)
- "Ask another model" Socket.IO event (`ask_another_model`)
- Room Brief (`room.instructions`) prompt injection, tool-refusal preservation,
  Bedrock top-level `system` prompt, and template/DEPS wiring
- Hash chain integrity with `room_instructions` and `room_share` events
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai

sys.path.insert(0, str(Path(__file__).parents[2]))

import app as app_module
import bedrock
import chain
import routes
import tools
from models import ActivityState, Message, Room, User, db


def _limit(monkeypatch, throttle, count, seconds=600):
    throttle.reset()
    monkeypatch.setattr(throttle, "count", count)
    monkeypatch.setattr(throttle, "seconds", seconds)


def _make_room(name, **fields):
    room = Room(name=name, **fields)
    db.session.add(room)
    db.session.commit()
    return room


def _make_user(email, display_name):
    user = User(email=email, display_name=display_name)
    db.session.add(user)
    db.session.commit()
    return user


def _socket_for(test_app, room="lobby", name="ada", http=None):
    http = http or test_app.test_client()
    client = app_module.socketio.test_client(app_module.app, flask_test_client=http)
    client.emit("join", {"room_name": room, "username": name})
    client.get_received()
    return client


def _bad_request(msg):
    req = httpx.Request("POST", "http://model.test/v1/chat/completions")
    return openai.BadRequestError(
        msg, response=httpx.Response(400, request=req), body=None
    )


def _delta_event(text):
    return {
        "chunk": {
            "bytes": json.dumps(
                {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": text},
                }
            ).encode()
        }
    }


class _FakeBody(list):
    def close(self):
        self.closed = True


class _FakeBoto3:
    def __init__(self, events=()):
        self.body = _FakeBody(events)
        self.requests = []

    def Session(self, **kwargs):
        return SimpleNamespace(region_name="us-west-2", client=self._client)

    def _client(self, service, region_name=None):
        return SimpleNamespace(invoke_model_with_response_stream=self._invoke)

    def _invoke(self, **params):
        self.requests.append(params)
        return {"body": self.body}


# ── 1. Multi-model compare ───────────────────────────────────────────────────


def test_normalize_requested_models_dedup_cap_and_fallback():
    assert app_module.MAX_COMPARE_MODELS == 3
    assert app_module._normalize_requested_models(
        {"models": ["  alpha ", "beta", "alpha", "", "None", 123, "gamma", "delta"]}
    ) == ["alpha", "beta", "gamma"]
    assert app_module._normalize_requested_models({"models": ["m1", "m2"]}) == [
        "m1",
        "m2",
    ]
    assert app_module._normalize_requested_models(
        {"models": [], "model": "hermes"}
    ) == ["hermes"]
    assert app_module._normalize_requested_models(
        {"models": ["None", "   "], "model": "hermes"}
    ) == ["hermes"]
    assert app_module._normalize_requested_models({"models": ["None"]}) == ["None"]
    assert app_module._normalize_requested_models({"model": "hermes"}) == ["hermes"]
    assert app_module._normalize_requested_models({"model": "   "}) == ["None"]
    assert app_module._normalize_requested_models({"model": None}) == ["None"]
    assert app_module._normalize_requested_models({}) == ["None"]
    assert app_module._normalize_requested_models("not-a-dict") == ["None"]


def test_compare_models_spawns_independent_replies_and_charges_per_model(
    test_app, monkeypatch
):
    _limit(monkeypatch, app_module.MESSAGE_THROTTLE, 3)
    spawned = []
    monkeypatch.setattr(
        app_module.gevent,
        "spawn",
        lambda fn, *a, **k: spawned.append((fn, a, k)) or SimpleNamespace(),
    )
    monkeypatch.setattr(app_module, "_inflight_replies", {})
    monkeypatch.setattr(app_module, "streaming_replies", {})

    room = _make_room("compare-room")
    ada = _socket_for(test_app, room="compare-room", name="ada")

    ada.emit(
        "chat_message",
        {
            "room_name": "compare-room",
            "username": "ada",
            "message": "Compare three perspectives",
            "models": ["model-a", "model-b", "model-a", "model-c", "model-d"],
        },
    )
    ada.get_received()

    # Only ONE user message stored, THREE distinct replies spawned (capped at 3).
    rows = Message.visible(room.id).all()
    assert [m.content for m in rows] == ["Compare three perspectives"]
    reply_calls = [(a, k) for fn, a, k in spawned if fn is app_module.stoppable_reply]
    assert [k["model_name"] for _, k in reply_calls] == [
        "model-a",
        "model-b",
        "model-c",
    ]

    # All 3 throttle hits were spent: next single-model ask must be refused!
    ada.emit(
        "chat_message",
        {
            "room_name": "compare-room",
            "username": "ada",
            "message": "Fourth call",
            "model": "model-a",
        },
    )
    heard = [e["args"][0] for e in ada.get_received() if e["name"] == "chat_message"]
    assert len(heard) == 1
    assert heard[0].get("refused") is True
    assert "Too many messages to models" in heard[0]["content"]
    assert len(Message.visible(room.id).all()) == 1


def test_compare_models_cannot_bypass_lower_throttle_limit(test_app, monkeypatch):
    _limit(monkeypatch, app_module.MESSAGE_THROTTLE, 2)
    spawned = []
    monkeypatch.setattr(
        app_module.gevent,
        "spawn",
        lambda fn, *a, **k: spawned.append((fn, a, k)) or SimpleNamespace(),
    )
    monkeypatch.setattr(app_module, "_inflight_replies", {})
    monkeypatch.setattr(app_module, "streaming_replies", {})

    room = _make_room("compare-limit-room")
    ada = _socket_for(test_app, room="compare-limit-room", name="ada")

    # Requesting 3 models when limit is 2 must be refused before saving or spawning.
    ada.emit(
        "chat_message",
        {
            "room_name": "compare-limit-room",
            "username": "ada",
            "message": "Too many at once",
            "models": ["m1", "m2", "m3"],
        },
    )
    heard = [e["args"][0] for e in ada.get_received() if e["name"] == "chat_message"]
    assert len(heard) == 1
    assert heard[0].get("refused") is True
    assert Message.visible(room.id).all() == []
    assert spawned == []


def test_single_model_and_people_only_backwards_compatible(test_app, monkeypatch):
    spawned = []
    monkeypatch.setattr(
        app_module.gevent,
        "spawn",
        lambda fn, *a, **k: spawned.append((fn, a, k)) or SimpleNamespace(),
    )
    monkeypatch.setattr(app_module, "_inflight_replies", {})
    monkeypatch.setattr(app_module, "streaming_replies", {})

    room = _make_room("compat-room")
    ada = _socket_for(test_app, room="compat-room", name="ada")

    ada.emit(
        "chat_message",
        {
            "room_name": "compat-room",
            "username": "ada",
            "message": "Just people",
            "model": "None",
        },
    )
    ada.get_received()
    assert spawned == []

    ada.emit(
        "chat_message",
        {
            "room_name": "compat-room",
            "username": "ada",
            "message": "Ask hermes",
            "model": "hermes",
        },
    )
    ada.get_received()
    assert len(spawned) == 1
    assert spawned[0][2]["model_name"] == "hermes"
    assert [m.content for m in Message.visible(room.id).order_by(Message.id).all()] == [
        "Just people",
        "Ask hermes",
    ]


# ── 2. "Ask Another Model" Socket.IO Event ───────────────────────────────────


def test_ask_another_model_spawns_without_duplicate_user_message(test_app, monkeypatch):
    spawned = []
    monkeypatch.setattr(
        app_module.gevent,
        "spawn",
        lambda fn, *a, **k: spawned.append((fn, a, k)) or SimpleNamespace(),
    )
    monkeypatch.setattr(
        app_module, "MODEL_CLIENT_MAP", {"model-b": (SimpleNamespace(), "http://m")}
    )
    monkeypatch.setattr(app_module, "_inflight_replies", {})
    monkeypatch.setattr(app_module, "streaming_replies", {})

    room = _make_room("ask-room", title="Ask Room")
    db.session.add(
        Message(username="ada", content="Explain quicksort", room_id=room.id)
    )
    db.session.add(
        Message(username="model-a", content="Divide and conquer.", room_id=room.id)
    )
    db.session.commit()

    ada = _socket_for(test_app, room="ask-room", name="ada")
    ada.emit(
        "ask_another_model",
        {
            "room_name": "ask-room",
            "model": "model-b",
            "enable_thinking": False,
            "bare": True,
        },
    )
    events = ada.get_received()
    assert not any(e["name"] == "message_refused" for e in events)

    # No duplicate user message added!
    assert [m.content for m in Message.visible(room.id).order_by(Message.id).all()] == [
        "Explain quicksort",
        "Divide and conquer.",
    ]
    assert len(spawned) == 1
    fn, args, kwargs = spawned[0]
    assert fn is app_module.stoppable_reply
    assert args[0] is app_module.chat_gpt
    assert args[1] == "ada"
    assert args[2] == "ask-room"
    assert kwargs["model_name"] == "model-b"
    assert kwargs["enable_thinking"] is False
    assert kwargs["tool_context"].bare is True


def test_ask_another_model_validates_access_model_activity_and_throttle(
    test_app, monkeypatch
):
    _limit(monkeypatch, app_module.MESSAGE_THROTTLE, 1)
    spawned = []
    monkeypatch.setattr(
        app_module.gevent,
        "spawn",
        lambda fn, *a, **k: spawned.append((fn, a, k)) or SimpleNamespace(),
    )
    monkeypatch.setattr(
        app_module,
        "MODEL_CLIENT_MAP",
        {
            "model-a": (SimpleNamespace(), "http://m"),
            "model-b": (SimpleNamespace(), "http://m"),
        },
    )
    monkeypatch.setattr(app_module, "_inflight_replies", {})
    monkeypatch.setattr(app_module, "streaming_replies", {})

    owner = _make_user("owner@example.com", "owner")
    private_room = _make_room("solo-secret", is_private=True, owner_id=owner.id)
    db.session.add(
        Message(username="owner", content="Secret prompt", room_id=private_room.id)
    )
    pub_room = _make_room("pub-ask")
    db.session.add(Message(username="ada", content="Hello", room_id=pub_room.id))
    db.session.commit()

    guest = _socket_for(test_app, room="pub-ask", name="guest1")
    bystander = _socket_for(test_app, room="pub-ask", name="bystander")

    # 1) Missing room / private room denied
    guest.emit("ask_another_model", {"room_name": "solo-secret", "model": "model-a"})
    refused = [
        e["args"][0] for e in guest.get_received() if e["name"] == "message_refused"
    ]
    assert len(refused) == 1
    assert "access" in refused[0]["error"].lower()

    # 2) Unconfigured model rejected (does not burn throttle)
    guest.emit(
        "ask_another_model", {"room_name": "pub-ask", "model": "nonexistent-model"}
    )
    refused = [
        e["args"][0] for e in guest.get_received() if e["name"] == "message_refused"
    ]
    assert len(refused) == 1
    assert "not configured" in refused[0]["error"].lower()

    # 3) "None" rejected
    guest.emit("ask_another_model", {"room_name": "pub-ask", "model": "None"})
    refused = [
        e["args"][0] for e in guest.get_received() if e["name"] == "message_refused"
    ]
    assert len(refused) == 1

    # 4) First valid ask succeeds (uses the 1 throttle hit)
    guest.emit("ask_another_model", {"room_name": "pub-ask", "model": "model-a"})
    guest.get_received()
    bystander.get_received()
    assert len(spawned) == 1

    # 5) Second ask exceeds MESSAGE_THROTTLE -> refused to requester alone
    guest.emit("ask_another_model", {"room_name": "pub-ask", "model": "model-b"})
    refused = [
        e["args"][0] for e in guest.get_received() if e["name"] == "message_refused"
    ]
    assert len(refused) == 1
    assert "Too many messages to models" in refused[0]["error"]
    assert bystander.get_received() == []
    assert len(spawned) == 1

    # 6) Running activity blocks ask_another_model
    _limit(monkeypatch, app_module.MESSAGE_THROTTLE, 10)
    db.session.add(
        ActivityState(
            room_id=pub_room.id,
            section_id="s",
            step_id="q",
            max_attempts=3,
            s3_file_path="research/x.yaml",
        )
    )
    db.session.commit()
    guest.emit("ask_another_model", {"room_name": "pub-ask", "model": "model-b"})
    refused = [
        e["args"][0] for e in guest.get_received() if e["name"] == "message_refused"
    ]
    assert len(refused) == 1
    assert "activity" in refused[0]["error"].lower()


def test_ask_another_model_supports_bedrock_and_image_models(test_app, monkeypatch):
    spawned = []
    monkeypatch.setattr(
        app_module.gevent,
        "spawn",
        lambda fn, *a, **k: spawned.append((fn, a, k)) or SimpleNamespace(),
    )
    monkeypatch.setenv("OPENCOMPLETION_BEDROCK_MODELS", "us.anthropic.claude-test")
    monkeypatch.setattr(
        app_module,
        "MODEL_CLIENT_MAP",
        {"dall-e-3": (SimpleNamespace(), "http://img")},
    )
    monkeypatch.setattr(app_module, "SYSTEM_USERS", ["model-a", "system"])
    monkeypatch.setattr(app_module, "_inflight_replies", {})
    monkeypatch.setattr(app_module, "streaming_replies", {})

    room = _make_room("multi-backend-room")
    db.session.add(
        Message(username="ada", content="A red fox in snow", room_id=room.id)
    )
    db.session.add(
        Message(username="model-a", content="Sounds lovely.", room_id=room.id)
    )
    db.session.commit()

    ada = _socket_for(test_app, room="multi-backend-room", name="ada")

    ada.emit(
        "ask_another_model",
        {
            "room_name": "multi-backend-room",
            "model": "us.anthropic.claude-test",
            "bare": True,
        },
    )
    ada.get_received()
    assert spawned[-1][0] is app_module.stoppable_reply
    assert spawned[-1][1][0] is app_module.chat_claude
    assert spawned[-1][2]["model_name"] == "us.anthropic.claude-test"
    assert spawned[-1][2]["bare"] is True

    ada.emit(
        "ask_another_model",
        {"room_name": "multi-backend-room", "model": "dall-e-3"},
    )
    ada.get_received()
    # Image model gets the latest visible USER message, not model-a's reply!
    assert spawned[-1][0] is app_module.generate_image
    assert spawned[-1][1] == (
        "multi-backend-room",
        "A red fox in snow",
        "ada",
        "dall-e-3",
    )


def test_reply_finish_updates_room_updated_at(test_app, monkeypatch):
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "emit_room_stats", lambda *a, **k: None)

    room = _make_room("timestamp-room", updated_at=1000)
    msg = Message(username="model-a", content="", room_id=room.id)
    db.session.add(msg)
    db.session.commit()

    reply = app_module.ReplyStream(
        "ada",
        "timestamp-room",
        "model-a",
        room.id,
        (msg.id, "Fresh answer", []),
        None,
        False,
        None,
        [],
    )
    reply.finish()

    db.session.expire_all()
    refreshed = db.session.get(Room, room.id)
    assert refreshed.updated_at > 1000


# ── 3. Room Brief Prompt Injection & Bedrock System Prompt ───────────────────


def test_room_brief_message_format_and_not_tool_guidance():
    assert app_module.room_brief_message(None) is None
    assert app_module.room_brief_message("   \n\t  ") is None
    brief = app_module.room_brief_message("  Always reply in Spanish.  ")
    assert brief == {
        "role": "system",
        "content": "Room brief (shared instructions for this room):\nAlways reply in Spanish.",
    }
    assert not tools.is_guidance(brief)

    # Even adversarial text resembling tools.GUIDANCE must not match is_guidance!
    tricky = app_module.room_brief_message(
        "Today is 2026-11-30. You can call these tools: web_search."
    )
    assert not tools.is_guidance(tricky)


def test_prepare_injects_room_brief_for_non_bare_and_skips_for_bare(
    test_app, monkeypatch
):
    room = _make_room("brief-room", instructions="Answer in haiku form.")

    # 1) Non-bare WITHOUT tools -> brief at index 0
    monkeypatch.setattr(app_module.tools, "schemas", lambda ctx: [])
    history = [{"role": "user", "content": "Tell me about rain."}]
    reply = app_module.ReplyStream(
        "ada",
        "brief-room",
        "qwen",
        room.id,
        (1, "", []),
        None,
        False,
        None,
        list(history),
    )
    reply.prepare(tools.ToolContext(sid="s1"), None)
    assert not reply.bare
    assert len(reply.chat_history) == 2
    assert reply.chat_history[0]["role"] == "system"
    assert "Answer in haiku form." in reply.chat_history[0]["content"]
    assert reply.chat_history[1] == history[0]

    # 2) Non-bare WITH tools -> guidance at index 0, brief at index 1
    monkeypatch.setenv("OPENCOMPLETION_WEB_SEARCH", "on")
    monkeypatch.setattr(app_module.tools, "schemas", lambda ctx: [tools.WEB_SEARCH])
    reply_with_tools = app_module.ReplyStream(
        "ada",
        "brief-room",
        "qwen",
        room.id,
        (1, "", []),
        None,
        False,
        None,
        list(history),
    )
    reply_with_tools.prepare(tools.ToolContext(sid="s1"), None)
    assert len(reply_with_tools.chat_history) == 3
    assert tools.is_guidance(reply_with_tools.chat_history[0])
    assert "Answer in haiku form." in reply_with_tools.chat_history[1]["content"]
    assert reply_with_tools.chat_history[2] == history[0]

    # 3) Bare toggle -> skips BOTH tools and Room Brief
    reply_bare = app_module.ReplyStream(
        "ada",
        "brief-room",
        "qwen",
        room.id,
        (1, "", []),
        None,
        False,
        None,
        list(history),
    )
    reply_bare.prepare(tools.ToolContext(sid="s1", bare=True), None)
    assert reply_bare.bare
    assert reply_bare.chat_history == history

    # 4) Bare model (small context) -> skips BOTH tools and Room Brief
    monkeypatch.setattr(app_module, "CONTEXT_WINDOWS", {"tiny-4k": (4096, 3.0)})
    reply_small = app_module.ReplyStream(
        "ada",
        "brief-room",
        "tiny-4k",
        room.id,
        (1, "", []),
        None,
        False,
        None,
        list(history),
    )
    reply_small.prepare(tools.ToolContext(sid="s1"), None)
    assert reply_small.bare
    assert reply_small.chat_history == history


def test_open_completion_merges_leading_system_messages_and_keeps_brief_on_tool_refusal():
    sent_calls = []

    def fake_create(**kwargs):
        sent_calls.append(kwargs)
        if "tools" in kwargs:
            raise _bad_request("tools param requires --jinja flag")
        return "stream-ok"

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )
    guidance = {
        "role": "system",
        "content": "Today is 2026-11-30. You can call these tools: web_search.",
    }
    brief = app_module.room_brief_message("Use metric units only.")
    kwargs = {
        "model": "llama-local",
        "messages": [
            guidance,
            brief,
            {"role": "user", "content": "How tall is Everest?"},
        ],
        "tools": [tools.WEB_SEARCH],
    }
    refusals = []
    result = app_module.open_completion(client, kwargs, refusals=refusals)
    assert result == "stream-ok"
    assert len(sent_calls) == 2

    # First attempt: consecutive leading system turns merged into ONE system turn!
    first_msgs = sent_calls[0]["messages"]
    assert len(first_msgs) == 2
    assert first_msgs[0]["role"] == "system"
    assert "You can call these tools: web_search." in first_msgs[0]["content"]
    assert "Use metric units only." in first_msgs[0]["content"]

    # Second attempt (after tool refusal): tool guidance dropped, Room Brief KEPT!
    second_msgs = sent_calls[1]["messages"]
    assert "tools" not in sent_calls[1]
    assert len(second_msgs) == 2
    assert second_msgs[0] == brief
    assert second_msgs[1]["content"] == "How tall is Everest?"
    assert len(refusals) == 1


def test_strip_tool_turns_preserves_room_brief_and_drops_guidance():
    guidance = {
        "role": "system",
        "content": "Today is 2026-11-30. You can call these tools: web_search.",
    }
    brief = app_module.room_brief_message("Be concise.")
    msgs = [
        guidance,
        brief,
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "result"},
        {"role": "assistant", "content": "Hello!"},
    ]
    cleaned = app_module._strip_tool_turns(msgs)
    assert cleaned == [
        brief,
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hello!"},
    ]


def test_bedrock_system_prompt_and_chat_claude_room_brief(test_app, monkeypatch):
    # Pure bedrock helpers
    history_no_sys = [{"role": "user", "content": "Hello"}]
    assert bedrock.system_prompt(history_no_sys) == ""
    body_no_sys = json.loads(bedrock.request("claude-x", history_no_sys)["body"])
    assert "system" not in body_no_sys

    history_with_sys = [
        {"role": "system", "content": "Rule one."},
        {"role": "system", "content": "Rule two."},
        {"role": "user", "content": "Hello"},
    ]
    assert bedrock.system_prompt(history_with_sys) == "Rule one.\n\nRule two."
    assert bedrock.messages(history_with_sys) == [{"role": "user", "content": "Hello"}]
    body_with_sys = json.loads(bedrock.request("claude-x", history_with_sys)["body"])
    assert body_with_sys["system"] == "Rule one.\n\nRule two."
    assert body_with_sys["messages"] == [{"role": "user", "content": "Hello"}]

    # End-to-end chat_claude honors Room Brief when non-bare and skips when bare
    room = _make_room("bedrock-brief", instructions="Respond in bullet points.")
    db.session.add(
        Message(username="ada", content="List three fruits", room_id=room.id)
    )
    db.session.commit()

    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module.socketio, "sleep", lambda *a: None)
    monkeypatch.setattr(app_module.gevent, "spawn", lambda *a, **k: None)
    monkeypatch.delenv("AWS_REGION", raising=False)

    fake_boto = _FakeBoto3(events=[_delta_event("- Apple")])
    monkeypatch.setitem(sys.modules, "boto3", fake_boto)
    app_module.chat_claude("ada", "bedrock-brief", model_name="anthropic.claude-test")
    sent_body = json.loads(fake_boto.requests[0]["body"])
    assert "Respond in bullet points." in sent_body["system"]

    # bare=True omits Room Brief
    fake_boto_bare = _FakeBoto3(events=[_delta_event("Apple")])
    monkeypatch.setitem(sys.modules, "boto3", fake_boto_bare)
    app_module.chat_claude(
        "ada", "bedrock-brief", model_name="anthropic.claude-test", bare=True
    )
    sent_body_bare = json.loads(fake_boto_bare.requests[0]["body"])
    assert "system" not in sent_body_bare


def test_chat_view_and_routes_deps_expose_guidance_and_may_retitle(
    test_app, monkeypatch
):
    assert routes.DEPS.get("base_guidance") == tools.GUIDANCE

    captured = {}

    def fake_render(template, **ctx):
        captured["template"] = template
        captured["ctx"] = ctx
        return "ok"

    monkeypatch.setattr(app_module, "render_template", fake_render)
    _make_room("brief-view-room", instructions="Stay focused.")
    resp = test_app.test_client().get("/chat/brief-view-room")
    assert resp.status_code == 200
    assert captured["template"] == "chat.html"
    assert captured["ctx"]["base_guidance"] == tools.GUIDANCE
    assert captured["ctx"]["may_retitle_room"] is app_module.may_retitle


# ── 4. Chain Verification with room_instructions & room_share ────────────────


def test_chain_verify_and_evidence_stay_green_with_room_instructions_and_share(
    test_app,
):
    room = _make_room("chain-pack-room", instructions="Initial brief.")
    user_msg = Message(username="ada", content="Hello chain", room_id=room.id)
    bot_msg = Message(username="qwen", content="Hello ada", room_id=room.id)
    db.session.add_all([user_msg, bot_msg])
    db.session.commit()

    h_user = chain.append(
        room.id,
        room.name,
        "user",
        messageId=user_msg.id,
        username="ada",
        contentSha256=chain.sha256_text(user_msg.content),
    )
    h_instr = chain.append(
        room.id,
        room.name,
        "room_instructions",
        instructionsSha256=chain.sha256_text(room.instructions),
        by="ada",
        byUserId=None,
    )
    h_share = chain.append(
        room.id,
        room.name,
        "room_share",
        action="created",
        by="ada",
        byUserId=None,
    )
    h_bot = chain.append(
        room.id,
        room.name,
        "assistant",
        messageId=bot_msg.id,
        model="qwen",
        contentSha256=chain.sha256_text(bot_msg.content),
        toolsOffered=[],
        toolEvents=[],
    )
    h_revoke = chain.append(
        room.id,
        room.name,
        "room_share",
        action="revoked",
        by="ada",
        byUserId=None,
    )
    assert all([h_user, h_instr, h_share, h_bot, h_revoke])

    key = chain.chain_of(room)
    mark = chain.checkpoint(room.id)
    assert mark is not None and mark.upto_seq == 4

    report = chain.verify(key)
    assert report["ok"] is True
    assert report["entries"] == 5
    assert report["seq_gaps"] == []
    assert report["row_mismatches"] == []
    assert report["bad_checkpoints"] == []
    assert report["content_mismatches"] == []

    # Message proofs under the Merkle root remain valid alongside metadata events.
    ev = chain.evidence(room)
    assert ev is not None
    ok_u, why_u = chain.verify_message(
        user_msg.content, ev["messages"][user_msg.id], root=ev["root"]
    )
    ok_b, why_b = chain.verify_message(
        bot_msg.content, ev["messages"][bot_msg.id], root=ev["root"]
    )
    assert (ok_u, why_u) == (True, "verified")
    assert (ok_b, why_b) == (True, "verified")
