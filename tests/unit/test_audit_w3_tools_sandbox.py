"""Regression tests for audit worker w3-tools-sandbox fixes (H13, H14, M18-M24, L1, L7, L8, L10-L12)."""

from gevent import monkey

monkey.patch_all()

import gevent_asyncio  # noqa: E402

gevent_asyncio.wake_executor_jobs()

import asyncio  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import stat  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402
from gevent.lock import BoundedSemaphore  # noqa: E402

import harvest  # noqa: E402
import tools  # noqa: E402
from models import Attachment, Room, Sandbox, db  # noqa: E402
from tools import (  # noqa: E402
    browser,
    loop,
    oversight,
    policy,
    sandbox as tool_sandbox,
    web_fetch,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def mini_app(test_app):
    yield test_app
    tool_sandbox._locks.clear()
    tool_sandbox._fresh.clear()


@pytest.fixture
def room(mini_app):
    r = Room(name="audit-room")
    db.session.add(r)
    db.session.commit()
    return r


def _ctx(room_id=None, **kwargs):
    return tools.ToolContext(
        sid="sid-1",
        email="fox@unturf.com",
        room_id=room_id,
        model="qwen",
        **kwargs,
    )


# -- H13: refused/unparseable JSON arguments are unparsed, never repaired -----


def test_h13_refused_broken_json_is_unparsed_never_repaired(monkeypatch):
    cut = '{"language": "python", "code": "html = r\'\'\'<!DOCTYPE html>\\n<html'
    assert loop.parse_arguments(cut, "run_code") == (None, [])

    monkeypatch.setattr("tools.offered", lambda ctx: {"run_code": "unsandbox"})
    events = []
    calls = [{"id": "c1", "name": "run_code", "arguments": cut}]
    messages = loop.run_round(_ctx(), calls, "", events.append)
    done = events[-1]
    assert done["status"] == "error"
    assert done["unparsed"] == cut
    assert "repaired" not in done and "repaired_from" not in done
    assert loop.repair_marks(done) == {"unparsed": True}
    assert json.loads(messages[-1]["content"]) == {
        "error": "arguments were not a JSON object"
    }

    # Even if parse_arguments returned non-empty repairs alongside None,
    # run_round checks arguments is None before repairs.
    monkeypatch.setattr(loop, "parse_arguments", lambda raw, name=None: (None, ["x"]))
    events2 = []
    loop.run_round(_ctx(), calls, "", events2.append)
    assert events2[-1]["unparsed"] == cut
    assert "repaired" not in events2[-1] and "repaired_from" not in events2[-1]


# -- H14: label_for handles non-string language & whitespace-only values ------


def test_h14_label_for_handles_non_string_and_whitespace_only():
    assert tools.label_for("run_code", {"language": 42, "os": "freebsd"}) == (
        "42 on FreeBSD"
    )
    assert tools.label_for("run_code", {"language": ["py"], "os": "freebsd"}) == (
        "['py'] on FreeBSD"
    )
    assert tools.label_for("delegate", {"task": "   \n\t  "}) == "delegate"
    assert tools.label_for("sandbox_shell", {"command": "\n  \n"}) == "sandbox_shell"
    assert tools.label_for("web_fetch", {"url": "\n  https://a.org/\n"}) == (
        "https://a.org/"
    )


# -- M18: web_fetch isolates per-call errors from global LAST_FETCH_ERROR -----


def test_m18_web_fetch_discards_other_urls_global_error(monkeypatch):
    mine = "https://mine.example/page"
    other = "https://other.example/secret"
    web_fetch.crawler.clear_refusals()
    web_fetch.crawler.clear_last_fetch_error()

    async def fake_fetch_webpage(self, uri, **kwargs):
        # Simulate another concurrent thread overwriting global LAST_FETCH_ERROR
        web_fetch.crawler.LAST_FETCH_ERROR = {
            "type": "http_error",
            "details": "HTTP 403 secret-from-other-room",
            "status_code": 403,
            "uri": other,
        }
        return None, []

    monkeypatch.setattr(web_fetch.GuardedFetcher, "fetch_webpage", fake_fetch_webpage)
    page, failure = asyncio.run(web_fetch._fetch(mine))
    assert page is None and failure is None

    res = web_fetch.fetch_page(mine)
    assert res == {"url": mine, "error": "could not fetch that page"}
    assert "secret-from-other-room" not in res["error"]


def test_m18_web_fetch_recovers_per_call_robots_and_active_refusal(monkeypatch):
    mine = "https://robots.example/private"
    other = "https://other.example/x"
    web_fetch.crawler.clear_refusals()
    web_fetch.crawler.clear_last_fetch_error()

    async def fake_robots_unreachable(self, uri, **kwargs):
        origin = self._robots_origin(uri)
        self.robots_unreachable[origin] = "HTTP 503"
        web_fetch.crawler.LAST_FETCH_ERROR = {
            "type": "timeout",
            "details": "other timeout",
            "uri": other,
        }
        return None, []

    monkeypatch.setattr(
        web_fetch.GuardedFetcher, "fetch_webpage", fake_robots_unreachable
    )
    res = web_fetch.fetch_page(mine)
    assert "robots.txt (HTTP 503)" in res["error"]
    assert "other timeout" not in res["error"]

    # Active refusal recovered even when global LAST_FETCH_ERROR belongs to other
    refused_url = "https://refused.example/page"
    web_fetch.crawler.remember_refusal(refused_url, 403)
    try:

        async def fake_refused(self, uri, **kwargs):
            web_fetch.crawler.LAST_FETCH_ERROR = {
                "type": "timeout",
                "details": "other timeout",
                "uri": other,
            }
            return None, []

        monkeypatch.setattr(web_fetch.GuardedFetcher, "fetch_webpage", fake_refused)
        res2 = web_fetch.fetch_page(refused_url)
        assert "HTTP 403" in res2["error"] and "other timeout" not in res2["error"]
    finally:
        web_fetch.crawler.clear_refusals()
        web_fetch.crawler.clear_last_fetch_error()


# -- M19: SSRF filter hardening in web_fetch.is_public ------------------------


@pytest.mark.parametrize(
    "address,expected",
    [
        ("93.184.215.14", True),
        ("2606:4700::6810:84e5", True),
        ("::ffff:93.184.215.14", True),
        ("224.0.0.1", False),
        ("239.255.255.250", False),
        ("ff0e::1", False),
        ("ff02::1%eth0", False),
        ("64:ff9b::127.0.0.1", False),
        ("64:ff9b::169.254.169.254", False),
        ("64:ff9b::93.184.215.14", False),
        ("64:ff9b:1::127.0.0.1", False),
        ("64:ff9b:1::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:169.254.169.254", False),
        ("::ffff:10.0.0.1", False),
        ("::ffff:224.0.0.1", False),
        ("::ffff:0.0.0.0", False),
        ("fe80::1%eth0", False),
        ("100.64.0.1", False),
        (None, False),
        (12345, False),
    ],
)
def test_m19_is_public_rejects_ssrf_bypasses(address, expected):
    assert web_fetch.is_public(address) is expected


# -- M20 + L1: sandbox lifecycle & locking races ------------------------------


def test_m20_freeze_if_idle_respects_locks_and_rechecks_last_used(
    mini_app, room, monkeypatch
):
    sandbox = Sandbox(
        room_id=room.id,
        service_id="svc-1",
        name="oc-1",
        state="running",
        last_used_at=time.time() - policy.sandbox_idle() - 60,
    )
    db.session.add(sandbox)
    db.session.commit()

    froze = []
    monkeypatch.setattr(
        tool_sandbox.un, "freeze_service", lambda sid: froze.append(sid)
    )

    # Held turn lock -> skipped
    turn_lock = tool_sandbox._locks.setdefault((room.id, "turn"), BoundedSemaphore(1))
    turn_lock.acquire()
    try:
        tool_sandbox.freeze_if_idle(sandbox.id, app=mini_app)
        assert froze == []
    finally:
        turn_lock.release()

    # Held delegate lock -> skipped
    del_lock = tool_sandbox._locks.setdefault(
        (room.id, "delegate"), BoundedSemaphore(1)
    )
    del_lock.acquire()
    try:
        tool_sandbox.freeze_if_idle(sandbox.id, app=mini_app)
        assert froze == []
    finally:
        del_lock.release()

    # last_used_at refreshed while freeze_service runs -> do not mark frozen
    def refresh_during_freeze(sid):
        froze.append(sid)
        with mini_app.app_context():
            sb = db.session.get(Sandbox, sandbox.id)
            sb.last_used_at = time.time()
            db.session.commit()

    monkeypatch.setattr(tool_sandbox.un, "freeze_service", refresh_during_freeze)
    tool_sandbox.freeze_if_idle(sandbox.id, app=mini_app)
    assert froze == ["svc-1"]
    db.session.expire_all()
    assert db.session.get(Sandbox, sandbox.id).state == "running"


def test_m20_ready_does_not_mark_running_if_wake_fails(mini_app, room, monkeypatch):
    sandbox = Sandbox(
        room_id=room.id,
        service_id="svc-2",
        name="oc-2",
        state="frozen",
        last_used_at=time.time() - 500,
    )
    db.session.add(sandbox)
    db.session.commit()

    def boom(sid):
        raise RuntimeError("wake failed")

    monkeypatch.setattr(tool_sandbox, "_wait_running", boom)
    with pytest.raises(RuntimeError, match="wake failed"):
        tool_sandbox.ready(_ctx(room.id))
    db.session.expire_all()
    assert db.session.get(Sandbox, sandbox.id).state == "frozen"

    monkeypatch.setattr(tool_sandbox, "_wait_running", lambda sid: None)
    got = tool_sandbox.ready(_ctx(room.id))
    assert got.state == "running"


def test_m20_reattach_marks_running_after_wait_succeeds(mini_app, room, monkeypatch):
    sandbox = Sandbox(
        room_id=room.id,
        service_id="svc-3",
        name="oc-3",
        state="frozen",
        model="qwen",
    )
    db.session.add(sandbox)
    db.session.commit()

    monkeypatch.setattr(tool_sandbox, "_wait_running", lambda sid: None)
    run = tool_sandbox._DelegateRun(_ctx(room.id), "task")
    armed = {}
    err = run._reattach(
        {"sandbox_id": sandbox.id, "run_dir": "/tmp/r", "token_sha256": "tok"},
        armed,
    )
    assert err is None
    db.session.expire_all()
    assert db.session.get(Sandbox, sandbox.id).state == "running"


def test_m20_missing_linked_files_uses_turn_lock(mini_app, room, monkeypatch):
    sandbox = Sandbox(
        room_id=room.id,
        service_id="svc-4",
        name="oc-4",
        state="running",
    )
    db.session.add(sandbox)
    db.session.commit()

    called = []
    monkeypatch.setattr(
        tool_sandbox,
        "_execute",
        lambda *a, **k: called.append(a) or {"status": "completed", "stdout": ""},
    )
    monkeypatch.setattr(tool_sandbox, "TURN_CHECK_S", 0.01)

    turn_lock = tool_sandbox._locks.setdefault((room.id, "turn"), BoundedSemaphore(1))
    turn_lock.acquire()
    try:
        # Stopped while waiting for the turn lock -> returns [] without running _execute
        ctx = _ctx(room.id, stopped=lambda: True)
        assert tool_sandbox.missing_linked_files(ctx, "[f](/root/work/a.txt)") == []
        assert called == []
    finally:
        turn_lock.release()


def test_l1_forget_room_accepts_sandbox_id_and_cleans_unheld_locks(
    mini_app, room, monkeypatch
):
    sandbox = Sandbox(
        room_id=None,  # already detached from room before remote delete
        service_id="svc-5",
        name="oc-5",
        state="running",
    )
    db.session.add(sandbox)
    db.session.commit()

    deleted = []
    monkeypatch.setattr(
        tool_sandbox.un,
        "_make_request",
        lambda method, path, *a, **k: deleted.append((method, path)),
    )
    monkeypatch.setattr(tool_sandbox, "_keys", lambda: ("pub", "sec"))

    turn_lock = BoundedSemaphore(1)
    del_lock = BoundedSemaphore(1)
    del_lock.acquire()  # simulate a held lock that must not be dropped
    tool_sandbox._locks[(room.id, "turn")] = turn_lock
    tool_sandbox._locks[(room.id, "delegate")] = del_lock
    try:
        tool_sandbox.forget_room(room.id, sandbox_id=sandbox.id)
        assert deleted == [("DELETE", "/services/svc-5")]
        assert db.session.get(Sandbox, sandbox.id) is None
        assert (room.id, "turn") not in tool_sandbox._locks
        assert (room.id, "delegate") in tool_sandbox._locks
    finally:
        del_lock.release()
        tool_sandbox._locks.pop((room.id, "delegate"), None)


# -- M21: stale peek_offset after delegate restart ----------------------------


def test_m21_delegate_peek_offset_reset_and_resume(mini_app, room, monkeypatch):
    sandbox = Sandbox(room_id=room.id, service_id="svc-6", name="oc-6", state="running")
    db.session.add(sandbox)
    db.session.commit()

    launched = []

    def fake_execute(sb, cmd, timeout):
        launched.append(cmd)
        return {"status": "completed", "exit_code": 0, "stdout": "1234\n"}

    monkeypatch.setattr(tool_sandbox, "_execute", fake_execute)
    monkeypatch.setattr(tool_sandbox, "_wait_running", lambda sid: None)

    # 1. Fresh _lost() without watch.session_id resets peek_offset to 0
    run = tool_sandbox._DelegateRun(_ctx(room.id), "do work")
    run.sandbox = sandbox
    run.model = "qwen"
    run.run_dir = "/root/.opencompletion/delegate-1"
    run.session = {"id": None, "resumed": False}
    run.watch = oversight.Watch(0)
    run.peek_offset = 4096
    assert run._lost("__LOST__\n") is None
    assert run.peek_offset == 0
    assert "--resume" not in launched[-1]

    # 2. _lost() WITH watch.session_id resumes that session and keeps peek_offset
    run2 = tool_sandbox._DelegateRun(_ctx(room.id), "do work")
    run2.sandbox = sandbox
    run2.model = "qwen"
    run2.run_dir = "/root/.opencompletion/delegate-2"
    run2.session = {"id": None, "resumed": False}
    run2.watch = oversight.Watch(0)
    run2.watch.session_id = "sess-live-9"
    run2.peek_offset = 2048
    assert run2._lost("__LOST__\n") is None
    assert run2.peek_offset == 2048
    assert "--resume sess-live-9" in launched[-1]

    # 3. _exited() fallback from failed --resume resets peek_offset to 0
    run3 = tool_sandbox._DelegateRun(_ctx(room.id), "do work")
    run3.sandbox = sandbox
    run3.model = "qwen"
    run3.run_dir = "/root/.opencompletion/delegate-3"
    run3.session = {"id": "sess-gone", "resumed": True, "launched_at": time.monotonic()}
    run3.card = {"session": {"resumed": True}}
    run3.peek_offset = 1024
    assert run3._exited("__EXIT__1\n\n__STDERR__\nno such session\n") is None
    assert run3.peek_offset == 0
    assert "--resume" not in launched[-1]


# -- M22: multi-call tool round advances checkpoint ---------------------------


def test_m22_multi_call_round_advances_checkpoint(monkeypatch):
    monkeypatch.setattr(
        "tools.offered",
        lambda ctx: {"run_code": "unsandbox", "web_search": "server"},
    )
    checkpoints = []
    ran = []

    def fake_run(ctx, name, arguments):
        ran.append((name, arguments))
        if name == "run_code":
            ctx.checkpoint({"job_id": "job-0"})
            return {"status": "completed", "exit_code": 0, "stdout": "ok"}
        return {"results": [{"url": "https://a.org/", "title": "A", "snippet": ""}]}

    monkeypatch.setattr("tools.run", fake_run)
    calls = [
        {
            "id": "c0",
            "name": "run_code",
            "arguments": '{"language": "python", "code": "1"}',
        },
        {"id": "c1", "name": "web_search", "arguments": '{"query": "elmo"}'},
    ]
    ctx = _ctx(
        checkpoint=lambda state: checkpoints.append(json.loads(json.dumps(state)))
    )
    loop.run_round(ctx, calls, "")

    assert checkpoints[0] == {"call_index": 0, "done": [], "run": {"job_id": "job-0"}}
    assert checkpoints[1]["call_index"] == 1
    assert checkpoints[1]["run"] is None
    assert [m["tool_call_id"] for m in checkpoints[1]["done"]] == ["c0"]
    assert checkpoints[2]["call_index"] == 2
    assert [m["tool_call_id"] for m in checkpoints[2]["done"]] == ["c0", "c1"]

    # Resuming from checkpoints[1] skips c0 and runs only c1
    ran.clear()
    resumed_msgs = loop.run_round(ctx, calls, "", resume=checkpoints[1])
    assert ran == [("web_search", {"query": "elmo"})]
    assert [m["tool_call_id"] for m in resumed_msgs[1:]] == ["c0", "c1"]

    # A round where no call checkpoints never writes a checkpoint
    checkpoints.clear()
    loop.run_round(ctx, [calls[1]], "")
    assert checkpoints == []


# -- M23: command timeouts treated as failure in _put_attachment & _steer -----


def test_m23_timeouts_treated_as_failure_in_put_attachment_and_steer(
    mini_app, room, monkeypatch
):
    sandbox = Sandbox(room_id=room.id, service_id="svc-7", name="oc-7", state="running")
    db.session.add(sandbox)
    data = b"hello world"
    att = Attachment(
        room_id=room.id,
        public_id="0123456789abcdef0123456789abcdef",
        filename="data.txt",
        mime_type="text/plain",
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        username="fox",
    )
    db.session.add(att)
    db.session.commit()

    monkeypatch.setattr(tool_sandbox, "ready", lambda ctx: sandbox)
    monkeypatch.setattr(tool_sandbox, "read_attachment", lambda a: data)

    # 1. _put_attachment timeout on initial mkdir/truncate
    monkeypatch.setattr(
        tool_sandbox,
        "_execute",
        lambda sb, cmd, t: {"status": "timeout", "error": "no result within 60s"},
    )
    res = tool_sandbox._put_attachment(_ctx(room.id), att.url, "/root/work/data.txt")
    assert "error" in res and "could not write" in res["error"]

    # 2. _put_attachment timeout on chunk write triggers cleanup and returns error
    cmds = []

    def exec_chunk_timeout(sb, cmd, t):
        cmds.append(cmd)
        if len(cmds) == 1:
            return {"status": "completed", "exit_code": 0}
        if len(cmds) == 2:
            return {"status": "timeout", "error": "no result within 60s"}
        return {"status": "completed", "exit_code": 0}

    monkeypatch.setattr(tool_sandbox, "_execute", exec_chunk_timeout)
    res2 = tool_sandbox._put_attachment(_ctx(room.id), att.url, "/root/work/data.txt")
    assert "stopped at byte 0" in res2["error"]
    assert any("rm -f" in c for c in cmds)

    # 3. _steer timeout returns non-None error string instead of None (delivered)
    monkeypatch.setattr(
        tool_sandbox,
        "_execute",
        lambda sb, cmd, t: {"status": "timeout", "error": "no result within 30s"},
    )
    undelivered = tool_sandbox._steer(sandbox, "/tmp/r", "sess-1", "please stop")
    assert undelivered and "no result within 30s" in undelivered


# -- M24: unvalidated __VITALS__ JSON -----------------------------------------


def test_m24_malformed_vitals_json_handled_safely():
    assert tool_sandbox._read_vitals("__VITALS__ [1, 2, 3]\nbody") == (None, "body")
    assert tool_sandbox._read_vitals('__VITALS__ "text"\nbody') == (None, "body")
    assert tool_sandbox._read_vitals("__VITALS__ 123\nbody") == (None, "body")
    assert tool_sandbox._read_vitals("__VITALS__ null\nbody") == (None, "body")
    assert tool_sandbox._read_vitals('__VITALS__ {"ok": 1}\nbody') == (
        {"ok": 1},
        "body",
    )

    assert tool_sandbox.files_written("not a dict") == []
    assert tool_sandbox.files_written({"files": "not a dict"}) == []
    assert tool_sandbox.files_written({"files": {"changed": 123}}) == []
    assert tool_sandbox.files_written({"files": {"changed": "abc"}}) == []

    watch = oversight.Watch(0)
    assert not watch.observe(
        {"plan": "bad", "files": {"count": 0, "changed": 123}}, "", 15
    )
    assert watch.observe({"plan": "bad", "files": {"count": 1, "changed": 123}}, "", 20)
    assert not watch.observe({"plan": [1], "files": "bad"}, "", 30)


# -- L7: _recreate and destroy clear delegate_session_id ----------------------


def test_l7_recreate_and_destroy_clear_delegate_session_id(mini_app, room, monkeypatch):
    sandbox = Sandbox(
        room_id=room.id,
        service_id="svc-8",
        name="oc-8",
        state="running",
        delegate_session_id="sess-old",
    )
    db.session.add(sandbox)
    db.session.commit()

    monkeypatch.setattr(tool_sandbox, "_keys", lambda: ("pub", "sec"))
    monkeypatch.setattr(tool_sandbox.un, "_make_request", lambda *a, **k: {})
    assert tool_sandbox.destroy(sandbox, "test") is True
    assert sandbox.delegate_session_id is None

    sandbox.delegate_session_id = "sess-stale"
    db.session.commit()
    monkeypatch.setattr(tool_sandbox, "_new_service", lambda ctx: ("svc-9", "oc-9"))
    tool_sandbox._recreate(sandbox, _ctx(room.id))
    assert sandbox.delegate_session_id is None


# -- L8: overseer stop verdict preserved on finished delegate card ------------


def test_l8_overseer_stop_verdict_kept_on_finished_card(mini_app, room, monkeypatch):
    monkeypatch.setenv("OPENCOMPLETION_DELEGATE_REVIEW_S", "30")
    sandbox = Sandbox(
        room_id=room.id, service_id="svc-10", name="oc-10", state="running"
    )
    db.session.add(sandbox)
    db.session.commit()

    monkeypatch.setattr("tools.offered", lambda ctx: {"delegate": "sandbox"})

    def fake_delegate(ctx, name, arguments):
        run = tool_sandbox._DelegateRun(ctx, arguments["task"])
        run.sandbox = sandbox
        run.run_dir = "/tmp/run"
        run.stop = "true"
        run.recent = ""
        run.watch = oversight.Watch(0)
        run.card = {"session": {"resumed": False}, "pulse": {"moved_s": 5}}
        monkeypatch.setattr(run, "_kill", lambda: None)
        monkeypatch.setattr(tool_sandbox.time, "monotonic", lambda: 100.0)
        return run._progressed(None, "")

    monkeypatch.setattr("tools.run", fake_delegate)

    events = []
    ctx = _ctx(
        room.id,
        oversee=lambda digest: "STOP: stuck in a loop",
    )
    loop.run_round(
        ctx,
        [{"id": "c1", "name": "delegate", "arguments": '{"task": "fix bug"}'}],
        "",
        events.append,
    )
    done = events[-1]
    assert done["status"] == "error"
    assert done["oversight"]["decision"] == "stop"
    assert done["oversight"]["note"] == "stuck in a loop"
    assert "pulse" not in done
    # Running update was also notified even though log & vitals were empty
    running_updates = [
        e for e in events if e["status"] == "running" and "oversight" in e
    ]
    assert running_updates and running_updates[-1]["oversight"]["decision"] == "stop"
    assert "pulse" not in running_updates[-1]


# -- L10: unhashable request_id in browser.resolve ----------------------------


def test_l10_browser_resolve_rejects_non_string_request_id():
    assert browser.resolve("sid-1", {"request_id": {"bad": "dict"}}) is False
    assert browser.resolve("sid-1", {"request_id": ["list"]}) is False
    assert browser.resolve("sid-1", {"request_id": 123}) is False
    assert browser.resolve("sid-1", {"request_id": None}) is False


# -- L11: _write_file chunks writes past PUT_CHUNK_BYTES ----------------------


def test_l11_write_file_chunks_past_put_chunk_bytes(
    mini_app, room, tmp_path, monkeypatch
):
    sandbox = Sandbox(
        room_id=room.id, service_id="svc-11", name="oc-11", state="running"
    )
    db.session.add(sandbox)
    db.session.commit()

    monkeypatch.setattr(tool_sandbox, "ready", lambda ctx: sandbox)
    monkeypatch.setattr(tool_sandbox, "PUT_CHUNK_BYTES", 64)

    cmds = []

    def local_execute(sb, command, timeout):
        cmds.append(command)
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
        return {
            "status": "completed",
            "exit_code": done.returncode,
            "stdout": done.stdout,
            "stderr": done.stderr,
        }

    monkeypatch.setattr(tool_sandbox, "_execute", local_execute)

    target = tmp_path / "sub dir" / "big.txt"
    content = ("line with 'quotes' & $(echo nope) and unicode π\n") * 10
    assert len(content.encode()) > 64

    res = tool_sandbox._write_file(_ctx(room.id), str(target), content)
    assert res == {"path": str(target), "bytes": len(content.encode())}
    assert target.read_text(encoding="utf-8") == content
    assert not (tmp_path / "sub dir" / "big.txt.part").exists()
    # More than one command: mkdir/truncate + multiple chunks + sha256/mv
    assert len(cmds) >= 4
    assert any(".part" in c and "mv -f" in c for c in cmds)


# -- L12: harvest.py preserves existing out_dir permissions -------------------


def test_l12_harvest_does_not_chmod_existing_out_dir(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    os.chmod(existing, 0o755)

    harvest.harvest([], [], set(), str(existing))
    assert stat.S_IMODE(os.stat(existing).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(existing / "repair").st_mode) == 0o700

    fresh = tmp_path / "fresh"
    harvest.harvest([], [], set(), str(fresh))
    assert stat.S_IMODE(os.stat(fresh).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(fresh / "repair").st_mode) == 0o700
