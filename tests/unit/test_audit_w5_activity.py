"""Regression tests for Worker w5 (activity engine, grading, gallery,
validator, classifier, guarded_ai, and activity.py audit fixes)."""

import base64
import io
import json
import os
import sys
import tempfile
import threading
import unittest.mock as mock
from pathlib import Path

import pytest
import yaml
from flask import Flask

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "research"))

import activity  # noqa: E402
import activity_engine  # noqa: E402
import activity_gallery  # noqa: E402
import activity_grading  # noqa: E402
import activity_walk  # noqa: E402
import chain  # noqa: E402
import classifier  # noqa: E402
import guarded_ai  # noqa: E402
from activity_yaml_validator import ActivityYAMLValidator  # noqa: E402
from models import ActivityState, Attachment, Message, Room, RoomEvent, db  # noqa: E402


class _FakeIO(activity_engine.ActivityIO):
    def __init__(self, *verdicts):
        self.verdicts = list(verdicts)
        self.said = []
        self.notices = []
        self.saved = 0
        self.completed = False

    def say(self, content, username="System", shown_as=None):
        self.said.append((username, content))

    def notice(self, content, pause=None):
        self.notices.append(content)

    def save(self, state, gone_ok=False):
        self.saved += 1

    def categorize(self, question, response, buckets, tokens_for_ai, model):
        return self.verdicts.pop(0)

    def feedback(self, *args):
        return "ok"

    def run_script(self, metadata, script):
        env = {
            "__builtins__": __builtins__,
            "metadata": metadata,
            "script_result": None,
        }
        exec(script, env, env)
        return env["script_result"]

    def complete(self, state, username, feedback_model):
        state.completed = self.completed = True


def _validate_yaml(tmp_path, content):
    path = tmp_path / "test_activity.yaml"
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_text(yaml.safe_dump(content, sort_keys=False), encoding="utf-8")
    return ActivityYAMLValidator().validate_file(str(path))


@pytest.fixture
def mini_db_env(monkeypatch):
    """Isolated in-memory Flask+SQLAlchemy app wired into activity.py."""
    flask_app = Flask(__name__)
    flask_app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    flask_app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(flask_app)

    emitted = []

    class FakeSocketIO:
        def emit(self, event, data, room=None):
            emitted.append((event, data, room))

        def sleep(self, _seconds):
            pass

    fake_sio = FakeSocketIO()

    with flask_app.app_context():
        db.create_all()
        room = Room(name="audit-room", title="Audit")
        db.session.add(room)
        db.session.commit()

        monkeypatch.setattr(activity, "app", flask_app)
        monkeypatch.setattr(activity, "db", db)
        monkeypatch.setattr(activity, "socketio", fake_sio)
        monkeypatch.setattr(
            activity,
            "get_room",
            lambda name: Room.query.filter_by(name=name).first(),
        )
        monkeypatch.setattr(activity, "SYSTEM_USERS", {"System"})
        yield flask_app, room, emitted
        db.session.remove()
        db.drop_all()


# ── H21: content-only step cycle protection ──────────────────────────


def test_h21_show_until_question_breaks_content_only_cycle():
    content = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "a",
                        "title": "A",
                        "content_blocks": ["Step A"],
                        "next_section_and_step": "s:b",
                    },
                    {
                        "step_id": "b",
                        "title": "B",
                        "content_blocks": ["Step B"],
                        "next_section_and_step": "s:a",
                    },
                ],
            }
        ]
    }
    state = activity_engine.MemoryState("s", "a")
    io_obj = _FakeIO()
    activity_engine.show_until_question(content, state, io_obj, "ada")
    assert [text for _, text in io_obj.said] == ["Step A", "Step B"]
    assert any("loop" in n.lower() for n in io_obj.notices)
    assert not io_obj.completed


def test_h21_validator_detects_content_only_cycles_and_allows_question_loops(tmp_path):
    # Direct 2-step content-only cycle
    cyclic = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "a",
                        "title": "A",
                        "content_blocks": ["A"],
                        "next_section_and_step": "s:b",
                    },
                    {
                        "step_id": "b",
                        "title": "B",
                        "content_blocks": ["B"],
                        "next_section_and_step": "s:a",
                    },
                ],
            }
        ]
    }
    ok, errors, _ = _validate_yaml(tmp_path, cyclic)
    assert not ok
    assert any("Content-only step cycle detected" in e for e in errors)

    # Fall-through cycle (a -> b sequentially, b -> a explicitly)
    fallthrough_cyclic = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {"step_id": "a", "title": "A", "content_blocks": ["A"]},
                    {
                        "step_id": "b",
                        "title": "B",
                        "content_blocks": ["B"],
                        "next_section_and_step": "s:a",
                    },
                ],
            }
        ]
    }
    ok, errors, _ = _validate_yaml(tmp_path, fallthrough_cyclic)
    assert not ok
    assert any("Content-only step cycle detected" in e for e in errors)

    # Valid loop passing through a question step
    valid_loop = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "ask",
                        "title": "Ask",
                        "question": "Continue?",
                        "buckets": ["again", "done"],
                        "transitions": {
                            "again": {"next_section_and_step": "s:hub"},
                            "done": {"next_section_and_step": "s:end"},
                        },
                    },
                    {
                        "step_id": "hub",
                        "title": "Hub",
                        "content_blocks": ["Back to ask"],
                        "next_section_and_step": "s:ask",
                    },
                    {"step_id": "end", "title": "End", "content_blocks": ["Bye"]},
                ],
            }
        ]
    }
    ok, errors, _ = _validate_yaml(tmp_path, valid_loop)
    assert ok, errors


# ── H22: strict multiple-choice chosen_ids ───────────────────────────

MC_STEP = {
    "step_id": "pick",
    "title": "Pick",
    "question_type": "multiple_choice",
    "question": "Which gas do plants take in?",
    "choices": [
        {"id": "a", "text": "Carbon dioxide"},
        {"id": "b", "text": "Oxygen"},
        {"id": "c", "text": "Water vapour"},
    ],
    "answer": "a",
    "transitions": {
        "correct": {"next_section_and_step": "s:end"},
        "incorrect": {},
    },
}


@pytest.mark.parametrize(
    "prose",
    [
        "not a",
        "I don't have a clue",
        "give me a hint",
        "is it a?",
        "a is wrong",
        "option a, not b",
        "maybe a",
        "definitely not a",
    ],
)
def test_h22_chosen_ids_rejects_prose_and_negations(prose):
    assert activity_grading.chosen_ids(MC_STEP, prose) == set()
    assert activity_grading.grade_choice(MC_STEP, prose) == "incorrect"


@pytest.mark.parametrize(
    "answer, expected",
    [
        ("a", {"a"}),
        ("A", {"a"}),
        ("b)", {"b"}),
        ("(a)", {"a"}),
        ("**a**", {"a"}),
        ("option b", {"b"}),
        ("Choice A", {"a"}),
        ("answer: c", {"c"}),
        ("a, c", {"a", "c"}),
        ("a and c", {"a", "c"}),
        ("options a and c", {"a", "c"}),
        ("a & c", {"a", "c"}),
        ("Carbon dioxide", {"a"}),
        ("Carbon dioxide.", {"a"}),
        ("Carbon dioxide, Water vapour", {"a", "c"}),
        ("Carbon dioxide and Water vapour", {"a", "c"}),
    ],
)
def test_h22_chosen_ids_preserves_legitimate_formats(answer, expected):
    assert activity_grading.chosen_ids(MC_STEP, answer) == expected


# ── H23: custom mc_incorrect & fallback wrong bucket stay on step ────


@pytest.mark.parametrize(
    "buckets, extra, wrong_bucket",
    [
        (
            ["spot_on", "nope"],
            {"mc_correct": "spot_on", "mc_incorrect": "nope"},
            "nope",
        ),
        (["right", "wrong"], {}, "wrong"),
    ],
)
def test_h23_custom_mc_wrong_bucket_stays_retries_and_hints(
    buckets, extra, wrong_bucket
):
    step = {
        **MC_STEP,
        "buckets": buckets,
        **extra,
        "hints": [{"attempt": 1, "text": "Think about photosynthesis."}],
        "transitions": {
            buckets[0]: {"next_section_and_step": "s:end"},
            wrong_bucket: {"content_blocks": ["Try again."]},
        },
    }
    content = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    step,
                    {"step_id": "end", "title": "End", "content_blocks": ["Done"]},
                ],
            }
        ]
    }
    state = activity_engine.MemoryState("s", "pick", max_attempts=2)
    io_obj = _FakeIO()
    activity_engine.show_until_question(content, state, io_obj, "ada")

    # 1st wrong answer stays, increments attempts, shows hint
    activity_engine.answer(content, state, "b", "ada", io_obj)
    assert state.step_id == "pick"
    assert state.attempts == 1
    assert ("System (Hint)", "Think about photosynthesis.") in io_obj.said
    assert not io_obj.completed

    # 2nd wrong answer exhausts max_attempts and advances to end
    activity_engine.answer(content, state, "b", "ada", io_obj)
    assert io_obj.completed


# ── H24: clarifying bucket aliases stay on step ──────────────────────


@pytest.mark.parametrize("alias", ["clarifying", "asking_clarifying_question"])
def test_h24_clarifying_bucket_aliases_stay_on_step(alias):
    content = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "q1",
                        "title": "Q1",
                        "question": "What is 2+2?",
                        "buckets": ["correct", alias],
                        "transitions": {
                            "correct": {"next_section_and_step": "s:end"},
                            alias: {
                                "counts_as_attempt": False,
                                "content_blocks": ["Clarification."],
                            },
                        },
                    },
                    {"step_id": "end", "title": "End", "content_blocks": ["Done"]},
                ],
            }
        ]
    }
    state = activity_engine.MemoryState("s", "q1")
    io_obj = _FakeIO(alias)
    activity_engine.answer(content, state, "what does + mean?", "ada", io_obj)
    assert state.step_id == "q1"
    assert state.attempts == 0
    assert not io_obj.completed


# ── H25: unresolved conditional next_section_and_step on stay bucket ─


def test_h25_unresolved_conditional_nav_on_stay_bucket_stays():
    content = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "q1",
                        "title": "Q1",
                        "question": "Attack?",
                        "buckets": ["correct", "incorrect"],
                        "transitions": {
                            "correct": {"next_section_and_step": "s:win"},
                            "incorrect": {
                                "metadata_add": {"hp": "n-1"},
                                "next_section_and_step": [
                                    {"if": {"hp_lte": 0}, "goto": "s:lose"}
                                ],
                            },
                        },
                    },
                    {"step_id": "win", "title": "Win", "content_blocks": ["You win"]},
                    {
                        "step_id": "lose",
                        "title": "Lose",
                        "content_blocks": ["Game over"],
                    },
                ],
            }
        ]
    }
    state = activity_engine.MemoryState("s", "q1", max_attempts=5, metadata={"hp": 2})
    io_obj = _FakeIO("incorrect", "incorrect")

    # hp becomes 1 -> condition unresolved -> MUST stay on q1 (not advance to win!)
    activity_engine.answer(content, state, "miss", "ada", io_obj)
    assert state.step_id == "q1"
    assert state.attempts == 1
    assert not io_obj.completed

    # hp becomes 0 -> condition resolves to s:lose
    activity_engine.answer(content, state, "miss", "ada", io_obj)
    assert ("System", "Game over") in io_obj.said
    assert ("System", "You win") not in io_obj.said
    assert io_obj.completed


# ── H26: unrecognized category + triggered random_bucket ─────────────


def test_h26_unrecognized_category_plus_random_bucket_does_not_advance():
    content = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "q1",
                        "title": "Q1",
                        "question": "Move?",
                        "buckets": ["correct", "monster"],
                        "random_buckets": {"monster": {"probability": 1.0}},
                        "transitions": {
                            "correct": {"next_section_and_step": "s:end"},
                            "monster": {
                                "metadata_add": {"ambushed": True},
                                "content_blocks": ["A monster appears!"],
                            },
                        },
                    },
                    {"step_id": "end", "title": "End", "content_blocks": ["Done"]},
                ],
            }
        ]
    }
    state = activity_engine.MemoryState("s", "q1")
    io_obj = _FakeIO(activity.MODEL_FAILED)
    activity_engine.answer(content, state, "north", "ada", io_obj)
    assert state.step_id == "q1"
    assert not io_obj.completed
    assert "ambushed" not in state.dict_metadata
    assert any("Unrecognized category" in n for n in io_obj.notices)


# ── H27: keep_inline_images savepoint isolation ──────────────────────


def test_h27_keep_inline_images_preserves_uncommitted_state(mini_db_env, monkeypatch):
    _, room, _ = mini_db_env
    st = ActivityState(
        room_id=room.id,
        section_id="s1",
        step_id="q1",
        max_attempts=3,
        s3_file_path="research/x.yaml",
    )
    db.session.add(st)
    db.session.commit()

    # Uncommitted metadata mutation followed by a failing inline image conversion
    st.add_metadata("unsaved_flag", "preserved")

    import blob_store

    raw_img = '<img alt="Plot" src="data:image/png;base64,AAAA">'
    with mock.patch.object(
        blob_store, "inline_images_to_attachments", side_effect=OSError("disk full")
    ):
        activity.RoomIO(room, room.name).say(raw_img)

    db.session.expire_all()
    reloaded = db.session.get(ActivityState, st.id)
    assert reloaded.dict_metadata["unsaved_flag"] == "preserved"

    # Real inline image conversion also works inside the savepoint
    reloaded.add_metadata("second_flag", True)
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()
    real_img = f'<img alt="Plot" src="data:image/png;base64,{png}">'
    activity.RoomIO(room, room.name).say(real_img)

    db.session.expire_all()
    reloaded2 = db.session.get(ActivityState, st.id)
    assert reloaded2.dict_metadata == {"unsaved_flag": "preserved", "second_flag": True}
    assert Attachment.query.filter_by(room_id=room.id).count() == 1


# ── M27: activity messages chained into RoomEvent ────────────────────


def test_m27_activity_messages_are_chained(mini_db_env, monkeypatch):
    _, room, _ = mini_db_env
    st = ActivityState(
        room_id=room.id,
        section_id="s1",
        step_id="q1",
        max_attempts=3,
        s3_file_path="research/x.yaml",
    )
    st.add_metadata("score", 7)
    db.session.add(st)
    db.session.commit()

    activity.RoomIO(room, room.name).say("Hello learner!")
    activity.display_activity_metadata(room.name, "ada")

    monkeypatch.setattr(activity, "get_activity_content", lambda _p: {"sections": []})
    monkeypatch.setattr(activity, "generate_grading", lambda *a, **k: "Grade: A")
    activity.display_activity_info(room.name, "ada")

    msgs = Message.query.filter_by(room_id=room.id).order_by(Message.id).all()
    assert len(msgs) == 3
    events = RoomEvent.query.filter_by(room_id=room.id).order_by(RoomEvent.seq).all()
    assert [e.message_id for e in events] == [m.id for m in msgs]
    report = chain.verify(chain.chain_of(room))
    assert report["ok"], report
    ev = chain.evidence(room)
    assert set(ev["messages"].keys()) == {m.id for m in msgs}


# ── M30: start_activity error handling, orphan cleanup, accurate status


def test_m30_start_activity_error_cleans_orphan_and_notifies(mini_db_env, monkeypatch):
    _, room, emitted = mini_db_env
    bad_activity = {
        "sections": [
            {
                "section_id": "s1",
                "title": "S1",
                "steps": [
                    {"step_id": "q1", "title": "Q1", "question": "Hi?"},
                ],
            }
        ]
    }
    monkeypatch.setattr(activity, "get_activity_content", lambda _p: bad_activity)
    monkeypatch.setattr(
        activity,
        "loop_through_steps_until_question",
        mock.Mock(side_effect=RuntimeError("boom")),
    )

    activity.start_activity(room.name, "research/x.yaml", "ada")
    assert ActivityState.query.filter_by(room_id=room.id).first() is None
    assert any(
        ev == "chat_message" and "Could not start" in data.get("content", "")
        for ev, data, _ in emitted
    )
    assert emitted[-1][0] == "activity_status"
    assert emitted[-1][1] == {"active": False}


def test_m30_start_activity_emits_current_step_and_not_stale_active_on_complete(
    mini_db_env, monkeypatch
):
    _, room, emitted = mini_db_env
    # Case 1: intro content step advances to q1 before pausing
    with_intro = {
        "sections": [
            {
                "section_id": "s1",
                "title": "S1",
                "steps": [
                    {"step_id": "intro", "title": "Intro", "content_blocks": ["Hi"]},
                    {"step_id": "q1", "title": "Q1", "question": "Ready?"},
                ],
            }
        ]
    }
    monkeypatch.setattr(activity, "get_activity_content", lambda _p: with_intro)
    activity.start_activity(room.name, "research/x.yaml", "ada")
    status_events = [d for ev, d, _ in emitted if ev == "activity_status"]
    assert status_events[-1]["active"] is True
    assert status_events[-1]["step_id"] == "q1"

    # Reset state & events for Case 2: content-only activity completes immediately
    ActivityState.query.filter_by(room_id=room.id).delete()
    db.session.commit()
    emitted.clear()

    content_only = {
        "sections": [
            {
                "section_id": "s1",
                "title": "S1",
                "steps": [
                    {"step_id": "only", "title": "Only", "content_blocks": ["Bye"]}
                ],
            }
        ]
    }
    monkeypatch.setattr(activity, "get_activity_content", lambda _p: content_only)
    monkeypatch.setattr(activity, "generate_grading", lambda *a, **k: "Done")
    activity.start_activity(room.name, "research/only.yaml", "ada")
    status_events = [d for ev, d, _ in emitted if ev == "activity_status"]
    assert status_events == [{"active": False}]


# ── M31: tmp metadata cleaned up on mid-turn exceptions ──────────────


def test_m31_tmp_metadata_dropped_on_mid_turn_exception():
    content = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "q1",
                        "title": "Q1",
                        "question": "Go?",
                        "buckets": ["go"],
                        "post_script": "script_result = {'ok': True}",
                        "transitions": {
                            "go": {
                                "metadata_tmp_add": {"ephemeral": "secret"},
                                "run_post_script": True,
                                "ai_feedback": {"tokens_for_ai": "Say hi"},
                            }
                        },
                    },
                    {"step_id": "end", "title": "End", "content_blocks": ["End"]},
                ],
            }
        ]
    }
    state = activity_engine.MemoryState("s", "q1", metadata={"keep": 1})
    io_obj = _FakeIO("go")
    io_obj.feedback = mock.Mock(side_effect=RuntimeError("feedback exploded"))

    with pytest.raises(RuntimeError, match="feedback exploded"):
        activity_engine.answer(content, state, "hi", "ada", io_obj)

    assert "ephemeral" not in state.dict_metadata
    assert "processing_script_result" not in state.dict_metadata
    assert state.dict_metadata["keep"] == 1


# ── M32: guarded_ai synced with activity.py ──────────────────────────


def test_m32_guarded_ai_categorize_analysis_bucket_and_failover():
    mock_client = mock.MagicMock()
    mock_completion = mock.MagicMock()
    mock_completion.choices[0].message.content = (
        "ANALYSIS: The learner answered partially.\nBUCKET: Partial Understanding."
    )
    mock_client.chat.completions.create.return_value = mock_completion

    with mock.patch.object(
        guarded_ai.classifier, "available", return_value=True
    ), mock.patch.object(
        guarded_ai.classifier,
        "categorize",
        side_effect=RuntimeError("unexpected bridge crash"),
    ), mock.patch.object(
        guarded_ai,
        "get_openai_client_and_model",
        return_value=(mock_client, "test-model"),
    ):
        got = guarded_ai.categorize_response(
            "What is 2+2?",
            "almost 4",
            ["correct", "partial_understanding", "incorrect"],
            "Respond with ANALYSIS: and BUCKET:",
        )
    assert got == "partial_understanding"
    call_kw = mock_client.chat.completions.create.call_args.kwargs
    assert call_kw["max_tokens"] == 150


def test_m32_guarded_ai_provide_feedback_prompts_honors_skip_condition():
    with mock.patch.object(
        guarded_ai, "generate_ai_feedback", return_value="Generated"
    ) as gen:
        msgs = guarded_ai.provide_feedback_prompts(
            {},
            "correct",
            "Q?",
            [
                {
                    "name": "sunk",
                    "tokens_for_ai": "Report sunk ship",
                    "metadata_filter": ["ship_sunk"],
                    "skip_condition": "all_false",
                },
                {
                    "name": "summary",
                    "tokens_for_ai": "Summarize",
                    "metadata_filter": ["score"],
                    "skip_condition": "all_null",
                },
            ],
            "A5",
            "English",
            {"ship_sunk": False, "score": 10},
        )
    assert msgs == [{"name": "summary", "content": "Generated"}]
    assert gen.call_count == 1


# ── M33: post_script, run_post_script, weighted/random kinds ─────────


def test_m33_post_script_and_random_features_supported(tmp_path):
    # Validator validates post_script syntax and run_post_script bool
    bad_post = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "q1",
                        "title": "Q1",
                        "question": "Go?",
                        "post_script": "def broken(:\n  pass",
                        "buckets": ["go"],
                        "transitions": {
                            "go": {
                                "run_post_script": "yes",
                                "next_section_and_step": "s:end",
                            }
                        },
                    },
                    {"step_id": "end", "title": "End", "content_blocks": ["Bye"]},
                ],
            }
        ]
    }
    ok, errors, _ = _validate_yaml(tmp_path, bad_post)
    assert not ok
    assert any("Python syntax error" in e for e in errors)
    assert any("'run_post_script' must be boolean" in e for e in errors)

    # Gallery derive_kind recognizes post_script, random_buckets, weighted random
    def one_step(step):
        return {"sections": [{"section_id": "s", "title": "S", "steps": [step]}]}

    assert activity_gallery.derive_kind(one_step({"post_script": "x = 1"})) == "game"
    assert (
        activity_gallery.derive_kind(
            one_step({"random_buckets": {"evt": {"probability": 0.5}}})
        )
        == "game"
    )
    assert (
        activity_gallery.derive_kind(
            one_step(
                {
                    "transitions": {
                        "a": {"metadata_weighted_random": {"loot": {"gold": 1}}}
                    }
                }
            )
        )
        == "game"
    )
    assert (
        activity_gallery.derive_kind(
            one_step(
                {
                    "transitions": {
                        "a": {"metadata_tmp_weighted_random": {"loot": {"gold": 1}}}
                    }
                }
            )
        )
        == "game"
    )

    # activity_walk reads metadata names & literals from post_script
    offered = activity_walk.offered_answers(
        {"post_script": "if metadata['code'] == 'sesame': pass"}, {"code": "9999"}
    )
    assert "9999" in offered and "sesame" in offered


# ── M34: validator resilience & multiline else comments ──────────────


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "- just\n- a\n- list\n",
        "42\n",
        "sections: not_a_list\n",
        "sections:\n  - not_a_dict\n",
        "sections:\n  - section_id: s\n    title: S\n    steps: not_a_list\n",
        "sections:\n  - section_id: s\n    title: S\n    steps:\n      - not_a_dict\n",
        "sections:\n  - section_id: s\n    title: S\n    steps:\n      - step_id: a\n        title: A\n        content_blocks: ['hi']\n        next_section_and_step: 123\n        transitions: not_a_dict\n",
        "sections:\n  - section_id: s\n    title: S\n    steps:\n      - step_id: a\n        title: A\n        question: Q?\n        buckets: [ok]\n        transitions:\n          ok: null\n",
    ],
)
def test_m34_validator_never_crashes_on_malformed_yaml(tmp_path, raw):
    ok, errors, _ = _validate_yaml(tmp_path, raw)
    assert not ok
    assert not any("Unexpected error" in e for e in errors), errors


def test_m34_validator_allows_multiline_comments_in_else_block(tmp_path):
    doc = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "q1",
                        "title": "Q1",
                        "question": "Go?",
                        "processing_script": (
                            "if True:\n"
                            "    x = 1\n"
                            "else:\n"
                            "    # comment line 1\n"
                            "    # comment line 2\n"
                            "    x = 2\n"
                        ),
                        "buckets": ["go"],
                        "transitions": {"go": {"next_section_and_step": "s:end"}},
                    },
                    {"step_id": "end", "title": "End", "content_blocks": ["Bye"]},
                ],
            }
        ]
    }
    ok, errors, _ = _validate_yaml(tmp_path, doc)
    assert ok, errors


# ── M35: gallery .yaml-only & conditional dict content_blocks ────────


def test_m35_gallery_ignores_yml_and_handles_dict_content_blocks(tmp_path):
    (tmp_path / "good.yaml").write_text("sections: []\n")
    (tmp_path / "ignored.yml").write_text("sections: []\n")
    paths = activity_gallery.local_paths(str(tmp_path))
    assert paths == [f"{tmp_path}/good.yaml"]

    content = {
        "sections": [
            {
                "section_id": "s",
                "title": "S",
                "steps": [
                    {
                        "step_id": "a",
                        "title": "A",
                        "content_blocks": [
                            {"text": "Secret VIP text.", "show_if": {"vip": True}},
                            {"text": "Plain unconditional intro."},
                        ],
                    }
                ],
            }
        ]
    }
    card = activity_gallery.card("research/activity1-demo.yaml", content)
    assert card["description"] == "Plain unconditional intro."
    assert "show_if" not in card["description"]
    assert "Secret VIP" not in card["description"]


# ── L1: evict uncontended locks from activity._turns ─────────────────


def test_l1_turns_locks_evicted_after_completion_and_error():
    activity._turns.clear()
    activity._turns_refs.clear()

    @activity.one_turn_a_room
    def ok_turn(room_name):
        assert room_name in activity._turns
        return "done"

    @activity.one_turn_a_room
    def bad_turn(room_name):
        raise ValueError("fail")

    assert ok_turn("room-a") == "done"
    assert "room-a" not in activity._turns
    assert "room-a" not in activity._turns_refs

    with pytest.raises(ValueError, match="fail"):
        bad_turn("room-b")
    assert "room-b" not in activity._turns
    assert "room-b" not in activity._turns_refs

    # Contended turns share the same lock and evict once both finish
    entered = threading.Event()
    release = threading.Event()
    seen_locks = []

    @activity.one_turn_a_room
    def slow_turn(room_name, wait):
        seen_locks.append(activity._turns.get(room_name))
        if wait:
            entered.set()
            release.wait(5)

    t1 = threading.Thread(target=slow_turn, args=("room-c", True))
    t2 = threading.Thread(target=slow_turn, args=("room-c", False))
    t1.start()
    assert entered.wait(5)
    t2.start()
    release.set()
    t1.join(5)
    t2.join(5)
    assert len(seen_locks) == 2 and seen_locks[0] is seen_locks[1]
    assert "room-c" not in activity._turns
    assert "room-c" not in activity._turns_refs


# ── L13: realpath + commonpath symlink defense ───────────────────────


def test_l13_get_activity_content_blocks_symlink_escape(tmp_path):
    outside = tmp_path / "secret.yaml"
    outside.write_text("sections: []\n", encoding="utf-8")
    research_dir = ROOT / "research"
    with tempfile.TemporaryDirectory(dir=research_dir) as sub:
        link_path = Path(sub) / "escape.yaml"
        os.symlink(outside, link_path)
        rel = os.path.relpath(link_path, ROOT)
        with pytest.raises(ValueError, match="Path traversal"):
            activity.get_activity_content(rel)


# ── L14: classifier env threading, payload validation, lazy chat model


class _FakeResp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_l14_classifier_threads_env_and_validates_payloads(monkeypatch):
    classifier._reset_cooling()
    custom_env = {
        "MODEL_CLASSIFIER_ENDPOINT_0": "https://custom.example.com",
        "MODEL_CLASSIFIER_API_KEY_0": "custom_secret_token",
        "OPENCOMPLETION_CLASSIFIER_COOLDOWN_S": "0",
    }

    seen_headers = []

    def fake_urlopen(req, timeout=None):
        seen_headers.append(req.get_header("Authorization"))
        return _FakeResp(
            json.dumps(
                {
                    "model": "m1",
                    "answers": {
                        "answer": {
                            "type": "choice",
                            "choice": "yes",
                            "probabilities": {"yes": 0.9, "no": 0.1},
                        }
                    },
                }
            ).encode()
        )

    monkeypatch.delenv("MODEL_CLASSIFIER_API_KEY_0", raising=False)
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    d = classifier.choose("state", ["yes", "no"], env=custom_env)
    assert d["value"] == "yes"
    assert seen_headers == ["Bearer custom_secret_token"]

    # Cooldown=0 from custom_env means failed instance is NOT left cooling
    monkeypatch.setattr(
        "urllib.request.urlopen", mock.Mock(side_effect=TimeoutError("boom"))
    )
    with pytest.raises(classifier.ClassifierError):
        classifier.choose("state", ["yes", "no"], env=custom_env)
    assert not classifier._is_cooling("custom")

    # Malformed payloads raise ClassifierError, never AttributeError/TypeError/ValueError
    bad_payloads = [
        b"not json",
        b"[]",
        json.dumps({"answers": {"answer": "not_a_dict"}}).encode(),
        json.dumps({"answers": {"answer": {"probabilities": "not_a_dict"}}}).encode(),
        json.dumps(
            {"answers": {"answer": {"probabilities": {"yes": "nan_str"}}}}
        ).encode(),
    ]
    for raw in bad_payloads:
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda req, timeout=None, r=raw: _FakeResp(r)
        )
        with pytest.raises(classifier.ClassifierError):
            classifier.choose("state", ["yes", "no"], env=custom_env)

    # yes_no & score bad payloads raise ClassifierError
    for raw in (
        json.dumps({"answers": {"answer": "bad"}}).encode(),
        json.dumps({"answers": {"answer": {"noul": "not_a_number"}}}).encode(),
    ):
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda req, timeout=None, r=raw: _FakeResp(r)
        )
        with pytest.raises(classifier.ClassifierError):
            classifier.yes_no("state", "inst", env=custom_env)

    for raw in (
        json.dumps({"answers": {"answer": "bad"}}).encode(),
        json.dumps({"answers": {"answer": {"score": "not_a_number"}}}).encode(),
        json.dumps(
            {"answers": {"answer": {"score": 1, "probabilities": ["bad"]}}}
        ).encode(),
        json.dumps(
            {"answers": {"answer": {"score": 1, "probabilities": {"1": "bad"}}}}
        ).encode(),
    ):
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda req, timeout=None, r=raw: _FakeResp(r)
        )
        with pytest.raises(classifier.ClassifierError):
            classifier.score("state", ["low", "high"], env=custom_env)

    # list_models catches bad JSON & wrong types cleanly
    for raw in (b"not json", b"[]", json.dumps({"models": "not_a_list"}).encode()):
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda req, timeout=None, r=raw: _FakeResp(r)
        )
        got = classifier.list_models(env=custom_env)
        assert isinstance(got["custom"], str)


def test_l14_activity_categorize_does_not_resolve_chat_model_on_classifier_hit(
    monkeypatch,
):
    get_client = mock.Mock(side_effect=RuntimeError("chat model must not be resolved"))
    monkeypatch.setattr(activity, "get_openai_client_and_model", get_client)
    monkeypatch.setattr(activity._classifier, "available", lambda: True)
    monkeypatch.setattr(
        activity._classifier,
        "categorize",
        lambda *a, **k: {
            "value": "correct",
            "p": 0.95,
            "dist": {"correct": 0.95},
            "confidence": 0.95,
            "instance": "typesafe",
            "model": "jev-latest",
        },
    )

    assert (
        activity.categorize_response("Q", "A", ["correct", "incorrect"], "Grade")
        == "correct"
    )
    get_client.assert_not_called()

    # And when classifier is off & get_openai_client_and_model fails, returns MODEL_FAILED
    monkeypatch.setattr(activity._classifier, "available", lambda: False)
    assert (
        activity.categorize_response("Q", "A", ["correct", "incorrect"], "Grade")
        == activity.MODEL_FAILED
    )
