"""Unit tests for periodic background /v1/models polling in app.py."""

import time
from types import SimpleNamespace

import gevent
import pytest

import app as app_module

A, B = "http://a.test/v1", "http://b.test/v1"


def make_dynamic_client(url, state):
    """Build a fake OpenAI client backed by mutable `state`."""

    def list_models():
        state["calls"] += 1
        if state.get("error") is not None:
            raise state["error"]
        return SimpleNamespace(data=[SimpleNamespace(id=m) for m in state["models"]])

    client = SimpleNamespace(
        base_url=url + "/",
        models=SimpleNamespace(list=list_models),
    )
    client.with_options = lambda **kw: client
    return client


def wait_until(predicate, timeout=2.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        gevent.sleep(step)
    return predicate()


@pytest.fixture
def isolated_model_map(monkeypatch):
    """Isolate model-map globals and always stop any poller started by a test."""
    monkeypatch.setattr(app_module, "MODEL_CLIENT_MAP", {})
    monkeypatch.setattr(app_module, "MODEL_ENDPOINTS", {})
    monkeypatch.setattr(app_module, "_endpoint_models", {})
    monkeypatch.setattr(app_module, "_endpoint_health", {})
    monkeypatch.setattr(app_module, "SYSTEM_USERS", ["system"])
    monkeypatch.setattr(app_module, "_model_map_refreshed_at", 0.0)
    monkeypatch.setattr(app_module, "_model_map_refresh", None)
    monkeypatch.setattr(app_module, "_model_map_poller", None)
    monkeypatch.setattr(app_module, "_model_map_poller_stop", None)
    try:
        yield
    finally:
        app_module.stop_model_map_poller()


def configure_endpoints(monkeypatch, clients):
    monkeypatch.setattr(
        app_module,
        "ENDPOINTS",
        [{"base_url": url, "api_key": "k"} for url in clients],
    )
    monkeypatch.setattr(
        app_module, "get_client_for_endpoint", lambda url, key: clients[url]
    )


def test_poller_adds_new_models(isolated_model_map, monkeypatch):
    state_a = {"models": ["model-a"], "error": None, "calls": 0}
    configure_endpoints(monkeypatch, {A: make_dynamic_client(A, state_a)})
    app_module.initialize_model_map()
    assert sorted(app_module.MODEL_CLIENT_MAP) == ["model-a"]

    poller = app_module.start_model_map_poller(interval=0.02)
    assert poller is not None

    state_a["models"] = ["model-a", "model-b"]
    assert wait_until(lambda: "model-b" in app_module.MODEL_CLIENT_MAP)
    assert sorted(app_module.MODEL_CLIENT_MAP) == ["model-a", "model-b"]
    assert "model-b" in app_module.MODEL_ENDPOINTS
    assert "model-b" in app_module.SYSTEM_USERS


def test_poller_removes_deleted_models(isolated_model_map, monkeypatch):
    state_a = {"models": ["model-a", "model-b"], "error": None, "calls": 0}
    configure_endpoints(monkeypatch, {A: make_dynamic_client(A, state_a)})
    app_module.initialize_model_map()
    assert sorted(app_module.MODEL_CLIENT_MAP) == ["model-a", "model-b"]

    app_module.start_model_map_poller(interval=0.02)

    state_a["models"] = ["model-a"]
    assert wait_until(lambda: "model-b" not in app_module.MODEL_CLIENT_MAP)
    assert sorted(app_module.MODEL_CLIENT_MAP) == ["model-a"]
    assert "model-b" not in app_module.MODEL_ENDPOINTS
    # Removed models stay in SYSTEM_USERS so historical messages keep assistant role.
    assert "model-b" in app_module.SYSTEM_USERS


def test_poller_handles_endpoint_fetch_error_and_recovers(
    isolated_model_map, monkeypatch
):
    state_a = {"models": ["model-a"], "error": None, "calls": 0}
    state_b = {"models": ["model-b"], "error": None, "calls": 0}
    configure_endpoints(
        monkeypatch,
        {A: make_dynamic_client(A, state_a), B: make_dynamic_client(B, state_b)},
    )
    app_module.initialize_model_map()
    assert sorted(app_module.MODEL_CLIENT_MAP) == ["model-a", "model-b"]

    poller = app_module.start_model_map_poller(interval=0.02)

    # Endpoint B fails /v1/models while endpoint A adds a new model.
    state_b["error"] = RuntimeError("upstream 503")
    state_a["models"] = ["model-a", "model-a2"]
    assert wait_until(lambda: "model-a2" in app_module.MODEL_CLIENT_MAP)
    assert not poller.ready()
    assert sorted(app_module.MODEL_CLIENT_MAP) == ["model-a", "model-a2"]

    # Endpoint B recovers with a new model; poller picks it up automatically.
    state_b["error"] = None
    state_b["models"] = ["model-b", "model-b2"]
    assert wait_until(lambda: "model-b2" in app_module.MODEL_CLIENT_MAP)
    assert sorted(app_module.MODEL_CLIENT_MAP) == [
        "model-a",
        "model-a2",
        "model-b",
        "model-b2",
    ]


def test_poller_survives_unexpected_refresh_exception(isolated_model_map, monkeypatch):
    state_a = {"models": ["model-a"], "error": None, "calls": 0}
    configure_endpoints(monkeypatch, {A: make_dynamic_client(A, state_a)})
    app_module.initialize_model_map()

    real_init = app_module.initialize_model_map
    attempts = {"count": 0}

    def flaky_init():
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("boom")
        real_init()

    monkeypatch.setattr(app_module, "initialize_model_map", flaky_init)
    poller = app_module.start_model_map_poller(interval=0.02)

    state_a["models"] = ["model-a", "model-recovered"]
    assert wait_until(lambda: "model-recovered" in app_module.MODEL_CLIENT_MAP)
    assert attempts["count"] >= 2
    assert not poller.ready()


def test_start_poller_disabled_when_interval_nonpositive(isolated_model_map):
    assert app_module.start_model_map_poller(interval=0) is None
    assert app_module.start_model_map_poller(interval=-10) is None
    assert app_module._model_map_poller is None


def test_start_poller_is_idempotent_and_stops_cleanly(isolated_model_map):
    first = app_module.start_model_map_poller(interval=60)
    second = app_module.start_model_map_poller(interval=60)
    assert first is not None
    assert second is first
    assert not first.ready()

    app_module.stop_model_map_poller()
    assert first.ready()
    assert app_module._model_map_poller is None
