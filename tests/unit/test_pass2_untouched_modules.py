"""Unit tests for pass-2 audit fixes across utility, security, tool, and arena modules."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import random
import stat
import sys
import threading
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
RESEARCH = ROOT / "research"
if str(RESEARCH) not in sys.path:
    sys.path.insert(0, str(RESEARCH))

import aside  # noqa: E402
import battleship_arena  # noqa: E402
import battleship_modes  # noqa: E402
import bedrock  # noqa: E402
import classifier  # noqa: E402
import db_migrate  # noqa: E402
import fade  # noqa: E402
import followups  # noqa: E402
import gevent_asyncio  # noqa: E402
import harvest  # noqa: E402
import images  # noqa: E402
import jev_hunter  # noqa: E402
import quality_report  # noqa: E402
import repetition_guard  # noqa: E402
import reply_notes  # noqa: E402
import sampling  # noqa: E402
import venv_prune  # noqa: E402
from tools import browser, oversight  # noqa: E402

# ── 1. images.py ──────────────────────────────────────────────────────


def test_images_extract_redos_linear_and_guards():
    evil = "<img " * 20000 + 'src="not-matching"'
    t0 = time.monotonic()
    assert images.extract_base64_from_img_tag(evil) is None
    assert images.extract_external_image_url(evil) is None
    assert time.monotonic() - t0 < 0.5

    assert images.extract_base64_from_img_tag(None) is None  # type: ignore[arg-type]
    assert images.extract_external_image_url("") is None
    assert images.extract_base64_from_img_tag(
        '<p>hi</p><img alt="x" src="data:image/png;base64,QUJD">'
    ) == ("image/png", "QUJD")
    assert (
        images.extract_external_image_url(
            '<img alt="x" src="https://example.com/a.png">'
        )
        == "https://example.com/a.png"
    )
    # Must not cross tag boundaries
    assert (
        images.extract_external_image_url(
            '<img alt="x"><iframe src="https://example.com/b.png">'
        )
        is None
    )


# ── 2. reply_notes.py ─────────────────────────────────────────────────


def test_reply_notes_redos_linear_and_none_guards():
    evil = "\n" * 40000 + "(tools in this reply: search"
    t0 = time.monotonic()
    assert reply_notes.without_echoed_notes(evil) == evil.rstrip()
    assert time.monotonic() - t0 < 0.5

    sample = (
        "Hello\n\n(tools in this reply: web_search)\n"
        "(tools in your last reply: web_fetch)\nWorld"
    )
    assert reply_notes.without_echoed_notes(sample) == "Hello\nWorld"
    assert reply_notes.without_echoed_notes("(tools in this reply: web_search)") == ""

    out = reply_notes.answer_from_notes([{"role": "user", "content": None}], None)
    assert out[-1]["role"] == "user"
    assert not out[-1]["content"].startswith("None")


# ── 3. migrations/env.py ──────────────────────────────────────────────


def test_migrations_env_preserves_existing_loggers():
    src = (ROOT / "migrations" / "env.py").read_text(encoding="utf-8")
    assert "if config.config_file_name is not None:" in src
    assert "fileConfig(config.config_file_name, disable_existing_loggers=False)" in src


# ── 4. gevent_asyncio.py ──────────────────────────────────────────────


def test_gevent_asyncio_registers_wake_after_wrap_future(monkeypatch):
    order = []

    class FakeCFut:
        def __init__(self):
            self.callbacks = []

        def add_done_callback(self, cb):
            self.callbacks.append(cb)

        def finish(self):
            for cb in list(self.callbacks):
                cb(self)

    class FakeExecutor:
        def __init__(self):
            self.last = None

        def submit(self, func, *args):
            self.last = FakeCFut()
            return self.last

    class FakeLoop:
        _debug = False
        _default_executor = None

        def _check_closed(self):
            pass

        def _check_default_executor(self):
            pass

        def _write_to_self(self):
            order.append("wake")

    def fake_wrap_future(cfut, *, loop=None):
        cfut.add_done_callback(lambda _f: order.append("chain_set_state"))
        return "wrapped"

    # Re-apply patch cleanly on a fresh base class stand-in
    orig = asyncio.base_events.BaseEventLoop.run_in_executor
    monkeypatch.setattr(gevent_asyncio._futures, "wrap_future", fake_wrap_future)
    if getattr(orig, "wakes_its_loop", False):
        patched = orig
    else:
        gevent_asyncio.wake_executor_jobs()
        patched = asyncio.base_events.BaseEventLoop.run_in_executor
        monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "run_in_executor", orig)

    ex = FakeExecutor()
    loop = FakeLoop()
    res = patched(loop, ex, lambda: 42)
    assert res == "wrapped"
    ex.last.finish()
    assert order == ["chain_set_state", "wake"]


# ── 5. sampling.py ────────────────────────────────────────────────────


def test_sampling_o_series_boundaries_and_nonfinite_env(monkeypatch):
    for non_o in ("gpt-4o3", "pro3", "nemo3", "turbo3", "", None):
        cfg = sampling.chat_sampling(non_o)
        assert "max_tokens" in cfg
        assert "temperature" in cfg
        assert "top_p" in cfg

    assert sampling.chat_sampling("o3") == {}
    assert sampling.chat_sampling("o3-mini") == {}
    assert sampling.chat_sampling("openai/o3-mini") == {}
    assert sampling.chat_sampling("o1-mini") == {"temperature": 1}
    assert sampling.chat_sampling("o4-mini") == {"temperature": 1}
    assert sampling.chat_sampling("openai/o1") == {"temperature": 1}

    monkeypatch.setenv("OPENCOMPLETION_TEMPERATURE", "nan")
    monkeypatch.setenv("OPENCOMPLETION_TOP_P", "inf")
    monkeypatch.setenv("OPENCOMPLETION_MAX_TOKENS", "-inf")
    cfg = sampling.chat_sampling("qwen3")
    assert cfg["temperature"] == 0.6
    assert cfg["top_p"] == 0.95
    assert cfg["max_tokens"] == sampling.DEFAULT_MAX_TOKENS


# ── 6. classifier.py ──────────────────────────────────────────────────


def test_classifier_rejects_nonfinite_negative_and_caps_reads():
    assert classifier.default_timeout(
        {"OPENCOMPLETION_CLASSIFIER_TIMEOUT_S": "nan"}
    ) == (classifier.DEFAULT_TIMEOUT_S)
    assert classifier.default_timeout({"OPENCOMPLETION_CLASSIFIER_TIMEOUT_S": "0"}) == (
        classifier.DEFAULT_TIMEOUT_S
    )
    assert classifier.default_timeout(
        {"OPENCOMPLETION_CLASSIFIER_TIMEOUT_S": "-5"}
    ) == (classifier.DEFAULT_TIMEOUT_S)
    assert classifier.default_cooldown(
        {"OPENCOMPLETION_CLASSIFIER_COOLDOWN_S": "-1"}
    ) == (classifier.COOLDOWN_S)
    assert (
        classifier.default_cooldown({"OPENCOMPLETION_CLASSIFIER_COOLDOWN_S": "0"})
        == 0.0
    )
    assert classifier.min_p({"OPENCOMPLETION_CLASSIFIER_MIN_P": "inf"}) == 0.0
    assert classifier.min_p({"OPENCOMPLETION_CLASSIFIER_MIN_P": "-0.2"}) == 0.0
    assert classifier._round(float("nan")) is None
    assert classifier._round(float("inf")) is None

    env = {"MODEL_CLASSIFIER_ENDPOINT_0": "https://example.test"}
    classifier._reset_cooling()
    bad_prob_body = json.dumps(
        {
            "model": "m",
            "answers": {
                "answer": {
                    "type": "choice",
                    "choice": "a",
                    "probabilities": {"a": float("nan"), "b": 0.5},
                }
            },
        }
    )

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    with mock.patch(
        "urllib.request.urlopen", return_value=_Resp(bad_prob_body.encode())
    ):
        with pytest.raises(classifier.ClassifierError, match="invalid"):
            classifier.choose("state", ["a", "b"], env=env)

    # Oversized response is rejected without reading unbounded memory
    classifier._reset_cooling()
    big = b"x" * (classifier.MAX_RESPONSE_BYTES + 10)
    with mock.patch("urllib.request.urlopen", return_value=_Resp(big)):
        with pytest.raises(classifier.ClassifierError, match="size limit"):
            classifier._post_json(
                "https://example.test/v1/systemone", {}, None, 5, env=env
            )

    # HTTPError stream is closed & bounded
    err_body = io.BytesIO(b"e" * 10000)
    http_err = urllib.error.HTTPError("https://example.test", 500, "err", {}, err_body)
    with mock.patch("urllib.request.urlopen", side_effect=http_err):
        with pytest.raises(classifier.ClassifierError, match="HTTP 500"):
            classifier._post_json(
                "https://example.test/v1/systemone", {}, None, 5, env=env
            )
    assert err_body.closed


# ── 7. bedrock.py ─────────────────────────────────────────────────────


def test_bedrock_closes_stream_on_exit_caches_client_and_guards_none(monkeypatch):
    assert (
        bedrock.text_of(
            [{"type": "text", "text": None}, {"type": "text", "text": "ok"}]
        )
        == "\nok"
    )

    class FakeBody(list):
        def __init__(self, items):
            super().__init__(items)
            self.closed = False

        def close(self):
            self.closed = True

    class FakeBoto3:
        def __init__(self):
            self.body = FakeBody(
                [
                    {
                        "chunk": {
                            "bytes": json.dumps(
                                {
                                    "type": "content_block_delta",
                                    "delta": {"type": "text_delta", "text": "hi"},
                                }
                            ).encode()
                        }
                    }
                ]
            )
            self.client_calls = 0

        def Session(self, **kwargs):
            return SimpleNamespace(region_name="us-west-2", client=self._client)

        def _client(self, service, region_name=None):
            self.client_calls += 1
            return SimpleNamespace(
                invoke_model_with_response_stream=lambda **kw: {"body": self.body}
            )

    fake_boto3 = FakeBoto3()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)

    assert list(bedrock.stream("m", [{"role": "user", "content": "hi"}])) == ["hi"]
    assert fake_boto3.body.closed
    # Second call reuses cached client for same (profile, region)
    assert bedrock.client() is bedrock.client()
    assert fake_boto3.client_calls == 1


# ── 8. fade.py ────────────────────────────────────────────────────────


def test_fade_dict_args_and_multimodal_drop_round():
    msgs = [
        {
            "role": "assistant",
            "content": "Checking image",
            "tool_calls": [
                {
                    "id": "c1",
                    "function": {"name": "search", "arguments": {"query": "cats"}},
                },
                {"id": "c2", "function": {"name": "bad", "arguments": 12345}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "res"},
        {"role": "tool", "tool_call_id": "c2", "content": "res2"},
        {
            "role": "assistant",
            "content": [{"type": "image_url", "image_url": {"url": "https://a/b.png"}}],
        },
    ]
    named = fade._calls_by_id(msgs)
    assert named["c1"] == "search cats"
    assert named["c2"] == "bad"

    removed = fade._drop_round(msgs, 0)
    assert removed == 3
    assert isinstance(msgs[0]["content"], list)
    assert msgs[0]["content"][0] == {"type": "text", "text": "Checking image"}
    assert msgs[0]["content"][1]["type"] == "image_url"


# ── 9. repetition_guard.py ────────────────────────────────────────────


def test_repetition_guard_negative_limit_dynamic_tail_and_early_break():
    disabled = repetition_guard.RepetitionGuard(limit=-3)
    assert disabled.limit == 0
    assert not disabled.add("repeat\n" * 50)

    large = repetition_guard.RepetitionGuard(limit=20)
    assert large._tail_chars == 3 * 20 * repetition_guard._UNIT_MAX

    guard = repetition_guard.RepetitionGuard(limit=2)
    assert guard.add("alpha\nalpha\nbeta\nbeta\n")
    assert guard.looping == "alpha"


# ── 10. followups.py & aside.py ───────────────────────────────────────


def test_followups_strip_and_aside_none_guards(monkeypatch):
    monkeypatch.setenv("OPENCOMPLETION_FOLLOWUPS", "  off  ")
    assert not followups.followups_enabled()
    monkeypatch.setenv("OPENCOMPLETION_FOLLOWUPS", " on ")
    assert followups.followups_enabled()

    assert (
        aside.text_of([{"type": "text", "text": None}, {"type": "text", "text": "a"}])
        == "\na"
    )
    text = aside.running_now("model-x", 5, None, [])
    assert "model-x is still working" in text


# ── 11. tools/browser.py ──────────────────────────────────────────────


def test_browser_outer_timeout_propagates_and_empty_tool_result(monkeypatch):
    import gevent

    handlers = {}

    class FakeSocketIO:
        def on(self, event):
            def decorator(fn):
                handlers[event] = fn
                return fn

            return decorator

        def emit(self, *args, **kwargs):
            pass

    sio = FakeSocketIO()
    browser.register(sio)
    # Calling handler with no payload must not raise TypeError
    monkeypatch.setattr(browser, "request", SimpleNamespace(sid="sid-1"))
    handlers["tool_result"]()

    # Outer gevent.Timeout must propagate rather than returning browser timeout dict
    with pytest.raises(gevent.Timeout):
        with gevent.Timeout(0.02):
            browser.ask("sid-1", "web_search", {}, timeout=5.0)
    assert browser._pending == {}


# ── 12. tools/oversight.py ────────────────────────────────────────────


def test_oversight_seen_bounded_and_detects_loop():
    def _alpha_tag(n):
        chars = []
        for _ in range(4):
            chars.append(chr(ord("a") + (n % 26)))
            n //= 26
        return "".join(chars)

    watch = oversight.Watch(0)
    big_log = "\n".join(
        f"unique-action-{_alpha_tag(i)}" for i in range(oversight.MAX_SEEN + 500)
    )
    assert watch.observe({}, big_log, 10)
    assert len(watch.seen) == oversight.MAX_SEEN

    # Repeated line stays in LRU and does not count as progress
    assert watch.observe({}, "stuck step 1", 20)
    assert not watch.observe({}, "stuck step 2", 30)
    assert not watch.observe({}, "stuck step 99", 40)


# ── 13. db_migrate.py ─────────────────────────────────────────────────


def test_db_migrate_sqlite_path_and_lock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rel_db = SimpleNamespace(
        engine=SimpleNamespace(
            url=SimpleNamespace(drivername="sqlite", database="rel.db")
        )
    )
    assert db_migrate._sqlite_path(rel_db) == str(tmp_path / "rel.db")
    mem_db = SimpleNamespace(
        engine=SimpleNamespace(
            url=SimpleNamespace(drivername="sqlite", database=":memory:")
        )
    )
    assert db_migrate._sqlite_path(mem_db) is None

    with db_migrate._migration_lock(rel_db):
        assert (tmp_path / "rel.db.migrate.lock").exists()


# ── 14. harvest.py ────────────────────────────────────────────────────


def test_harvest_null_digest_dedup_coerce_repairs_and_tmp_cleanup(
    tmp_path, monkeypatch
):
    # Same null-digest error in both chain and trail must produce one error row
    messages = [
        (
            1,
            10,
            "qwen",
            json.dumps(
                [
                    {"tool": "run_code", "status": "error", "error": "boom"},
                    {
                        "tool": "web_search",
                        "status": "done",
                        "repaired": "trailing_comma",
                    },
                    {"tool": "web_fetch", "status": "done", "repaired": True},
                ]
            ),
        )
    ]
    events = [
        ("10@a", 10, 1, "assistant", json.dumps({"model": "qwen"})),
        (
            "10@a",
            10,
            1,
            "tool",
            json.dumps({"tool": "run_code", "status": "error", "error": "boom"}),
        ),
    ]
    summary = harvest.harvest(messages, events, {"10@a"}, str(tmp_path))
    assert len(summary["lanes"]["errors"]) == 1
    repairs = [r["repairs"] for r in summary["lanes"]["repaired"]]
    assert ["trailing_comma"] in repairs
    assert [] in repairs

    # _write_lane cleans up .tmp on write failure
    lane_path = str(tmp_path / "fail.jsonl")
    with pytest.raises(TypeError):
        harvest._write_lane(lane_path, [{"bad": object()}])
    assert not os.path.exists(lane_path + ".tmp")

    # _write_lane enforces 0o600 permissions
    ok_path = str(tmp_path / "ok.jsonl")
    harvest._write_lane(ok_path, [{"ok": 1}])
    assert stat.S_IMODE(os.stat(ok_path).st_mode) == 0o600


# ── 15. venv_prune.py & quality_report.py ─────────────────────────────


def test_venv_prune_and_quality_report_fixes(tmp_path, monkeypatch):
    dists = [
        SimpleNamespace(metadata=None),
        SimpleNamespace(metadata={"Name": "Flask"}),
        SimpleNamespace(metadata={"Name": "StrayPkg"}),
    ]
    monkeypatch.setattr(venv_prune.metadata, "distributions", lambda: dists)
    assert venv_prune.installed() == {"flask", "straypkg"}

    lock = tmp_path / "req.txt"
    lock.write_text("Flask==3.0.0\n", encoding="utf-8")
    recorded = []
    monkeypatch.setattr(
        venv_prune.subprocess, "call", lambda cmd: recorded.append(cmd) or 0
    )
    assert venv_prune.main([str(lock)]) == 0
    assert recorded and "--" in recorded[0]
    assert recorded[0][recorded[0].index("--") + 1 :] == ["straypkg"]

    # quality_report checks missing coverage even on 0-function file
    empty_py = tmp_path / "constants.py"
    empty_py.write_text("X = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing coverage"):
        quality_report.report([str(empty_py)], {})

    # dotted stem is preserved instead of replaced
    json_p, txt_p = quality_report._output_paths(Path("reports/v1.2"))
    assert json_p == Path("reports/v1.2.json")
    assert txt_p == Path("reports/v1.2.txt")


# ── 16. Battleship & research modules ─────────────────────────────────


def test_battleship_modes_fixes(monkeypatch):
    # Exhausted board returns None instead of IndexError
    full_state = battleship_modes.new_state()
    full_state["shots"] = list(range(100))
    assert battleship_modes.random_shot(full_state) is None
    assert battleship_modes.hunter_shot(full_state) is None

    # Transient error in _model_for does NOT poison cache
    battleship_modes._chat_models.clear()
    monkeypatch.delenv("MODEL_NAME_9", raising=False)
    with mock.patch("requests.get", side_effect=ConnectionError("down")):
        assert (
            battleship_modes._model_for("https://ep.test", "MODEL_NAME_9", {}, 1)
            == battleship_modes.LLM_DEFAULT_MODEL
        )
    assert "https://ep.test" not in battleship_modes._chat_models

    # default_chat handles content: None
    battleship_modes._chat_cooling.clear()
    env = {"MODEL_ENDPOINT_1": "https://ep.test", "MODEL_NAME_1": "m1"}
    resp = mock.MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"choices": [{"message": {"content": None}}]}
    with mock.patch.dict("os.environ", env, clear=True), mock.patch(
        "requests.post", return_value=resp
    ):
        assert battleship_modes.default_chat("hi") == ""

    # place_remaining raises ValueError on full board instead of infinite loop
    with pytest.raises(ValueError, match="no legal placement"):
        battleship_modes.place_remaining(["Blocked"] * 100, random.Random(0))

    # render_fleet handles unknown ship name cleanly
    board = [-1] * 100
    board[0] = "UnknownShip"
    png = base64.b64decode(battleship_modes.render_fleet(board))
    assert png.startswith(b"\x89PNG")


def test_battleship_arena_started_utc_is_wall_clock():
    with mock.patch.dict("os.environ", {"OPENCOMPLETION_CLASSIFIER": "off"}):
        res = battleship_arena.run(
            modes=["random", "hunter"], games_per_pair=1, seed=0, workers=2
        )
    year = int(res["config"]["started_utc"][:4])
    assert year >= 2024


def test_jev_hunter_guards():
    with pytest.raises(ValueError, match="no legal placement"):
        jev_hunter.place_ships(
            random.Random(0), ships={"Huge": 5, **{f"S{i}": 5 for i in range(25)}}
        )
    # Board with no ships of named kind still terminates cleanly when all cells fired
    assert jev_hunter.play([-1] * 100, random.Random(0), ships={"Carrier": 5}) == 100
    assert jev_hunter.benchmark(games=0) == {
        "games": 0,
        "mean": None,
        "median": None,
        "min": None,
        "max": None,
    }


def test_jev_playstyles_guards():
    import jev_playstyles

    with pytest.raises(ValueError, match="against itself"):
        jev_playstyles.versus("grid", "grid", "s", "a")
    with pytest.raises(ValueError, match="at least 1"):
        jev_playstyles.run(boards=0, variants=["grid"])

    # Omitting grid does not force grid into top & report() handles mean_diff=None
    with mock.patch.object(
        jev_playstyles,
        "choose",
        side_effect=lambda v, shots, hits, sunk, rem, rng: (
            jev_hunter.argmax_shot(
                jev_hunter.normalize(jev_hunter.density_grid(shots, hits, sunk, rem)),
                shots,
                rng,
            ),
            "grid",
            None,
        ),
    ):
        res = jev_playstyles.run(
            boards=1,
            seed=0,
            workers=1,
            variants=["fuse20", "fuse40"],
            versus_games=1,
            versus_top=1,
            progress=lambda *a: None,
        )
    assert "grid" not in res["versus_order"]
    assert len(res["versus_order"]) == 1
    assert res["summary"]["fuse20"]["vs_grid"]["mean_diff"] is None
    text = jev_playstyles.report(res)
    assert "fuse20" in text

    # Budget reservation enforces cap atomically
    with jev_playstyles._jev_lock:
        jev_playstyles._jev_calls["n"] = 0
    results = []

    def worker():
        results.append(jev_playstyles._reserve_jev(3, 1))

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(results) == 3
    assert jev_playstyles._jev_used() == 3


def test_guarded_ai_guards_and_forwarding():
    import guarded_ai

    # Empty section skipped in get_next_section_and_step
    activity = {
        "sections": [
            {"section_id": "s1", "steps": [{"step_id": "a"}]},
            {"section_id": "s2", "steps": []},
            {"section_id": "s3", "steps": [{"step_id": "b"}]},
        ]
    }
    assert guarded_ai.get_next_section_and_step(activity, "s1", "a") == ("s3", "b")

    # tokens_for_ai=None and client=None handled cleanly
    msgs = guarded_ai._categorize_messages("Q?", "A", ["yes", "no"], None)
    assert msgs[0]["role"] == "system"
    with mock.patch.object(
        guarded_ai, "get_openai_client_and_model", return_value=(None, "MODEL_9")
    ):
        assert "no client configured" in guarded_ai.categorize_response(
            "Q?", "A", ["yes"], None, model="MODEL_9"
        )
        assert "no client configured" in guarded_ai.generate_ai_feedback(
            "yes", "Q?", "A", None, {}, model="MODEL_9"
        )

    # content=None from completion does not raise AttributeError
    fake_client = mock.MagicMock()
    fake_comp = mock.MagicMock()
    fake_comp.choices[0].message.content = None
    fake_client.chat.completions.create.return_value = fake_comp
    with mock.patch.object(
        guarded_ai, "get_openai_client_and_model", return_value=(fake_client, "m")
    ):
        assert guarded_ai.generate_ai_feedback("yes", "Q?", "A", None, {}) == ""

    # TerminalIO.feedback forwards json_new_metadata
    io_term = guarded_ai.TerminalIO()
    captured = {}

    def fake_provide(*args, **kwargs):
        captured["kwargs"] = kwargs
        return "ok"

    with mock.patch.object(guarded_ai, "provide_feedback", side_effect=fake_provide):
        io_term.feedback(
            {"ai_feedback": {}},
            "yes",
            "Q?",
            "tok",
            "ans",
            "English",
            "User",
            json.dumps({"a": 1}),
            json.dumps({"b": 2}),
            "MODEL_1",
        )
    assert captured["kwargs"]["new_metadata"] == {"b": 2}
