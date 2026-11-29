#!/usr/bin/env python3
"""
pytest configuration and fixtures for OpenCompletion testing

Sets up common test environment variables and fixtures used across all tests.
"""

import sys
import os

# =============================================================================
# CRITICAL: Mock tiktoken BEFORE any other imports
# tiktoken tries to download encoding files over HTTPS which conflicts
# with gevent's monkey-patching of SSL, causing RecursionError
# =============================================================================


class MockTiktokenEncoding:
    """Mock tiktoken encoding that doesn't make network requests"""

    def encode(self, text):
        # Simple approximation: ~4 chars per token
        return list(range(len(text) // 4 + 1))


class MockTiktoken:
    """Mock tiktoken module"""

    _encoding = MockTiktokenEncoding()

    @staticmethod
    def encoding_for_model(model_name):
        return MockTiktoken._encoding

    @staticmethod
    def get_encoding(encoding_name):
        return MockTiktoken._encoding


# Insert mock tiktoken into sys.modules BEFORE any imports
# Use the class itself (not an instance) so patching works correctly
if "tiktoken" not in sys.modules:
    sys.modules["tiktoken"] = MockTiktoken


def pytest_configure(config):
    """
    Called early in pytest startup, before test collection.
    Ensures tiktoken is mocked before any test imports happen.
    """
    if "tiktoken" not in sys.modules:
        sys.modules["tiktoken"] = MockTiktoken
    else:
        # If tiktoken was already imported, patch its functions
        tiktoken_mod = sys.modules["tiktoken"]
        tiktoken_mod.encoding_for_model = MockTiktoken.encoding_for_model
        tiktoken_mod.get_encoding = MockTiktoken.get_encoding


# =============================================================================
# Now safe to do other imports
# =============================================================================

import pytest
import tempfile
from unittest.mock import patch, MagicMock
from pathlib import Path

# Load our SQLAlchemy stack once, before any test module does. Several tests
# import app inside `patch.dict("sys.modules", {...mocks})`, which drops every
# module first imported in that block on exit; SQLAlchemy's compiled (Cython)
# parts can't be dropped, so the next import paired fresh Python modules with
# the old compiled ones & SQLAlchemy 2.1 fails every later query with
# "'InternalTraversal' object is not callable".
import flask_migrate  # noqa: E402,F401
import flask_sqlalchemy  # noqa: E402,F401
import sqlalchemy.dialects.sqlite  # noqa: E402,F401
import sqlalchemy.orm  # noqa: E402,F401

# Set up test environment variables immediately at import time
TEST_ENV_VARS = {
    "MODEL_ENDPOINT_1": "https://test.api",
    "MODEL_NAME_1": "test-model",
    "MODEL_KEY_1": "test-key",
    "TESTING": "1",
}

# Apply environment variables immediately for import
os.environ.update(TEST_ENV_VARS)

# A developer's own classifier endpoint (MODEL_CLASSIFIER_ENDPOINT_N in the
# shell) must not turn every categorize in the suite into a live vendor
# call. The knob is read at call time, so pinning it off here holds for the
# whole run; tests that exercise the classifier set the knob in their own
# setUp (tests/unit/test_classifier.py).
os.environ["OPENCOMPLETION_CLASSIFIER"] = "off"
# Follow-up suggestions are one more completion per reply; tests that want
# them (tests/unit/test_followups.py) turn them on.
os.environ["OPENCOMPLETION_FOLLOWUPS"] = "off"
os.environ["OPENCOMPLETION_DELEGATE_SUMMARIES"] = "off"
# Asking a model whether it reads images is one more completion; tests
# that want it (tests/unit/test_sees_images.py) turn it on.
os.environ["OPENCOMPLETION_VISION_PROBE"] = "off"
# Tools (web search & fetch) are on by default; offered to a test's fake
# model they would change every create call & could reach a real vendor.
# tests/unit/test_tools.py & tests/integration/test_tools_chat.py turn them on.
os.environ["OPENCOMPLETION_WEB_SEARCH"] = "off"
os.environ["OPENCOMPLETION_WEB_CRAWL"] = "off"
# Limits per address: our whole suite is one address, so its messages,
# rooms, sign-in codes & code runs would run into them.
# tests/integration/test_message_limits.py sets each throttle's count.
os.environ["OPENCOMPLETION_MESSAGE_LIMIT"] = "0"
os.environ["OPENCOMPLETION_OTP_LIMIT"] = "0"
os.environ["OPENCOMPLETION_OTP_EMAIL_LIMIT"] = "0"
os.environ["OPENCOMPLETION_OTP_VERIFY_LIMIT"] = "0"
os.environ["OPENCOMPLETION_ROOM_LIMIT"] = "0"
os.environ["OPENCOMPLETION_ACTIVITY_LIMIT"] = "0"
os.environ["OPENCOMPLETION_CODE_LIMIT"] = "0"
os.environ["OPENCOMPLETION_CODE_JOB_LIMIT"] = "0"
os.environ["OPENCOMPLETION_SPEECH_LIMIT"] = "0"
os.environ["OPENCOMPLETION_SEARCH_LIMIT"] = "0"
os.environ["OPENCOMPLETION_VISION_LIMIT"] = "0"
os.environ["OPENCOMPLETION_TITLE_LIMIT"] = "0"


@pytest.fixture(scope="session", autouse=True)
def setup_test_environment():
    """Set up test environment variables for all tests"""
    with patch.dict(os.environ, TEST_ENV_VARS):
        yield


@pytest.fixture(scope="session", autouse=True)
def sweep_research_tmp_yaml():
    """Remove research/tmp*.yaml files the suite wrote.

    Activity loaders only read from research/, so some tests write their
    YAML there with delete=False; without this sweep each run leaves files
    behind that `make validate-yaml` & the activity picker then find.
    """
    research = Path(__file__).resolve().parent.parent / "research"
    before = set(research.glob("tmp*.yaml"))
    yield
    for leftover in set(research.glob("tmp*.yaml")) - before:
        leftover.unlink(missing_ok=True)


@pytest.fixture
def mock_openai_client():
    """Mock OpenAI client for testing"""
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.choices[0].message.content.strip.return_value = "test response"
    mock_client.chat.completions.create.return_value = mock_response
    return mock_client


@pytest.fixture(scope="function")
def test_app():
    """Create a test Flask app with in-memory database"""
    # Import here to avoid circular dependencies
    import app as app_module
    from models import db

    # Create a temporary directory for instance path
    with tempfile.TemporaryDirectory() as tmpdir:
        app_module.app.config["TESTING"] = True
        app_module.app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        app_module.app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
        app_module.app.config["WTF_CSRF_ENABLED"] = False
        app_module.app.instance_path = tmpdir

        with app_module.app.app_context():
            # Recreate all tables with test config
            db.drop_all()
            db.create_all()
            yield app_module.app
            db.session.remove()
            db.drop_all()
