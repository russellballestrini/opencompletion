"""Regression tests for Worker 2 (routes, auth, throttle) audit fixes:
H1, H5, H7+H20, M13, M14, M15, M16, M17, M28, L3, L4, L5, L9.
"""

import io
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.integration

KEYS = {"UNSANDBOX_PUBLIC_KEY": "unsb-pk-test", "UNSANDBOX_SECRET_KEY": "unsb-sk-test"}


def make_user(email, display_name):
    from models import User, db

    user = User(email=email, display_name=display_name)
    db.session.add(user)
    db.session.commit()
    return user


def make_room(name, owner=None, private=False, forked_from_id=None):
    from models import Room, db

    room = Room(
        name=name,
        is_private=private,
        owner_id=owner.id if owner else None,
        forked_from_id=forked_from_id,
    )
    db.session.add(room)
    db.session.commit()
    return room


def signed_in_client(test_app, user):
    client = test_app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = user.id
    return client


def set_throttle(monkeypatch, throttle_obj, count, seconds=600):
    throttle_obj.reset()
    monkeypatch.setattr(throttle_obj, "count", count)
    monkeypatch.setattr(throttle_obj, "seconds", seconds)


# ── H1: Reserved display names, case-insensitive uniqueness, IntegrityError ──


def test_h1_reserved_display_names_rejected_everywhere(test_app, monkeypatch):
    import auth
    import routes

    monkeypatch.setitem(routes.DEPS, "system_users", ["hermes-3", "qwen_coder"])
    monkeypatch.setenv("OPENCOMPLETION_BEDROCK_MODELS", "claude_bedrock_v1")

    client = test_app.test_client()
    with client.session_transaction() as sess:
        sess["pending_email"] = "new@example.test"
        sess["pending_email_at"] = time.time()

    existing = make_user("user@example.test", "regular_user")
    authed = signed_in_client(test_app, existing)

    for reserved in (
        "system",
        "SYSTEM",
        "System",
        "Hermes-3",
        "qwen_coder",
        "claude_bedrock_v1",
    ):
        # check-username reports unavailable
        resp = client.get(f"/api/check-username?username={reserved}")
        assert resp.status_code == 200
        assert resp.json["available"] is False

        # claim-name rejects with 400
        resp = client.post("/auth/claim-name", json={"display_name": reserved})
        assert resp.status_code == 400
        assert "reserved" in resp.json["error"].lower()

        # update-username rejects with 400
        resp = authed.post("/api/update-username", json={"new_username": reserved})
        assert resp.status_code == 400
        assert "reserved" in resp.json["error"].lower()

        # auth.create_user rejects directly
        user, err = auth.create_user("direct@example.test", reserved)
        assert user is None and err is not None


def test_h1_case_insensitive_uniqueness_and_integrity_error(test_app, monkeypatch):
    import auth
    from models import db

    alice = make_user("alice@example.test", "Alice")
    bob = make_user("bob@example.test", "Bob")

    client = test_app.test_client()
    assert client.get("/api/check-username?username=alice").json["available"] is False
    assert client.get("/api/check-username?username=ALICE").json["available"] is False

    # auth.create_user rejects different casing of existing name
    user, err = auth.create_user("alice2@example.test", "alice")
    assert user is None and "taken" in err.lower()

    # Another user cannot update to different casing of Alice
    bob_client = signed_in_client(test_app, bob)
    resp = bob_client.post("/api/update-username", json={"new_username": "ALICE"})
    assert resp.status_code == 400

    # Same user CAN re-case their own display name
    alice_client = signed_in_client(test_app, alice)
    resp = alice_client.post("/api/update-username", json={"new_username": "alice"})
    assert resp.status_code == 200
    assert resp.json["user"]["display_name"] == "alice"

    # IntegrityError on commit in create_user rolls back cleanly
    def raise_integrity():
        raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))

    with patch.object(db.session, "commit", side_effect=raise_integrity):
        created, err = auth.create_user("race@example.test", "racer_one")
    assert created is None and err is not None

    # IntegrityError on commit in update_username returns 400 cleanly
    with patch.object(db.session, "commit", side_effect=raise_integrity):
        resp = bob_client.post(
            "/api/update-username", json={"new_username": "racer_two"}
        )
    assert resp.status_code == 400
    assert "taken" in resp.json["error"].lower()


# ── H5: throttle.client_ip() trusted proxies & IPv4-mapped IPv6 ──────────────


def test_h5_client_ip_verifies_trusted_proxy_and_validates_xff(test_app, monkeypatch):
    import throttle

    monkeypatch.delenv("OPENCOMPLETION_TRUSTED_PROXIES", raising=False)
    monkeypatch.setenv("OPENCOMPLETION_PROXY_HOPS", "1")

    # Untrusted direct internet client cannot spoof X-Forwarded-For
    with test_app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "198.51.100.5"},
        headers={"X-Forwarded-For": "203.0.113.9"},
    ):
        assert throttle.client_ip() == "198.51.100.5"

    # Loopback proxies (IPv4, IPv6, IPv4-mapped IPv6) ARE trusted by default
    for loopback in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        with test_app.test_request_context(
            "/",
            environ_base={"REMOTE_ADDR": loopback},
            headers={"X-Forwarded-For": "203.0.113.9"},
        ):
            assert throttle.client_ip() == "203.0.113.9"

    # Non-IP tokens in X-Forwarded-For are ignored and fall back to remote_addr
    for bad_xff in ("not-an-ip", "203.0.113.9, garbage-token"):
        with test_app.test_request_context(
            "/",
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
            headers={"X-Forwarded-For": bad_xff},
        ):
            assert throttle.client_ip() == "127.0.0.1"

    # IPv4-mapped IPv6 in XFF or remote_addr normalizes to plain IPv4
    with test_app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Forwarded-For": "::ffff:203.0.113.7"},
    ):
        assert throttle.client_ip() == "203.0.113.7"

    # OPENCOMPLETION_TRUSTED_PROXIES CIDR
    monkeypatch.setenv("OPENCOMPLETION_TRUSTED_PROXIES", "10.0.0.0/8, 192.168.1.5")
    with test_app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "10.2.3.4"},
        headers={"X-Forwarded-For": "203.0.113.42"},
    ):
        assert throttle.client_ip() == "203.0.113.42"
    with test_app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "198.51.100.5"},
        headers={"X-Forwarded-For": "203.0.113.42"},
    ):
        assert throttle.client_ip() == "198.51.100.5"

    # OPENCOMPLETION_TRUSTED_PROXIES="*" trusts any proxy
    monkeypatch.setenv("OPENCOMPLETION_TRUSTED_PROXIES", "*")
    with test_app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "198.51.100.5"},
        headers={"X-Forwarded-For": "203.0.113.42"},
    ):
        assert throttle.client_ip() == "203.0.113.42"


# ── H7 + H20: delete_room stops replies, clears forked_from_id, commits before destroy


def test_h7_h20_delete_room_stops_replies_clears_forks_and_commits_before_destroy(
    test_app, monkeypatch
):
    import routes
    from models import Room, Sandbox, db
    from tools import sandbox as tool_sandbox

    owner = make_user("owner@example.test", "owner")
    parent = make_room("parent-room", owner=owner)
    child = make_room("child-room", owner=owner, forked_from_id=parent.id)
    sb = Sandbox(
        room_id=parent.id,
        service_id="svc-delete-test",
        name="oc-parent",
        state="running",
        token_sha256="deadbeef" * 8,
    )
    db.session.add(sb)
    db.session.commit()
    parent_id = parent.id
    sb_id = sb.id

    stop_set = set()
    monkeypatch.setitem(routes.DEPS, "stop_requests", stop_set)
    monkeypatch.setitem(routes.DEPS, "streaming_replies", {"parent-room": 1})
    monkeypatch.delitem(routes.DEPS, "stop_room", raising=False)

    observed_during_destroy = {}

    def fake_destroy(sandbox_obj, reason):
        # Verify DB transaction already committed BEFORE remote destroy!
        observed_during_destroy["room_gone"] = db.session.get(Room, parent_id) is None
        fresh_sb = db.session.get(Sandbox, sb_id)
        observed_during_destroy["sb_room_id"] = fresh_sb.room_id
        observed_during_destroy["sb_state"] = fresh_sb.state
        observed_during_destroy["sb_token"] = fresh_sb.token_sha256
        return True

    monkeypatch.setattr(tool_sandbox, "destroy", fake_destroy)

    client = signed_in_client(test_app, owner)
    resp = client.delete(f"/api/rooms/{parent_id}/delete")
    assert resp.status_code == 200

    assert "parent-room" in stop_set
    assert db.session.get(Room, parent_id) is None
    assert db.session.get(Room, child.id).forked_from_id is None
    assert observed_during_destroy == {
        "room_gone": True,
        "sb_room_id": None,
        "sb_state": "destroy_pending",
        "sb_token": None,
    }
    assert db.session.get(Sandbox, sb_id) is None


# ── M13: Session cleanup on login/logout & pending_email expiration ──────────


def test_m13_session_cleanup_and_pending_email_expiry(test_app):
    import auth

    alice = make_user("alice@example.test", "alice")

    # login_user clears pending_email, pending_email_at, code_jobs
    with test_app.test_request_context():
        from flask import session

        session["pending_email"] = "old@example.test"
        session["pending_email_at"] = time.time()
        session["code_jobs"] = ["job-1"]
        auth.login_user(alice)
        assert "pending_email" not in session
        assert "pending_email_at" not in session
        assert "code_jobs" not in session

        # logout_user also clears them
        session["pending_email"] = "other@example.test"
        session["pending_email_at"] = time.time()
        session["code_jobs"] = ["job-2"]
        auth.logout_user()
        assert "pending_email" not in session
        assert "pending_email_at" not in session
        assert "code_jobs" not in session

    # verify_otp sets pending_email_at, and expired pending_email is rejected
    client = test_app.test_client()
    with client.session_transaction() as sess:
        sess["pending_email"] = "expired@example.test"
        sess["pending_email_at"] = time.time() - 901

    resp = client.post("/auth/claim-name", json={"display_name": "freshuser"})
    assert resp.status_code == 400
    assert "expired" in resp.json["error"].lower()
    with client.session_transaction() as sess:
        assert "pending_email" not in sess
        assert "pending_email_at" not in sess


# ── M14: OPENCOMPLETION_GUEST_CODE_EXEC=off & CODE_JOB_THROTTLE ──────────────


def test_m14_guest_code_exec_off_enforced_across_all_code_routes(test_app, monkeypatch):
    import routes

    monkeypatch.setenv("OPENCOMPLETION_GUEST_CODE_EXEC", "off")
    for k, v in KEYS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setitem(
        routes.DEPS, "get_openai_client_and_model", lambda name: (MagicMock(), "m")
    )

    guest = test_app.test_client()
    with (
        patch("routes.code.create_completion_skip_thinking") as model_call,
        patch("un.get_job") as get_job,
        patch("un.cancel_job") as cancel_job,
    ):
        assert (
            guest.post(
                "/api/fix-code",
                json={"code": "x", "language": "python", "stderr": "err"},
            ).status_code
            == 401
        )
        assert (
            guest.post(
                "/api/generate-artifact-name",
                json={"code": "print(1)", "language": "python"},
            ).status_code
            == 401
        )
        assert guest.get("/api/code/jobs/job-1").status_code == 401
        assert guest.delete("/api/code/jobs/job-1").status_code == 401

    model_call.assert_not_called()
    get_job.assert_not_called()
    cancel_job.assert_not_called()


def test_m14_code_job_status_and_cancel_are_throttled(test_app, monkeypatch):
    from routes import code

    for k, v in KEYS.items():
        monkeypatch.setenv(k, v)
    user = make_user("coder@example.test", "coder")
    client = signed_in_client(test_app, user)
    with patch("un._make_request", return_value={"job_id": "job-99"}):
        assert (
            client.post(
                "/api/code/execute", json={"language": "python", "code": "print(1)"}
            ).status_code
            == 200
        )

    set_throttle(monkeypatch, code.CODE_JOB_THROTTLE, 2)
    with (
        patch("un.get_job", return_value={"status": "running"}) as get_job,
        patch("un.cancel_job", return_value={"cancelled": True}) as cancel_job,
    ):
        assert client.get("/api/code/jobs/job-99").status_code == 200
        assert client.delete("/api/code/jobs/job-99").status_code == 200
        blocked_get = client.get("/api/code/jobs/job-99")
        blocked_del = client.delete("/api/code/jobs/job-99")
    assert (
        blocked_get.status_code == 429 and int(blocked_get.headers["Retry-After"]) > 0
    )
    assert (
        blocked_del.status_code == 429 and int(blocked_del.headers["Retry-After"]) > 0
    )
    assert get_job.call_count == 1
    assert cancel_job.call_count == 1
    code.CODE_JOB_THROTTLE.reset()


# ── M15: Malformed JSON & error detail leakage in routes/code.py ─────────────


@pytest.mark.parametrize(
    "body",
    [
        ["python", "print(1)"],
        "just a string",
        123,
        {"language": 42, "code": "print(1)"},
        {"language": "python", "code": ["print(1)"]},
        {"language": "   ", "code": "print(1)"},
        {"language": "python", "code": "   "},
        {"language": "p" * 41, "code": "print(1)"},
        {"language": "python", "code": "x" * 200001},
    ],
)
def test_m15_execute_validates_payload_without_500(test_app, monkeypatch, body):
    for k, v in KEYS.items():
        monkeypatch.setenv(k, v)
    user = make_user("v@example.test", "validator")
    client = signed_in_client(test_app, user)
    with patch("un._make_request") as call:
        resp = client.post("/api/code/execute", json=body)
    assert resp.status_code == 400
    call.assert_not_called()


def test_m15_unsandbox_errors_hide_raw_exception_and_upstream_body(
    test_app, monkeypatch
):
    for k, v in KEYS.items():
        monkeypatch.setenv(k, v)
    user = make_user("e@example.test", "erruser")
    client = signed_in_client(test_app, user)

    upstream = MagicMock(status_code=500, text="secret internal trace /etc/passwd")
    with patch(
        "un._make_request", side_effect=requests.exceptions.HTTPError(response=upstream)
    ):
        resp = client.post(
            "/api/code/execute", json={"language": "python", "code": "print(1)"}
        )
    assert resp.status_code == 500
    assert "upstream_body" not in resp.json
    assert "/etc/passwd" not in resp.get_data(as_text=True)

    with patch(
        "un._make_request",
        side_effect=RuntimeError("connection to http://10.0.0.9:8000 failed"),
    ):
        resp = client.post(
            "/api/code/execute", json={"language": "python", "code": "print(1)"}
        )
    assert resp.status_code == 500
    assert "10.0.0.9" not in resp.get_data(as_text=True)
    assert resp.json == {"error": "Code execution service error"}


# ── M16: auth.get_default_from_email ignores request.host & is lazy ──────────


def test_m16_default_from_email_ignores_request_host_and_is_lazy(test_app, monkeypatch):
    import auth

    monkeypatch.setenv("OPENCOMPLETION_PUBLIC_URL", "https://chat.example.org:8443/app")
    with test_app.test_request_context("/", headers={"Host": "evil.attacker.test"}):
        assert auth.get_default_from_email() == "noreply@chat.example.org"

    # Falls back to validated socket.getfqdn(), then localhost when invalid
    monkeypatch.delenv("OPENCOMPLETION_PUBLIC_URL", raising=False)
    with patch("socket.getfqdn", return_value="mail.valid.test"):
        with test_app.test_request_context("/", headers={"Host": "evil.attacker.test"}):
            assert auth.get_default_from_email() == "noreply@mail.valid.test"

    with patch("socket.getfqdn", return_value="bad host\r\nBcc: victim@x.com"):
        assert auth.get_default_from_email() == "noreply@localhost"

    # Lazy: SMTP_FROM_EMAIL set -> get_default_from_email never called
    monkeypatch.setenv("SMTP_FROM_EMAIL", "custom@example.org")
    monkeypatch.setenv("OPENCOMPLETION_OTP_CONSOLE", "on")
    with (
        patch.object(
            auth, "get_default_from_email", side_effect=AssertionError("called")
        ),
        patch("smtplib.SMTP", side_effect=ConnectionRefusedError),
    ):
        assert auth.send_otp_email("u@example.org", "123456") == "console"

    # Empty SMTP_FROM_EMAIL -> calls get_default_from_email
    monkeypatch.setenv("SMTP_FROM_EMAIL", "   ")
    with (
        patch.object(
            auth, "get_default_from_email", return_value="noreply@fallback.test"
        ) as fn,
        patch("smtplib.SMTP", side_effect=ConnectionRefusedError),
    ):
        assert auth.send_otp_email("u@example.org", "123456") == "console"
        fn.assert_called_once()


# ── M17: Negative caching on /speech/voices & throttle before buffering ──────


def test_m17_voices_negative_cache_prevents_amplification(test_app, monkeypatch):
    from routes import speech

    speech._voices_cache.clear()
    monkeypatch.setenv("SPEECH_ENDPOINT_1", "https://down.test/v1")

    with patch.object(
        speech.requests, "get", side_effect=requests.ConnectionError("down")
    ) as get:
        client = test_app.test_client()
        assert client.get("/speech/voices").status_code == 502
        assert client.get("/speech/voices").status_code == 502
        assert client.get("/speech/voices").status_code == 502
        assert get.call_count == 1  # negative-cached after first failure

    # Once negative TTL expires, it retries and recovers
    speech._voices_cache["at"] -= speech.VOICES_FAIL_TTL_S + 1
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"data": [{"id": "tts-1", "voices": ["alloy"]}]}
    with patch.object(speech.requests, "get", return_value=ok) as get:
        resp = test_app.test_client().get("/speech/voices")
        assert resp.status_code == 200
        assert get.call_count == 1
    speech._voices_cache.clear()


def test_m17_upload_and_transcribe_throttle_before_buffering(test_app, monkeypatch):
    from routes import files, speech

    make_room("lobby")
    set_throttle(monkeypatch, files.UPLOAD_THROTTLE, 1)
    set_throttle(monkeypatch, speech.TRANSCRIBE_THROTTLE, 1)

    client = test_app.test_client()
    # Exhaust upload throttle
    assert (
        client.post(
            "/api/rooms/lobby/attachments",
            data={"file": (io.BytesIO(b"ok"), "a.txt", "text/plain")},
            content_type="multipart/form-data",
        ).status_code
        == 201
    )

    # Second request must hit 429 BEFORE request.files / stream read
    class ExplodingStream(io.BytesIO):
        def read(self, *args, **kwargs):
            raise AssertionError("body stream must not be read when throttled")

    resp = client.post(
        "/api/rooms/lobby/attachments",
        input_stream=ExplodingStream(b"x" * 100),
        content_type="multipart/form-data; boundary=abc",
        headers={"Content-Length": "100"},
    )
    assert resp.status_code == 429 and int(resp.headers["Retry-After"]) > 0

    # Exhaust transcribe throttle
    monkeypatch.setenv("SPEECH_ENDPOINT_1", "https://stt.test/v1")
    with patch.object(
        speech.requests,
        "post",
        return_value=SimpleNamespace(ok=True, json=lambda: {"text": "hi"}),
    ):
        assert (
            client.post(
                "/speech/transcribe",
                data={"file": (io.BytesIO(b"audio"), "a.webm", "audio/webm")},
                content_type="multipart/form-data",
            ).status_code
            == 200
        )

    resp = client.post(
        "/speech/transcribe",
        input_stream=ExplodingStream(b"x" * 100),
        content_type="multipart/form-data; boundary=abc",
        headers={"Content-Length": "100"},
    )
    assert resp.status_code == 429 and int(resp.headers["Retry-After"]) > 0
    files.UPLOAD_THROTTLE.reset()
    speech.TRANSCRIBE_THROTTLE.reset()


# ── M28: Chat history downloads are explicitly ordered by Message.id ─────────


def test_m28_download_history_orders_by_message_id(test_app):
    from models import Message, db

    room = make_room("ordered")
    for text in ("first", "second", "third"):
        db.session.add(Message(username="ada", content=text, room_id=room.id))
        db.session.commit()

    client = test_app.test_client()
    js = client.get("/download_chat_history?room_name=ordered").get_json()
    assert [m["content"] for m in js["messages"]] == ["first", "second", "third"]

    md = client.get("/download_chat_history_md?room_name=ordered").get_data(
        as_text=True
    )
    assert md.index("first") < md.index("second") < md.index("third")


# ── L3: Private room existence oracle returns 404 on fork/archive/delete ─────


def test_l3_private_room_returns_404_not_403_on_fork_archive_delete(test_app):
    owner = make_user("owner@example.test", "owner")
    stranger = make_user("stranger@example.test", "stranger")
    priv = make_room("secret-room", owner=owner, private=True)
    pub = make_room("public-room", owner=owner, private=False)

    for client in (test_app.test_client(), signed_in_client(test_app, stranger)):
        r_fork = client.post(f"/api/rooms/{priv.id}/fork", json={})
        r_arch = client.post(f"/api/rooms/{priv.id}/archive")
        r_del = client.delete(f"/api/rooms/{priv.id}/delete")
        assert r_fork.status_code == 404 and r_fork.json == {"error": "Room not found"}
        assert r_arch.status_code == 404 and r_arch.json == {"error": "Room not found"}
        assert r_del.status_code == 404 and r_del.json == {"error": "Room not found"}

    # Public room owned by someone else still returns 403 for archive/delete
    stranger_client = signed_in_client(test_app, stranger)
    assert stranger_client.post(f"/api/rooms/{pub.id}/archive").status_code == 403
    assert stranger_client.delete(f"/api/rooms/{pub.id}/delete").status_code == 403


# ── L4: Unexpected JSON payload in POST /speech/transcribe ───────────────────


def test_l4_transcribe_handles_unexpected_json_and_fails_over(test_app, monkeypatch):
    from routes import speech

    speech.TRANSCRIBE_THROTTLE.reset()
    monkeypatch.setenv("SPEECH_ENDPOINT_1", "https://bad1.test/v1")
    monkeypatch.setenv("SPEECH_ENDPOINT_2", "https://bad2.test/v1")
    monkeypatch.setenv("SPEECH_ENDPOINT_3", "https://good.test/v1")

    def fake_post(url, **kwargs):
        if url.startswith("https://bad1.test"):
            return SimpleNamespace(ok=True, json=lambda: ["not", "a", "dict"])
        if url.startswith("https://bad2.test"):
            return SimpleNamespace(ok=True, json=lambda: {"text": 12345})
        return SimpleNamespace(ok=True, json=lambda: {"text": "  recovered  "})

    monkeypatch.setattr(speech.requests, "post", fake_post)
    resp = test_app.test_client().post(
        "/speech/transcribe",
        data={"file": (io.BytesIO(b"RIFFdata"), "speech.webm", "audio/webm")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert resp.json == {"text": "recovered"}


# ── L5: SQL LIKE wildcard escaping in search_messages ────────────────────────


def test_l5_search_messages_escapes_like_underscore_wildcard(test_app):
    from models import Message, db
    from routes.rooms import search_messages

    r_plain = make_room("plain-room")
    r_under = make_room("under-room")
    db.session.add(
        Message(username="ada", content="hello fooxbar world", room_id=r_plain.id)
    )
    db.session.add(
        Message(username="ada", content="literal foo_bar and ___", room_id=r_under.id)
    )
    db.session.commit()

    assert [r["name"] for r in search_messages("___")] == ["under-room"]
    assert [r["name"] for r in search_messages("foo_bar")] == ["under-room"]


# ── L9: routes/sandbox_proxy.py parameter & crash guards ─────────────────────


def test_l9_sandbox_proxy_refuses_best_of_store_bad_stream_and_guards_logging(
    test_app, monkeypatch, capsys
):
    import routes
    from models import Sandbox, db
    from tools.sandbox import token_hash

    room = make_room("sb-room")
    token = "ocsb-test-token-l9"
    sb = Sandbox(
        room_id=room.id,
        service_id="svc-l9",
        name="oc-l9",
        state="running",
        model="qwen",
        token_sha256=token_hash(token),
    )
    db.session.add(sb)
    db.session.commit()

    asks = []

    def fake_create(**kwargs):
        asks.append(kwargs)
        return SimpleNamespace(
            model_dump=lambda: {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "reasoning_content": "just thinking",
                        },
                        "finish_reason": "length",
                    }
                ]
            }
        )

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )
    monkeypatch.setitem(
        routes.DEPS,
        "get_openai_client_and_model",
        lambda m: (fake_client, "resolved/qwen"),
    )

    headers = {"Authorization": f"Bearer {token}"}
    client = test_app.test_client()

    # Non-boolean stream rejected with 400
    for bad_stream in ("false", "true", 1, None, []):
        resp = client.post(
            "/api/sandbox/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "hi"}],
                "stream": bad_stream,
            },
            headers=headers,
        )
        assert resp.status_code == 400
        assert "boolean" in resp.json["error"]["message"]

    # best_of & store stripped; non-dict chat_template_kwargs & non-list tools don't crash note_thinking_only
    resp = client.post(
        "/api/sandbox/v1/chat/completions",
        json={
            "messages": [{"role": "user", "content": "hi"}],
            "best_of": 5,
            "store": True,
            "chat_template_kwargs": "not-a-dict",
            "tools": 42,
        },
        headers=headers,
    )
    assert resp.status_code == 200
    (sent,) = asks
    assert "best_of" not in sent and "store" not in sent
    assert "best_of" not in sent.get("extra_body", {})
    assert "store" not in sent.get("extra_body", {})
    assert "thinking-only reply" in capsys.readouterr().out
