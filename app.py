# import eventlet
# eventlet.monkey_patch()

import gevent
from gevent import monkey

monkey.patch_all()

# Under that patch asyncio's executor jobs must wake their loop themselves
# on CPython 3.13.12+ (gevent_asyncio.py), or a second one never returns.
import gevent_asyncio  # noqa: E402

gevent_asyncio.wake_executor_jobs()


import json
import time
import base64
import os
import re
from collections import OrderedDict
from urllib.parse import urlsplit

from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO, emit, join_room, leave_room
from sqlalchemy.exc import IntegrityError

from models import db, Room, UserSession, Message, ActivityState, User, Attachment
from blob_store import (
    attachment_context,
    attachment_markdown,
    data_url as attachment_data_url,
    dead_attachment_links,
    has_image_attachment,
    inline_images_to_attachments,
    max_bytes as max_upload_bytes,
    save_attachment,
)
from followups import FOLLOWUP_PROMPT, followups_enabled, parse_followups
from images import (
    extract_base64_from_img_tag,
    extract_external_image_url,
    image_request,
    is_image_model,
)
from reply_notes import answer_from_notes, without_echoed_notes
from sampling import (
    _env_float,
    _env_int,
    answer_room,
    answer_tokens,
    chat_sampling,
    prompt_chars,
    shrink_history,
    stream_retries,
    thinking_budget,
)

app = Flask(__name__, instance_relative_config=True)

# SQLALCHEMY_DATABASE_URI picks another database (pytest.ini & CI use
# sqlite:///:memory:); by default a SQLite file lives in instance/.
os.makedirs(app.instance_path, exist_ok=True)
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("SQLALCHEMY_DATABASE_URI") or (
    f"sqlite:///{os.path.join(app.instance_path, 'chat.db')}"
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
# Enable template auto-reload to prevent stale templates during development
app.config["TEMPLATES_AUTO_RELOAD"] = True

db.init_app(app)

# Every /static/ link carries ?v=<a hash of the file>, so a deploy's new
# JavaScript & CSS reach browsers at once instead of waiting out a cache.
_static_versions = {}


@app.url_defaults
def static_version(endpoint, values):
    if endpoint != "static" or "filename" not in values or "v" in values:
        return
    path = os.path.join(app.static_folder, values["filename"])
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return
    cached = _static_versions.get(path)
    if cached is None or cached[0] != mtime:
        import hashlib

        with open(path, "rb") as handle:
            digest = hashlib.sha256(handle.read()).hexdigest()[:10]
        cached = _static_versions[path] = (mtime, digest)
    values["v"] = cached[1]


from flask_migrate import Migrate

migrate = Migrate(app, db)

# socketio = SocketIO(app, async_mode="eventlet")
socketio = SocketIO(app, async_mode="gevent")

# Tools a chat model may call (web search, web fetch): all of it lives in
# tools/ & docs/TOOLS.md; chat_gpt is its one caller.
import dataclasses
from types import SimpleNamespace

import tools
import chain
import fade
from tools import sandbox as tool_sandbox

tools.register(socketio)
tool_sandbox.init_app(app)

# Global dictionary to keep track of cancellation requests (live reply IDs only)
cancellation_requests = {}
# Our Stop button: rooms whose streaming replies should end now, & how
# many replies each room has streaming (stoppable_reply keeps both).
stop_requests = set()
streaming_replies = {}
# (room_name, model_name) -> count of replies spawned and not yet finished:
# prevents duplicate concurrent replies before live_replies is populated.
_inflight_replies = {}
# (room_name, model_name) -> bounded list of user messages that arrived while a
# reply was starting up, non-steerable (chat_claude), or handing off.
_pending_replies = {}
# Each reply streaming now, by its message id (ReplyStream): a client that
# joins mid-reply is handed its words so far from here, not from our last save.
live_replies = {}

import openai
from openai import OpenAI
import activity
import activity_engine
import activity_gallery
import aside
import bedrock
import auth

# Session cookies are signed with SECRET_KEY, else a random key kept in
# instance/secret_key (auth.load_secret_key); never a published default.
app.config["SECRET_KEY"] = auth.load_secret_key(app.instance_path)
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# Our session cookie travels over HTTPS only once we are served there:
# OPENCOMPLETION_PUBLIC_URL says so (https://...), or
# OPENCOMPLETION_COOKIE_SECURE=on/off says it outright. Plain http (a dev
# server on localhost) keeps working with neither set.
app.config["SESSION_COOKIE_SECURE"] = auth.cookie_secure()
# No request body past this is read (a 413): uploads have their own, lower
# limit (OPENCOMPLETION_UPLOAD_MAX_MB), & nothing else we take comes near it.
app.config["MAX_CONTENT_LENGTH"] = max(32 * 1024 * 1024, 2 * max_upload_bytes())
from activity_utils import create_completion_skip_thinking, notice_id, strip_reasoning


@app.before_request
def reject_cross_site_mutations():
    """Reject cross-site state-changing HTTP requests via Fetch metadata &
    Origin checks; the sandbox OpenAI proxy authenticates via bearer token."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    if request.path.startswith("/api/sandbox/v1/"):
        return None
    sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        return jsonify({"error": "Cross-site request rejected"}), 403
    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            return jsonify({"error": "Cross-site request rejected"}), 403
        parsed = urlsplit(origin)
        allowed_origins = {(request.scheme.lower(), request.host.lower())}
        pub = tools.policy.public_url()
        if pub:
            pub_parsed = urlsplit(pub)
            if pub_parsed.scheme and pub_parsed.netloc:
                allowed_origins.add(
                    (pub_parsed.scheme.lower(), pub_parsed.netloc.lower())
                )
        origin_key = (parsed.scheme.lower(), parsed.netloc.lower())
        if not parsed.scheme or not parsed.netloc or origin_key not in allowed_origins:
            return jsonify({"error": "Cross-site request rejected"}), 403
    return None


@app.after_request
def set_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


# Build a list of endpoints dynamically.
ENDPOINTS = []
CONFIGURED_MODEL_NUMS = []
MAX_ENDPOINTS = 1000

for i in range(MAX_ENDPOINTS):
    endpoint = os.environ.get(f"MODEL_ENDPOINT_{i}")
    if not endpoint:
        continue
    # API key is optional; if not provided, use a default.
    api_key = os.environ.get(f"MODEL_API_KEY_{i}", "not-needed")
    ENDPOINTS.append(
        {
            "base_url": endpoint,
            "api_key": api_key,
        }
    )
    CONFIGURED_MODEL_NUMS.append(str(i))

if not ENDPOINTS:
    raise Exception("No MODEL_ENDPOINT_x environment variables found!")

# Default model reference. Switch mains by setting DEFAULT_MODEL in vars.sh
# (e.g. DEFAULT_MODEL=MODEL_2); a MODEL_n that is down falls through to the
# next healthy configured endpoint automatically.
DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL", f"MODEL_{CONFIGURED_MODEL_NUMS[0]}")

# Build a dynamic model map by querying each endpoint. MODEL_CLIENT_MAP
# holds each model id's pinned endpoint: the lowest MODEL_ENDPOINT_n that
# lists it. MODEL_ENDPOINTS holds every endpoint serving it, pin first, so
# a model whose pin goes down fails over to another copy of itself.
MODEL_CLIENT_MAP = {}
MODEL_ENDPOINTS = {}
# base_url -> model ids it last listed; kept while it is down, so a MODEL_n
# reference still knows which model to look for elsewhere.
_endpoint_models = {}
SYSTEM_USERS = []


def is_system_user(name):
    """True for system messages, listed OpenAI models, and Bedrock models."""
    return bool(name) and (
        name in SYSTEM_USERS or name == "system" or bedrock.allowed(name)
    )


def get_client_for_endpoint(endpoint, api_key):
    # All providers use the OpenAI client; no endpoint URLs are hardcoded here.
    return OpenAI(api_key=api_key, base_url=endpoint)


# Endpoint health cache: base_url -> (healthy, checked_at). The TTL keeps
# down endpoints out of rotation without hammering them on every request.
ENDPOINT_HEALTH_TTL = 60
_endpoint_health = {}


def endpoint_is_healthy(client, base_url):
    healthy, checked_at = _endpoint_health.get(base_url, (None, 0.0))
    if healthy is not None and time.time() - checked_at < ENDPOINT_HEALTH_TTL:
        return healthy
    try:
        client.with_options(timeout=5.0, max_retries=0).models.list()
        healthy = True
    except Exception as e:
        print(f"[WARN] Endpoint {base_url} failed health check: {e}")
        healthy = False
    _endpoint_health[base_url] = (healthy, time.time())
    return healthy


def mark_endpoint_down(base_url):
    """Take an endpoint out of rotation until its next health check."""
    _endpoint_health[base_url] = (False, time.time())


def _same_url(a, b):
    return str(a).rstrip("/") == str(b).rstrip("/")


def endpoints_for_model(model_name):
    """Every (client, base_url) serving model_name, its pin first."""
    if model_name in MODEL_ENDPOINTS:
        return MODEL_ENDPOINTS[model_name]
    if model_name in MODEL_CLIENT_MAP:
        return [MODEL_CLIENT_MAP[model_name]]
    return []


def healthy_endpoint_for_model(model_name):
    """The first healthy (client, base_url) serving model_name, or None."""
    endpoints = endpoints_for_model(model_name)
    for client, base_url in endpoints:
        if endpoint_is_healthy(client, base_url):
            if not _same_url(base_url, endpoints[0][1]):
                print(
                    f"[WARN] {model_name}: {endpoints[0][1]} is down; "
                    f"serving it from {base_url}"
                )
            return client, base_url
    return None


# Failures worth another endpoint: it was unreachable, timed out or broke
# (5xx). A 4xx is our request's fault and would fail anywhere.
FAILOVER_ERRORS = (openai.APIConnectionError, openai.InternalServerError)


def _cached_unhealthy(base_url):
    """True when base_url is already cached as down within ENDPOINT_HEALTH_TTL."""
    healthy, checked_at = _endpoint_health.get(base_url, (None, 0.0))
    return healthy is False and time.time() - checked_at < ENDPOINT_HEALTH_TTL


# Patterns that must never leak from upstream provider exceptions into chat rooms.
_SENSITIVE_ERROR_RE = re.compile(
    r"(?:https?|wss?|s3|postgres(?:ql)?|mysql|sqlite|redis)://"
    r"|arn:aws[:\w/-]*"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\bsk-[A-Za-z0-9_-]{8,}\b"
    r"|\bBearer\s+\S+"
    r"|\b(?:api[_-]?key|secret|token|password|authorization)\s*[:=]"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|\b(?:localhost|[\w-]+\.(?:com|net|org|io|ai|dev|cloud|internal|local|corp|lan|amazonaws\.com))\b"
    r"|:\d{2,5}/"
    r"|/(?:home|var|etc|usr|opt|srv|root|tmp)/"
    r"|Traceback\b",
    re.IGNORECASE,
)


def _safe_provider_error(exc, context=""):
    """Log the full upstream provider exception server-side and return a
    concise, sanitized summary safe to show in a chat room."""
    label = f"[ERROR] {context}" if context else "[ERROR] provider error"
    print(f"{label}: {exc!r}")

    if isinstance(exc, str):
        text = exc.strip()
        if (
            not text
            or len(text) > 120
            or "\n" in text
            or "\r" in text
            or _SENSITIVE_ERROR_RE.search(text)
        ):
            return "upstream provider error"
        return text

    if isinstance(exc, openai.APITimeoutError):
        return "upstream request timed out"
    if isinstance(exc, openai.APIConnectionError):
        return "upstream connection error"

    status = getattr(exc, "status_code", None)
    resp = getattr(exc, "response", None)
    if not isinstance(status, int) and resp is not None and not isinstance(resp, dict):
        status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        if status == 400:
            raw_msg = getattr(exc, "message", None) or str(exc)
            detail = " ".join(str(raw_msg).split()).strip()
            if detail and len(detail) <= 160 and not _SENSITIVE_ERROR_RE.search(detail):
                return f"upstream HTTP 400: {detail}"
        return f"upstream HTTP {status}"

    # AWS botocore ClientError carries a structured response dict.
    if isinstance(resp, dict):
        meta = resp.get("ResponseMetadata")
        http_status = meta.get("HTTPStatusCode") if isinstance(meta, dict) else None
        if isinstance(http_status, int):
            return f"upstream HTTP {http_status}"
        err_info = resp.get("Error")
        code = err_info.get("Code") if isinstance(err_info, dict) else None
        if isinstance(code, str) and code and not _SENSITIVE_ERROR_RE.search(code):
            return f"upstream error ({code[:64]})"
        return "upstream provider error"

    if isinstance(exc, openai.APIError):
        return "upstream provider error"

    if isinstance(exc, (TimeoutError,)):
        return "upstream request timed out"
    if isinstance(exc, (ConnectionError, OSError)):
        return "upstream connection error"

    mod = type(exc).__module__ or ""
    if mod.startswith(
        ("httpx", "httpcore", "requests", "urllib3", "botocore", "boto3", "openai")
    ):
        if "timeout" in type(exc).__name__.lower():
            return "upstream request timed out"
        return "upstream connection error"

    text = str(exc).strip()
    if (
        not text
        or len(text) > 120
        or "\n" in text
        or "\r" in text
        or _SENSITIVE_ERROR_RE.search(text)
    ):
        return "upstream provider error"
    return text


def open_with_failover(openai_client, model_name, open_stream, on_client=None):
    """open_stream(client) starts a completion; if opening the stream fails
    (no connection, a timeout, a 5xx), mark that endpoint down & try the next
    one serving this same model. Only opening is retried here: a stream
    that breaks while it is read carries on (ReplyStream.carry_on)."""
    given = str(getattr(openai_client, "base_url", ""))
    endpoints = endpoints_for_model(model_name)
    # Health is keyed by the configured URL; the client's own adds a "/".
    given = next((url for _, url in endpoints if _same_url(url, given)), given)
    attempts = [(openai_client, given)] + [
        (client, url) for client, url in endpoints if not _same_url(url, given)
    ]
    last_error = None
    for i, (client, base_url) in enumerate(attempts):
        if i == 0:
            if _cached_unhealthy(base_url) and any(
                endpoint_is_healthy(c, url) for c, url in attempts[1:]
            ):
                continue
        elif not endpoint_is_healthy(client, base_url):
            continue
        try:
            result = open_stream(client)
            if on_client is not None:
                on_client(client)
            return result
        except FAILOVER_ERRORS as e:
            last_error = e
            mark_endpoint_down(base_url)
            rest = attempts[i + 1 :]
            if not any(endpoint_is_healthy(c, url) for c, url in rest):
                raise
            print(f"[WARN] {model_name} failed on {base_url} ({e}); trying next")
    if last_error is not None:
        raise last_error
    raise RuntimeError("No healthy model endpoint available")


def is_vision_model(model_name: str) -> bool:
    """Check if a model supports vision/image input."""
    if not model_name:
        return False
    model_lower = model_name.lower()
    vision_indicators = ["-vl", "vl:", "vision", "gpt-4o", "gpt-4-turbo"]
    if any(indicator in model_lower for indicator in vision_indicators):
        return True
    # Qwen3's point releases (3.5 on: Qwen3.8-27B) & Qwen4 are multimodal.
    if re.search(r"qwen3\.\d|qwen4", model_lower):
        return True
    return SEES_IMAGES.get(model_name, (False, 0))[0]


def _red_square_png(side=64):
    """A solid red PNG, side x side: what sees_images shows a model."""
    import struct
    import zlib

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    rows = b"".join(b"\x00" + b"\xff\x00\x00" * side for _ in range(side))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


RED_SQUARE = "data:image/png;base64," + base64.b64encode(_red_square_png()).decode()
# What sees_images learned: model id -> (sees, when asked). A model's name
# rarely says it is multimodal (turboderp/Qwen3.8-27B-exl3 is), & no
# listing we read says so either.
SEES_IMAGES = {}
SEES_IMAGES_RETRY_S = 600
_sees_images_inflight = {}


def sees_images(model_name):
    """Whether model_name reads images, asked of the model once: a red
    square & "what colour is it?"; an answer naming red means it saw it.
    Remembered for the process (a failure that was not the model's answer,
    a timeout or 5xx, is asked again after SEES_IMAGES_RETRY_S). Asked
    only when a reply's room holds an image & the name did not already say
    so (reply_history), so a text room never spends the ask.
    OPENCOMPLETION_VISION_PROBE=off never asks."""
    if not model_name or os.environ.get("OPENCOMPLETION_VISION_PROBE") == "off":
        return False
    known = SEES_IMAGES.get(model_name)
    if known and (
        known[0] or known[1] == 0 or time.time() - known[1] < SEES_IMAGES_RETRY_S
    ):
        return known[0]
    pending = _sees_images_inflight.get(model_name)
    if pending is not None:
        return pending.get()
    client, resolved = get_openai_client_and_model(model_name)
    if client is None or resolved != model_name:
        return False
    from gevent.event import AsyncResult

    waiter = AsyncResult()
    _sees_images_inflight[model_name] = waiter
    sees = False
    try:
        response = create_completion_skip_thinking(
            client,
            model=model_name,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "What colour is this square? One word.",
                        },
                        {"type": "image_url", "image_url": {"url": RED_SQUARE}},
                    ],
                }
            ],
            max_tokens=16,
            timeout=30,
        )
        said = strip_reasoning(response.choices[0].message.content or "")
        sees = "red" in said.lower()
        SEES_IMAGES[model_name] = (sees, 0)  # its answer: never asked again
        print(f"[INFO] {model_name} {'reads' if sees else 'does not read'} images")
    except openai.BadRequestError:
        sees = False  # it refused an image part: its answer too
        SEES_IMAGES[model_name] = (False, 0)
        print(f"[INFO] {model_name} does not read images")
    except Exception as e:  # noqa: BLE001 - asked again later
        print(f"[WARN] {model_name}: could not ask whether it reads images: {e}")
        existing = SEES_IMAGES.get(model_name)
        if existing and existing[1] == 0:
            sees = existing[0]
        else:
            SEES_IMAGES[model_name] = (False, time.time())
            sees = False
    finally:
        if _sees_images_inflight.get(model_name) is waiter:
            del _sees_images_inflight[model_name]
        waiter.set(sees)
    return sees


# Each model's context length & how many prompt characters a token held,
# from what its server lists (vLLM's max_model_len) or its first such
# refusal, so asks fit (fade.py, max_tokens) & aren't refused every round.
CONTEXT_WINDOWS = {}


# When our model map was last built (0: never) & whether a background
# refresh is running: /models answers from the map it has (get_models).
_model_map_refreshed_at = 0.0
_model_map_refresh = None
_model_map_building = None
MODEL_POLL_INTERVAL = _env_int(
    "OPENCOMPLETION_MODEL_POLL_INTERVAL", ENDPOINT_HEALTH_TTL
)
_model_map_poller = None
_model_map_poller_stop = None


def initialize_model_map():
    """Ask every endpoint for its models & build our map. Listing waits on
    the network (other greenlets run meanwhile), so the new map is built
    aside & swapped in at once: nobody reads a half-built one."""
    global _model_map_refreshed_at
    client_map, endpoints = {}, {}
    for ep_config in ENDPOINTS:
        base_url = ep_config["base_url"]
        api_key = ep_config["api_key"]
        client = get_client_for_endpoint(base_url, api_key)
        try:
            # One try: a dead endpoint costs 10 s, not 10 s per retry.
            response = client.with_options(timeout=10.0, max_retries=0).models.list()
            model_list = response.data  # Assume each model object has an 'id' attribute
            print(f"[DEBUG] {base_url} listed {len(model_list)} models")
        except Exception as e:
            print(f"[WARN] Could not list models for endpoint '{base_url}': {e}")
            continue

        _endpoint_models[base_url] = [m.id for m in model_list if m.id]
        for m in model_list:
            # vLLM lists each model's context length: asks fit from the first
            window = getattr(m, "max_model_len", None) or (
                getattr(m, "model_extra", None) or {}
            ).get("max_model_len")
            if m.id and isinstance(window, int) and window > 0:
                CONTEXT_WINDOWS.setdefault(m.id, (window, 3.0))
        for model_id in _endpoint_models[base_url]:
            endpoints.setdefault(model_id, []).append((client, base_url))
            if model_id not in client_map:
                client_map[model_id] = (client, base_url)

    # In place (others hold these dicts), with no network wait in between.
    MODEL_CLIENT_MAP.clear()
    MODEL_CLIENT_MAP.update(client_map)
    MODEL_ENDPOINTS.clear()
    MODEL_ENDPOINTS.update(endpoints)
    _model_map_refreshed_at = time.time()

    # Grow SYSTEM_USERS in place (activity.py holds a reference to this
    # list) and never remove names: messages from a model that left the
    # rotation must keep their assistant role in rebuilt chat history.
    for name in list(MODEL_CLIENT_MAP.keys()) + bedrock.models() + ["system"]:
        if name not in SYSTEM_USERS:
            SYSTEM_USERS.append(name)
    print(loaded_models_line(MODEL_CLIENT_MAP))


def loaded_models_line(ids, show=5):
    """Our log's line for a model map: how many, & its first few ids. An
    endpoint may list hundreds (OpenAI's does); /models has every one."""
    ids = list(ids)
    line = f"Loaded models: {len(ids)}"
    if not ids:
        return line
    more = f", & {len(ids) - show} more" if len(ids) > show else ""
    return f"{line} ({', '.join(ids[:show])}{more})"


# Creating & migrating tables (make init-db, make upgrade-db) needs no models:
# OPENCOMPLETION_SKIP_MODEL_MAP=1 skips asking every endpoint for its list, so
# one endpoint that never answers can't stall a migration.
if not MODEL_CLIENT_MAP and os.environ.get("OPENCOMPLETION_SKIP_MODEL_MAP") != "1":
    initialize_model_map()
else:
    for name in bedrock.models() + ["system"]:
        if name not in SYSTEM_USERS:
            SYSTEM_USERS.append(name)


# 4) Lookup function: get an OpenAI client for a given model name
def get_client_for_model(model_name: str):
    """
    If the model name is known, return its dedicated client.
    Otherwise, return None and LOL at the user when everything breaks.
    """
    if model_name in MODEL_CLIENT_MAP:
        print(f"Completion Endpoint Processing: {MODEL_CLIENT_MAP[model_name][1]}")
        return MODEL_CLIENT_MAP[model_name][0]


class Recent(OrderedDict):
    """A cache that keeps its `limit` newest entries, so a server that runs
    for weeks never holds every image it ever fetched."""

    def __init__(self, limit):
        super().__init__()
        self.limit = limit

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.move_to_end(key)
        while len(self) > self.limit:
            self.popitem(last=False)


# Cache for fetched external images ((room_id, URL) -> base64 data URL)
_external_image_cache = Recent(32)

# CORS proxy for ethical fetching (respects robots.txt)
CORS_PROXY_URL = "https://cors-proxy.uncloseai.com/api/fetch"


def escape_like_pattern(s: str) -> str:
    """Escape special characters for SQL LIKE patterns."""
    # Escape %, _, and \ which have special meaning in LIKE
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def find_saved_base64_for_url(external_url: str, room_id: int) -> str | None:
    """Look up if we've already saved a base64 version of this URL in this room.

    Returns the data URL if found, None otherwise.
    """
    cache_key = (room_id, external_url)
    # Check room-scoped in-memory cache first
    if cache_key in _external_image_cache:
        return _external_image_cache[cache_key]

    # Saved as a blob (indexed by source_url): one lookup, no scan
    saved = Attachment.query.filter_by(room_id=room_id, source_url=external_url).first()
    if saved:
        _external_image_cache[cache_key] = attachment_data_url(saved)
        return _external_image_cache[cache_key]

    # Older rooms saved fetched images as base64 inside a message

    # Look for a saved message with this URL in the alt text
    try:
        # Escape special LIKE characters in URL (%, _, \)
        escaped_url = escape_like_pattern(external_url)
        # Search for messages containing "Fetched from {external_url}"
        saved_msg = Message.query.filter(
            Message.room_id == room_id,
            Message.deleted_at.is_(None),
            Message.content.like(f'%alt="Fetched from {escaped_url}"%', escape="\\"),
        ).first()

        if saved_msg:
            # Extract base64 from the saved message
            img_data = extract_base64_from_img_tag(saved_msg.content)
            if img_data:
                media_type, base64_data = img_data
                data_url = f"data:{media_type};base64,{base64_data}"
                # Add to room-scoped memory cache for faster lookups
                _external_image_cache[cache_key] = data_url
                print(
                    f"Found saved base64 for {external_url} in message {saved_msg.id}"
                )
                return data_url
    except Exception as e:
        print(f"Error looking up saved base64: {e}")

    return None


def fetch_external_image_as_base64(
    image_url: str, room_id: int | None = None
) -> str | None:
    """Fetch external image via CORS proxy and convert to base64.

    Returns data URL (data:image/...;base64,...) or None on failure.
    """
    import base64
    import httpx

    cache_key = (room_id, image_url)
    # Check room-scoped cache first
    if cache_key in _external_image_cache:
        return _external_image_cache[cache_key]

    try:
        # The address is one parameter's value, as 2-vision.js sends it
        # (encodeURIComponent): unencoded, its own `&` & `#` cut it short.
        limit = max_upload_bytes()
        with httpx.Client(timeout=15.0) as client, client.stream(
            "GET", CORS_PROXY_URL, params={"uri_target": image_url}
        ) as response:
            if response.status_code == 403:
                print(f"Image blocked by robots.txt: {image_url}")
                return None

            response.raise_for_status()

            # Check content type
            content_type = response.headers.get("content-type", "")
            if not content_type.startswith("image/"):
                print(f"Not an image: {image_url} ({content_type})")
                return None

            # Read no further than our upload limit: an address may serve
            # gigabytes, & every byte would sit in our memory.
            body = bytearray()
            for piece in response.iter_bytes():
                body += piece
                if len(body) > limit:
                    print(f"Image past our upload limit: {image_url}")
                    return None

            # Convert to base64
            b64_data = base64.b64encode(bytes(body)).decode("utf-8")
            media_type = content_type.split(";")[0]  # Remove charset if present
            data_url = f"data:{media_type};base64,{b64_data}"

            # Cache it scoped by room_id
            _external_image_cache[cache_key] = data_url
            return data_url

    except Exception as e:
        print(f"Failed to fetch external image {image_url}: {e}")
        return None


def save_fetched_image_as_message(
    external_url: str, data_url: str, room_id: int
) -> None:
    """Keep a fetched external image so the next turn needn't fetch it:
    its bytes go to our blob store (blob_store.py) as an attachment of the
    room, found again by source_url. Images over our upload limit are only
    cached in memory. (Older rooms kept these as base64 inside messages;
    find_saved_base64_for_url still reads those.)"""
    _external_image_cache[(room_id, external_url)] = data_url
    try:
        if Attachment.query.filter_by(room_id=room_id, source_url=external_url).first():
            return
        header, _, encoded = data_url.partition(",")
        data = base64.b64decode(encoded)
        if len(data) > max_upload_bytes():
            return
        mime_type = header[len("data:") :].split(";")[0] or "image/jpeg"
        name = external_url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "image"
        save_attachment(
            room_id, data, name, mime_type, "system", source_url=external_url
        )
    except Exception as e:
        print(f"[Vision Save] FAILED: {e}")
        db.session.rollback()


def build_message_content(
    msg, is_vision: bool, room_id: int = None, fetch_external: bool = True
) -> dict | str:
    """Build message content, handling images for vision models.

    For vision models with images, returns multimodal content array.
    Otherwise returns plain text content.

    If room_id is provided and an external image is fetched, saves the
    base64 version as a new message for future use.
    """
    if not is_vision:
        return msg.content

    # Check if this message contains a base64 image
    img_data = extract_base64_from_img_tag(msg.content)
    if img_data:
        media_type, base64_data = img_data
        # Return multimodal content with image
        return [
            {
                "type": "image_url",
                "image_url": {"url": f"data:{media_type};base64,{base64_data}"},
            }
        ]

    # Check for external image URL
    external_url = extract_external_image_url(msg.content)
    if external_url:
        print(
            f"[Vision] Found external URL in message {msg.id}: {external_url[:80]}..."
        )

        # First check if we already have a saved base64 version
        if room_id is not None:
            saved_data_url = find_saved_base64_for_url(external_url, room_id)
            if saved_data_url:
                print(f"[Vision] Using saved base64 for {external_url[:50]}...")
                return [{"type": "image_url", "image_url": {"url": saved_data_url}}]

        if not fetch_external:
            return msg.content

        # Not saved yet - fetch and save
        print(f"[Vision] Fetching external image: {external_url[:80]}...")
        data_url = fetch_external_image_as_base64(external_url, room_id=room_id)
        if data_url:
            print(f"[Vision] Fetched successfully, saving to room {room_id}...")
            # Save the fetched image as a new message for persistence
            if room_id is not None:
                save_fetched_image_as_message(external_url, data_url, room_id)
            return [{"type": "image_url", "image_url": {"url": data_url}}]
        else:
            print(f"[Vision] Failed to fetch external image")

    # Plain text message
    return msg.content


def extract_first_image_for_og(room_id: int) -> str | None:
    """Extract the first image URL from messages for Open Graph meta tags.

    Checks messages in the room for:
    1. Base64 images (returns as data URL - may be large)
    2. External image URLs in markdown format ![alt](url)
    3. External image URLs in img tags

    Returns image URL/data URL or None if no image found.
    """
    import re

    messages = Message.visible(room_id).order_by(Message.id.asc()).limit(50).all()

    for msg in messages:
        if not msg.content:
            continue

        # Check for base64 image
        if msg.is_base64_image():
            img_data = extract_base64_from_img_tag(msg.content)
            if img_data:
                media_type, base64_data = img_data
                return f"data:{media_type};base64,{base64_data}"

        # Check for markdown image ![alt](url)
        md_img_match = re.search(r"!\[[^\]]*\]\(([^)]+)\)", msg.content)
        if md_img_match:
            url = md_img_match.group(1)
            if url.startswith(("http://", "https://")):
                return url

        # Check for img tag with src
        img_src_match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', msg.content)
        if img_src_match:
            url = img_src_match.group(1)
            if url.startswith(("http://", "https://")):
                return url

    return None


def generate_og_description(room, max_chars: int = 500) -> str:
    """Generate a description for Open Graph meta tags.

    Uses room title if available, then extracts text from first few messages.
    Strips markdown/code/images and limits to max_chars.
    """
    import re

    parts = []

    # Start with room title if available
    if room and room.title:
        parts.append(room.title)

    # Get first few messages for description
    if room:
        messages = Message.visible(room.id).order_by(Message.id.asc()).limit(10).all()

        for msg in messages:
            if not msg.content:
                continue

            # Skip base64 images
            if msg.is_base64_image():
                continue

            text = msg.content

            # Remove code blocks
            text = re.sub(r"```[\s\S]*?```", "", text)
            text = re.sub(r"`[^`]+`", "", text)

            # Remove markdown images
            text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)

            # Remove HTML tags
            text = re.sub(r"<[^>]+>", "", text)

            # Remove markdown links but keep text
            text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)

            # Remove markdown headers
            text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)

            # Remove bold/italic markers
            text = re.sub(r"\*{1,2}([^*]+)\*{1,2}", r"\1", text)
            text = re.sub(r"_{1,2}([^_]+)_{1,2}", r"\1", text)

            # Clean up whitespace
            text = re.sub(r"\s+", " ", text).strip()

            if text:
                parts.append(text)

            # Stop if we have enough content
            if len(" ".join(parts)) > max_chars:
                break

    description = " ".join(parts)

    # Truncate to max_chars
    if len(description) > max_chars:
        description = description[: max_chars - 3].rsplit(" ", 1)[0] + "..."

    return description if description else "A chat room on OpenCompletion"


def _resolve_model_num(model_num, check_health=True):
    """Resolve MODEL_<num> env config to (client, model_name), or None."""
    endpoint = os.environ.get(f"MODEL_ENDPOINT_{model_num}")
    if not endpoint:
        return None
    api_key = os.environ.get(f"MODEL_API_KEY_{model_num}") or "not-needed"
    client = get_client_for_endpoint(endpoint, api_key)
    if check_health and not endpoint_is_healthy(client, endpoint):
        return None

    # Explicit MODEL_NAME_X wins: endpoints like Gemini list dozens of
    # models (some retired) and "first listed" picks wrong.
    explicit_model = os.environ.get(f"MODEL_NAME_{model_num}")
    if explicit_model:
        return client, explicit_model

    listed = _endpoint_models.get(endpoint) or []
    if listed:
        return client, listed[0]

    for model_id, (registered_client, base_url) in MODEL_CLIENT_MAP.items():
        if base_url == endpoint:
            return client, model_id

    # Fallback: query endpoint for models if not in map yet
    try:
        response = client.with_options(timeout=10.0, max_retries=0).models.list()
        if response.data:
            actual_model = response.data[0].id
            print(f"[DEBUG] Using first model from {endpoint}: {actual_model}")
            return client, actual_model
    except Exception as e:
        print(f"Warning: Could not query models from {endpoint}: {e}")
        return None

    print(f"Warning: No models found for {endpoint}, using 'model' as fallback")
    return client, "model"


def _model_for_num(model_num):
    """The model id MODEL_<num> serves (MODEL_NAME_n, else what its endpoint
    last listed), even while that endpoint is down; None if unknown."""
    explicit = os.environ.get(f"MODEL_NAME_{model_num}")
    if explicit:
        return explicit
    endpoint = os.environ.get(f"MODEL_ENDPOINT_{model_num}")
    listed = _endpoint_models.get(endpoint) or []
    return listed[0] if listed else None


def get_openai_client_and_model(model_name=None):
    """Get OpenAI client and model name.

    Supports MODEL_X references (e.g., MODEL_1, MODEL_2, MODEL_3) that map to
    environment variables MODEL_ENDPOINT_X and MODEL_API_KEY_X. A MODEL_X
    whose endpoint is down first tries other endpoints serving the same
    model, then falls through to the next healthy configured endpoint, so
    activities keep working when the primary leaves rotation. Set
    DEFAULT_MODEL to change which reference is main.

    A model id (chat's dropdown) is pinned to the lowest MODEL_ENDPOINT_n
    listing it & fails over to the other endpoints listing it, in order.
    """
    if not model_name or model_name == "None":
        model_name = DEFAULT_MODEL

    if model_name.startswith("MODEL_"):
        requested = model_name.split("_")[1]
        resolved = _resolve_model_num(requested)
        if resolved:
            return resolved
        # Its endpoint is down: the same model on another endpoint first.
        pinned = _model_for_num(requested)
        if pinned:
            found = healthy_endpoint_for_model(pinned)
            if found:
                return found[0], pinned
        candidates = [requested] + [n for n in CONFIGURED_MODEL_NUMS if n != requested]
        for num in candidates[1:]:
            resolved = _resolve_model_num(num)
            if resolved:
                if num != requested:
                    print(
                        f"[WARN] MODEL_{requested} unavailable; "
                        f"falling back to MODEL_{num} ({resolved[1]})"
                    )
                return resolved
        # Nothing healthy: build the first configured client anyway so the
        # failure surfaces as a real completion error instead of a crash.
        for num in candidates:
            resolved = _resolve_model_num(num, check_health=False)
            if resolved:
                return resolved
        print(f"Warning: no MODEL_x endpoints configured for {model_name}")
        return None, model_name

    # Direct model id (chat dropdown): its pinned endpoint first, then any
    # other endpoint serving the same model. Only when every copy is down
    # does the default rotation answer; the reply is attributed to whichever
    # model actually served it.
    endpoints = endpoints_for_model(model_name)
    found = healthy_endpoint_for_model(model_name)
    if found:
        return found[0], model_name
    if endpoints:
        print(f"[WARN] every {model_name} endpoint is down; using default rotation")
    else:
        print(f"[WARN] Unknown model '{model_name}'; using default rotation")
    if DEFAULT_MODEL.startswith("MODEL_"):
        return get_openai_client_and_model(None)
    return (endpoints[0][0] if endpoints else None), model_name


HELP_MESSAGE = """
**Talking to a model**
- Pick a model beside Send. **People only (no model)** sends your message to people alone.
- Models are listed live from this server's endpoints, so the list changes as they come & go.
- The voice beside the model picker speaks **Play** & read-aloud replies.
- **Stop** (the square beside Send) ends a reply streaming in; what it wrote stays.

**Each message**
- **Copy**, **Play** & **Delete** (anyone here may **Restore** it). **Edit** on yours: **Save & resend** asks the models again from there.
- A model's reply also offers **Fork**: a new chat holding everything up to that reply.

**Your chats**
- **New chat** (top of our sidebar) starts one: **Solo** is only you (sign in first), **Chatroom** is public & anyone with its link can join.
- Your chats & public chats are listed in our sidebar; **Rooms** shows them all & **Activities** starts a game or lesson.
- This room's controls (downloads, read replies aloud, thinking, activities, who is here) sit beside our chat; on a phone, tap ⚙.

**Commands**
- `/title new`: write a new title for this chat from the conversation so far.
- `/cancel`: stop the reply that is streaming in.
- `/btw <question>`: ask about the work in progress (what a running reply or its sandbox is doing) without steering it; everyone here sees the aside, nothing keeps it. A plain message sent while a model replies joins that reply instead.
- `/help`: show this message.
"""


def get_room(room_name, create=True):
    """Utility function to get room from room name."""
    room = Room.query.filter_by(name=room_name).first()
    if room or not create:
        return room
    # Create a new room since it doesn't exist
    new_room = Room()
    new_room.name = room_name
    db.session.add(new_room)
    db.session.commit()
    return new_room


# Initialize activity module after socketio and db are configured
activity.init_activity_module(
    app,
    socketio,
    db,
    {
        "get_room": get_room,
        "get_openai_client_and_model": get_openai_client_and_model,
        "SYSTEM_USERS": SYSTEM_USERS,
    },
)


# HTTP routes live in routes/ (pages, accounts, rooms, code); chat stays
# here. The re-exports keep `app.<name>` working for callers & tests.
import routes  # noqa: E402
from repetition_guard import RepetitionGuard  # noqa: E402
from routes.pages import safe_next_url  # noqa: E402,F401
from throttle import Throttle, over_limit, too_many  # noqa: E402
from routes.rooms import (  # noqa: E402,F401
    ROOM_THROTTLE,
    emit_room_list_update,
    may_retitle,
    room_access_denied,
    search_messages,
    valid_room_name,
)

routes.register(
    app,
    get_openai_client_and_model=get_openai_client_and_model,
    system_users=SYSTEM_USERS,
    stop_requests=stop_requests,
    streaming_replies=streaming_replies,
    stop_room=lambda room_name: stop_room(room_name),
    retitle_room=lambda room: retitle_room(room),
    set_room_title=lambda room, title: set_room_title(room, title),
    trail_as_of_now=lambda saved, room_name, resuming=False: trail_as_of_now(
        saved, room_name, resuming=resuming
    ),
    model_map_status=lambda: model_map_status(),
    refresh_stale_model_map=lambda: refresh_stale_model_map(),
    base_guidance=tools.GUIDANCE,
)


def refresh_model_map():
    """Build our model map again; a failure keeps the map we have."""
    global _model_map_refreshed_at
    try:
        initialize_model_map()
    except Exception as e:
        print(f"[WARN] Model map refresh failed: {e}")
        # Not again until the next TTL: a broken refresh must not loop.
        _model_map_refreshed_at = time.time()


def refresh_stale_model_map():
    """Rebuild a map older than ENDPOINT_HEALTH_TTL in the background, one
    refresh at a time; never waits. A map never built is left alone: only
    /models builds that one, while it waits."""
    global _model_map_refresh
    if (
        _model_map_refreshed_at
        and time.time() - _model_map_refreshed_at > ENDPOINT_HEALTH_TTL
        and (_model_map_refresh is None or _model_map_refresh.ready())
    ):
        _model_map_refresh = gevent.spawn(refresh_model_map)


def _model_map_poll_loop(interval, stop_event):
    """Periodically poll /v1/models on every endpoint to add new models and
    remove deleted ones without restarting the server."""
    while not stop_event.wait(timeout=interval):
        if _model_map_refresh is None or _model_map_refresh.ready():
            refresh_model_map()


def start_model_map_poller(interval=None):
    """Start the periodic background /v1/models poller greenlet (idempotent).
    Set interval <= 0 (or OPENCOMPLETION_MODEL_POLL_INTERVAL=0) to disable."""
    global _model_map_poller, _model_map_poller_stop
    poll_interval = MODEL_POLL_INTERVAL if interval is None else interval
    if poll_interval <= 0:
        return None
    if _model_map_poller is not None and not _model_map_poller.ready():
        return _model_map_poller
    from gevent.event import Event

    _model_map_poller_stop = Event()
    _model_map_poller = gevent.spawn(
        _model_map_poll_loop, poll_interval, _model_map_poller_stop
    )
    return _model_map_poller


def stop_model_map_poller():
    """Stop the periodic background /v1/models poller greenlet if running."""
    global _model_map_poller, _model_map_poller_stop
    if _model_map_poller_stop is not None:
        _model_map_poller_stop.set()
    if _model_map_poller is not None and not _model_map_poller.ready():
        _model_map_poller.join(timeout=2)
    _model_map_poller = None
    _model_map_poller_stop = None


def model_map_status():
    """Counts & an age from the map we have, for /health/models: memory
    only, no endpoint asked, & nothing that names one (public)."""
    built = bool(_model_map_refreshed_at)
    listing = {url for copies in MODEL_ENDPOINTS.values() for _, url in copies}
    return {
        "built": built,
        "endpoints": len(ENDPOINTS),
        "endpoints_listing": len(listing),
        "models": len(MODEL_CLIENT_MAP),
        # Image models draw, they never chat (generate_image).
        "chat_models": sum(1 for m in MODEL_CLIENT_MAP if not is_image_model(m)),
        "age_seconds": (
            max(0, int(time.time() - _model_map_refreshed_at)) if built else None
        ),
    }


@app.route("/models", methods=["GET"])
def get_models():
    """Our model list, at once, from the map we have. A map older than
    ENDPOINT_HEALTH_TTL is refreshed in the background (one refresh at a
    time), dropping endpoints that went down & picking up ones that
    recovered without a restart: a page never waits on a dead endpoint's
    timeout for its picker (1.5 s with two down, 2026-11-10). Only a map
    never built (OPENCOMPLETION_SKIP_MODEL_MAP) is built while we wait."""
    global _model_map_building
    if not _model_map_refreshed_at:
        if _model_map_refresh is not None and not _model_map_refresh.ready():
            _model_map_refresh.join()
        elif _model_map_building is not None:
            _model_map_building.wait()
        else:
            from gevent.event import Event

            _model_map_building = Event()
            try:
                refresh_model_map()
            finally:
                _model_map_building.set()
                _model_map_building = None
    else:
        refresh_stale_model_map()
    return jsonify({"models": list(MODEL_CLIENT_MAP.keys())})


@app.route("/vision", methods=["GET"])
def get_vision_status():
    """Return vision model availability status."""
    vision_models = [m for m in MODEL_CLIENT_MAP.keys() if is_vision_model(m)]
    return jsonify(
        {
            "available": len(vision_models) > 0,
            "models": vision_models,
            "default": vision_models[0] if vision_models else None,
        }
    )


VISION_THROTTLE = Throttle("OPENCOMPLETION_VISION_LIMIT", default=(60, 600))
DESCRIBE_PROMPT = "Describe this image in one brief sentence for use as alt text."
DESCRIBE_IMAGE = re.compile(r"data:image/[\w.+-]+;base64,[A-Za-z0-9+/=\s]+\Z")


@app.route("/vision/describe", methods=["POST"])
def describe_image():
    """Alt text for an image, from a vision model. Each call spends a model
    ask, so it is limited per address; the image is its bytes (a base64
    data URL, what 2-vision.js sends), never an address for our model's
    server to go & fetch; the prompt is ours."""
    refused = too_many(VISION_THROTTLE, "image descriptions")
    if refused:
        return refused

    data = request.get_json(silent=True)
    image_url = data.get("image") if isinstance(data, dict) else None
    if not isinstance(image_url, str) or not DESCRIBE_IMAGE.match(image_url):
        return jsonify({"error": "Missing 'image' field (base64 data URL)"}), 400
    if len(image_url) > max_upload_bytes() * 4 // 3 + 100:
        return jsonify({"error": "That image is too large"}), 413

    prompt = DESCRIBE_PROMPT
    vision_models = [m for m in MODEL_CLIENT_MAP.keys() if is_vision_model(m)]
    model_name = data.get("model") or (vision_models[0] if vision_models else None)

    if not isinstance(model_name, str) or model_name not in vision_models:
        return jsonify({"error": "Not a vision model"}), 400

    try:
        client = get_client_for_model(model_name)
        response = create_completion_skip_thinking(
            client,
            model=model_name,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                }
            ],
            max_tokens=150,
            temperature=0.3,
        )
        description = strip_reasoning(response.choices[0].message.content.strip())
        return jsonify({"description": description, "model": model_name})
    except Exception as e:
        print(f"[Vision] describe failed on {model_name}: {e}")
        return jsonify({"error": "Could not describe that image"}), 502


@app.errorhandler(413)
def body_too_large(error):
    return jsonify({"error": "That request is too large"}), 413


def missing_page(heading, detail, status):
    """A page that says what is missing & offers a way on, in our shell
    (themes, a phone's viewport), never a bare line of text."""
    return render_template("not_found.html", heading=heading, detail=detail), status


@app.errorhandler(404)
def page_not_found(error):
    # Our API & files answer scripts: they keep their own short replies.
    if request.path.startswith(("/api/", "/attachments/", "/static/")):
        return error
    return missing_page(
        "Nothing here", "No page lives at this address. It may have moved.", 404
    )


@app.route("/chat/<room_name>")
def chat(room_name):
    user = auth.get_current_user()

    # Get or create the room
    room = Room.query.filter_by(name=room_name).first()

    # A room that doesn't exist yet is created in get_room() when someone
    # joins, so only a name that may become a room gets a chat page.
    if room is None and not valid_room_name(room_name):
        return missing_page(
            "No such room",
            "A room's name is up to 64 lowercase letters, numbers, - or _, "
            "starting with a letter or number.",
            404,
        )

    # Check if they're trying to access a private room they don't own
    if room_access_denied(room, user):
        return missing_page(
            "This is someone's solo chat",
            "Only its owner can open it. If it is yours, sign in.",
            403,
        )

    # A guest opening a room that doesn't exist yet makes it when they join:
    # give this browser its key now, since a socket can't write our cookie
    # (on_join's auth.mark_new_room reads it from the session it connected with).
    if room is None and not user:
        auth.guest_room_key(create=True)

    # Use authenticated user's display name, or None (will prompt on client side)
    username = user.display_name if user else None

    # Generate Open Graph metadata for social sharing
    og_image = None
    og_description = "A chat room on OpenCompletion"
    og_title = f"{room_name} - OpenCompletion"

    if room:
        # Try to get first image from messages
        og_image = extract_first_image_for_og(room.id)
        og_description = generate_og_description(room)
        if room.title:
            og_title = f"{room.title} - OpenCompletion"

    # Pass username, rooms, room (current room), and user into the template
    return render_template(
        "chat.html",
        room_name=room_name,
        current_room=room,
        username=username,
        user=user,
        og_title=og_title,
        og_description=og_description,
        og_image=og_image,
        base_guidance=tools.GUIDANCE,
        may_retitle_room=may_retitle,
    )


def resolve_username(claimed):
    """The name a socket event may post under.

    A signed-in person always posts as their own display name, whatever the
    client sent (defensively guarded if it collides with `system` or a model
    id). A guest picks any name except a registered display name, `system` or
    a model's name (those mark messages as system/assistant turns in model
    prompts); a clash gets " (guest)" appended so it stays visible. Commas are
    dropped because rooms store their user lists as CSV.
    """
    reserved = (
        {n.lower() for n in SYSTEM_USERS}
        | {n.lower() for n in bedrock.models()}
        | {"system"}
    )
    user = auth.get_current_user()
    if user:
        display = str(user.display_name or "").replace(",", " ").strip()[:50] or "user"
        if display.lower() in reserved:
            return f"{display} (user)"
        return display
    name = str(claimed or "").replace(",", " ").strip()[:50] or "guest"
    lowered = name.lower()
    taken = User.query.filter(db.func.lower(User.display_name) == lowered).first()
    if lowered in reserved or taken:
        return f"{name} (guest)"
    return name


# Handle user joining a room
def resume_interrupted_replies():
    """After a restart, pick up every reply that was waiting on a delegate
    (Message.resume_state): uncloseai-cli ran on in its sandbox, so the
    reply reattaches to the run, shows it live again (Stop included) &
    carries on when it ends (fox, 2026-10-31). Returns how many."""
    with app.app_context():
        # A deleted or superseded reply is gone: nobody watches it, so it is
        # not resumed.
        waiting = Message.query.filter(
            Message.resume_state.isnot(None),
            Message.deleted_at.is_(None),
            Message.superseded_by_id.is_(None),
        ).all()
        jobs = []
        for message in waiting:
            room = db.session.get(Room, message.room_id)
            try:
                state = json.loads(message.resume_state)
            except ValueError:
                state = None
            if room is None or not isinstance(state, dict) or not state.get("calls"):
                message.resume_state = None
                continue
            jobs.append((room.name, dict(state, message_id=message.id)))
        db.session.commit()
    for room_name, state in jobs:
        print(f"[INFO] resuming reply {state['message_id']} in {room_name}")
        gevent.spawn(
            stoppable_reply,
            chat_gpt,
            state.get("username") or "guest",
            room_name,
            model_name=state.get("model_name"),
            enable_thinking=bool(state.get("enable_thinking")),
            tool_context=tools.ToolContext(email=state.get("email")),
            resume=state,
        )
    return len(jobs)


def trail_as_of_now(saved, room_name, resuming=False):
    """A message's saved tool lines for history. A line saved while running
    is only still running if a reply streams in its room now: one a restart
    (a deploy) cut off said "running" forever, with no Stop & no updates
    (fox, 2026-10-31), so it reads as interrupted instead."""
    if not saved:
        return None
    trail = json.loads(saved)
    # A reply holding a checkpoint is being (or about to be) resumed.
    if streaming_replies.get(room_name) or resuming:
        return trail
    for entry in trail:
        if isinstance(entry, dict) and entry.get("status") == "running":
            entry["status"] = "error"
            entry["error"] = "interrupted: the server restarted while it ran"
    return trail


def _int_id(value):
    """Parse a positive integer message id, rejecting booleans and non-numeric types."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


@socketio.on("join")
def on_join(data):
    if not isinstance(data, dict):
        return
    room_name = data.get("room_name")
    if not isinstance(room_name, str) or not room_name:
        return
    user = auth.get_current_user()
    existing = Room.query.filter_by(name=room_name).first()
    if existing is None and not valid_room_name(room_name):
        return
    if room_access_denied(existing, user):
        emit("access_denied", {"room_name": room_name}, room=request.sid)
        return
    username = resolve_username(data.get("username"))
    if existing is None:
        if new_room_refused():
            return
        # A room this join made (a /chat/<name> typed in) is its maker's:
        # theirs signed in, else this browser's (auth.mark_new_room). Insert
        # directly so a concurrent creator wins atomically and a loser never
        # claims or enters a room it cannot access.
        room = Room(name=room_name)
        auth.mark_new_room(room, user)
        db.session.add(room)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            room = Room.query.filter_by(name=room_name).first()
            if room is None:
                return
            if room_access_denied(room, user):
                emit("access_denied", {"room_name": room_name}, room=request.sid)
                return
    else:
        room = existing

    # Add the user to the active users list
    room.add_user(username)

    # Tell this client the name it really posts under (see resolve_username).
    emit("your_username", {"username": username}, room=request.sid)

    # Upsert session data in the database (leave old room cleanly if switching)
    prev_session = UserSession.query.filter_by(session_id=request.sid).first()
    if prev_session is not None:
        old_room_name = prev_session.room_name
        old_username = prev_session.username
        if old_room_name != room_name:
            old_room = Room.query.filter_by(name=old_room_name).first()
            if old_room is not None:
                old_room.remove_user(old_username)
                emit(
                    "active_users",
                    {
                        "active_users": old_room.get_active_users(),
                        "inactive_users": old_room.get_inactive_users(),
                    },
                    room=old_room.name,
                    include_self=False,
                )
            leave_room(old_room_name)
        elif old_username and old_username != username:
            other = UserSession.query.filter(
                UserSession.room_id == room.id,
                UserSession.username == old_username,
                UserSession.session_id != request.sid,
            ).first()
            if other is None:
                room.remove_user(old_username)
        prev_session.username = username
        prev_session.room_name = room_name
        prev_session.room_id = room.id
    else:
        user_session = UserSession(
            session_id=request.sid,
            username=username,
            room_name=room_name,
            room_id=room.id,
        )
        db.session.add(user_session)
    db.session.commit()

    # Emit the active and inactive users list to the new joiner
    emit(
        "active_users",
        {
            "active_users": room.get_active_users(),
            "inactive_users": room.get_inactive_users(),
        },
        room=request.sid,
    )

    # Emit the active and inactive users list to everyone in the room
    emit(
        "active_users",
        {
            "active_users": room.get_active_users(),
            "inactive_users": room.get_inactive_users(),
        },
        room=room_name,
        include_self=False,
    )

    # This makes the client start listening for new events for this room.
    join_room(room_name)
    # From here on this client hears the room: our home page's first message
    # waits for this before it is sent (static/js/chat/3-room.js).
    emit("joined", {"room_name": room_name}, room=request.sid)
    # Joining mid-reply shows Stop; a client back after its reply ended
    # hears zero & drops a Stop it would otherwise keep forever.
    emit_streaming(room_name, to=request.sid)

    # update the title bar with the proper room title, if it exists for just this new client.
    if room.title:
        socketio.emit("update_room_title", {"title": room.title}, room=request.sid)

    # Fetch previous messages from the database in chronological order
    previous_messages = Message.visible(room.id).order_by(Message.id).all()

    # Send the history of messages only to the newly connected client.
    for message in previous_messages:
        payload = {**history_entry(message, room_name), "streaming": False}
        # A reply streaming right now: its words, thinking & tool lines as
        # of this instant, from memory. This client is already in the room
        # (join_room above) & nothing yields between this read & the emit,
        # so every chunk before it is in here & every chunk after follows:
        # the page ends with exactly our text.
        live = live_replies.get(message.id)
        if live is not None:
            payload.update(live.snapshot())
        emit("previous_messages", payload, room=request.sid)
    # Messages deleted lately, each a line offering Restore in its place
    # (our page puts it there by id): who wrote it & who deleted it, never
    # its words.
    for marker in deleted_markers(room):
        emit("message_deleted", marker, room=request.sid)

    # A room whose replies came before titling (or whose title call failed)
    # still shows its slug in every sidebar: title it in the background,
    # never holding up this join.
    if (
        room.title is None
        and len(previous_messages) >= TITLE_MIN_MESSAGES
        and _should_auto_title(room.name)
    ):
        gevent.spawn(title_untitled_room, room.name)

    # commit session & active user list to database.
    db.session.commit()

    # Who came & went, as presence events, not chat lines: each join &
    # reconnect left "x has joined the room." & a token estimate in the
    # chat, piling up (fox, 2026-11-01). The others' pages fold them into
    # one line; the joiner hears its room's size as a stat, not a message.
    emit(
        "presence",
        {"username": username, "action": "joined"},
        room=room.name,
        include_self=False,
    )
    emit_room_stats(room, to=request.sid)


def history_entry(message, room_name):
    """A stored message as our page draws it from history (on join, & when
    a deleted one is restored)."""
    return {
        "id": message.id,
        "username": message.username,
        "content": message.content,
        # A model's reply can be forked from (static/js/chat/5-messages.js).
        "from_model": is_system_user(message.username) and message.username != "system",
        # Edited & resent: its pager shows what it replaced.
        "versions": message.version_count(),
        "created_at": message.created_at,
        "thinking": message.thinking,
        "tools": trail_as_of_now(
            message.tool_trail, room_name, resuming=bool(message.resume_state)
        ),
    }


DEFAULT_DELETED_RETENTION_HOURS = 24


def deleted_retention_s():
    """OPENCOMPLETION_DELETED_RETENTION_HOURS (24; 0 = never) in seconds:
    how long a deleted message shows as a line offering Restore. Past it
    the row is still kept, hidden for good."""
    hours = _env_float(
        "OPENCOMPLETION_DELETED_RETENTION_HOURS", DEFAULT_DELETED_RETENTION_HOURS
    )
    return max(0, int(hours * 3600))


def restorable(message):
    """Whether a deleted message is still inside its Restore window."""
    window = deleted_retention_s()
    return bool(
        window
        and message.deleted_at is not None
        and message.deleted_at >= int(time.time()) - window
    )


def deleted_marker(message_id, author, deleted_by):
    """What a room hears of a deleted message: never its words."""
    return {
        "message_id": message_id,
        "username": author,
        "deleted_by": deleted_by,
        "restorable": True,
    }


def deleted_markers(room):
    """Markers for a room's messages deleted inside the Restore window,
    oldest first; ones an Edit & resend replaced since are left out."""
    window = deleted_retention_s()
    if not window:
        return []
    rows = (
        db.session.query(Message.id, Message.username, Message.deleted_by)
        .filter(
            Message.room_id == room.id,
            Message.superseded_by_id.is_(None),
            Message.deleted_at >= int(time.time()) - window,
        )
        .order_by(Message.id)
        .all()
    )
    return [deleted_marker(*row) for row in rows]


def emit_room_stats(room, to=None):
    """The conversation's size (its visible messages' tokens) in the room
    controls: to one joiner, else to everyone in the room after a message,
    a reply, an edit or a delete (it was sent on join only & went stale)."""
    try:
        tokens = sum(
            m.count_tokens() or 0
            for m in Message.visible(room.id).all()
            if not m.is_base64_image()
        )
        db.session.commit()  # counts made now are kept
        stats = {"tokens": tokens}
        stats.update(next_reply_size(room))
    except Exception as e:  # noqa: BLE001 — a stat never breaks the chat
        db.session.rollback()
        print(f"[WARN] room stats for {room.name}: {e}")
        return
    socketio.emit("room_stats", stats, room=to or room.name)


def next_reply_size(room):
    """What the next reply sends its model (the one that answered last, else
    the default's): its history (the room's latest messages, their tools
    rebuilt) in tokens, against the model's window, when that is known. The room's own total is no measure of fullness: a
    reply reads only its latest messages, faded to fit (fox, 2026-11-07: a
    102-message room read as full at ~55k of 64k while a reply sent 17.8k)."""
    model_names = list(set(SYSTEM_USERS) | set(bedrock.models()))
    last = (
        Message.visible(room.id)
        .filter(Message.username.in_(model_names))
        .order_by(Message.id.desc())
        .first()
    )
    model = last.username if last else None
    if not model and DEFAULT_MODEL.startswith("MODEL_"):
        model = _model_for_num(DEFAULT_MODEL.split("_")[1])
    learned = CONTEXT_WINDOWS.get(model)
    if not learned:
        return {}
    window, per_token = learned
    is_bare = bare_model(model)
    room_id, history = reply_history(
        room.name, model, bare=is_bare, probe=False, fetch_external=False
    )
    if room_id is None:
        return {}
    if not is_bare:
        brief = room_brief_message(room.instructions)
        if brief is not None:
            history.insert(0, brief)
    budget = _fade_budget(window)
    if budget is None:
        budget = window
    history, _ = fade.fit(history, None, budget, per_token)
    return {"next": fade.tokens(history, None, per_token), "window": window}


# Handle user leaving a room
@socketio.on("disconnect")
def on_disconnect():
    sid = request.sid
    tools.abandon(sid)  # a tool waiting on this browser hears now
    user_session = UserSession.query.filter_by(session_id=sid).first()

    if user_session:
        room_name = user_session.room_name
        username = user_session.username
        room = Room.query.filter_by(name=room_name).first()
        leave_room(room_name)
        if room is not None:
            room.remove_user(username)
            # Broadcast to all clients in the room that a user has left the room.
            # Emit the active and inactive users list to everyone in the room
            emit(
                "active_users",
                {
                    "active_users": room.get_active_users(),
                    "inactive_users": room.get_inactive_users(),
                },
                room=room.name,
                include_self=False,
            )
            emit(
                "presence",
                {"username": username, "action": "left"},
                room=room.name,
                include_self=False,
            )
        # Remove session data from the database
        db.session.delete(user_session)
        db.session.commit()


# Messages that cost a model call, per client: a reply, an aside, an
# activity's grading. OPENCOMPLETION_MESSAGE_LIMIT, "count/seconds".
MESSAGE_THROTTLE = Throttle("OPENCOMPLETION_MESSAGE_LIMIT", default=(60, 600))


# Answers to a room's running activity (each is graded by a model), per
# client. Far looser than messages: a class plays one from a single
# address & every learner there answers, yet a loop must still end.
ACTIVITY_THROTTLE = Throttle("OPENCOMPLETION_ACTIVITY_LIMIT", default=(300, 600))

# Commands that ask a model whatever model is picked.
MODEL_COMMANDS = ("/title new", "/activity info")
# Every slash command dispatch_message recognizes, in matching order.
SLASH_COMMANDS = (
    "/help",
    "/activity cancel",
    "/activity info",
    "/activity metadata",
    "/activity",
    "/title new",
    "/cancel",
)


def _first_slash_command(message):
    """The first slash command line dispatch_message would act on: (prefix, line),
    or (None, None) when no line starts with a known command."""
    for line in str(message or "").splitlines():
        for cmd in SLASH_COMMANDS:
            if line.startswith(cmd):
                return cmd, line
    return None, None


def in_an_activity(room):
    return ActivityState.query.filter_by(room_id=room.id).first() is not None


# Maximum distinct models a single multi-model compare message may invoke.
MAX_COMPARE_MODELS = 3


def _normalize_requested_models(data):
    """Normalize `models` (compare list, capped at MAX_COMPARE_MODELS) or
    single `model` from a message payload into a non-empty list of distinct
    model names (or `["None"]` for people-only)."""
    if not isinstance(data, dict):
        return ["None"]
    raw_models = data.get("models")
    if isinstance(raw_models, list) and raw_models:
        picked = []
        for item in raw_models:
            if not isinstance(item, str):
                continue
            name = item.strip()
            if not name or name == "None" or name in picked:
                continue
            picked.append(name)
            if len(picked) >= MAX_COMPARE_MODELS:
                break
        if picked:
            return picked
    model = data.get("model", "None")
    if not isinstance(model, str):
        return ["None"]
    name = model.strip()
    return [name] if name else ["None"]


def _is_configured_model(model):
    """True when `model` is a configured chat, Bedrock, or image model."""
    if not isinstance(model, str):
        return False
    name = model.strip()
    if not name or name == "None":
        return False
    if name in MODEL_CLIENT_MAP or bedrock.allowed(name):
        return True
    if is_image_model(name) and (
        endpoints_for_model(name) or get_client_for_model(name) is not None
    ):
        return True
    return False


def spends_a_model_call(room, models):
    """True when a message to `room` is one our message limit counts: a
    model is picked to answer it. People talking to people (model "None")
    are never limited, & an answer to a room's running activity counts
    against ACTIVITY_THROTTLE instead (handle_message)."""
    if room is not None and in_an_activity(room):
        return False
    if isinstance(models, str):
        models = [models]
    return any(
        model not in (None, "None")
        and not (isinstance(model, str) and not model.strip())
        for model in models
    )


def refused_over(throttle, what, a_message=False):
    """Count one action for this socket's client. Over its limit, tell
    that socket alone how long to wait (a socket event has no response to
    carry a 429) & answer True: our caller does nothing more. a_message:
    what was refused is the words just sent, so our page puts them back
    in its box (`refused`, composer.js giveBack)."""
    over = over_limit(throttle, what)
    if not over:
        return False
    notice = {"id": notice_id(), "content": f"_{over[0]}_"}
    if a_message:
        notice["refused"] = True
    emit("chat_message", notice, room=request.sid)
    return True


def message_refused():
    return refused_over(MESSAGE_THROTTLE, "messages to models", a_message=True)


def new_room_refused():
    return refused_over(ROOM_THROTTLE, "new rooms")


def message_limit_error(room, message, models, is_aside=False):
    """Count `message` (and its distinct non-None `models`) against the
    throttle it spends from. Returns an error string when refused, else None."""
    cmd, _ = _first_slash_command(message)
    if is_aside or cmd in MODEL_COMMANDS:
        over = over_limit(MESSAGE_THROTTLE, "messages to models")
        return over[0] if over else None
    if cmd is not None:
        return None
    if room is not None and in_an_activity(room):
        over = over_limit(ACTIVITY_THROTTLE, "activity answers")
        return over[0] if over else None
    if isinstance(models, str):
        models = [models]
    asked = list(
        dict.fromkeys(
            m.strip() if isinstance(m, str) else m
            for m in models
            if m not in (None, "None") and not (isinstance(m, str) and not m.strip())
        )
    )
    for _ in asked:
        over = over_limit(MESSAGE_THROTTLE, "messages to models")
        if over:
            return over[0]
    return None


def over_a_message_limit(room, message, models, is_aside):
    """Count this message against the limit it spends from; True when it
    is refused (its sender was told). A slash command in an activity's
    room is a command, never an answer."""
    model_list = list(models) if isinstance(models, (list, tuple, set)) else [models]
    err = message_limit_error(room, message, model_list, is_aside=is_aside)
    if not err:
        return False
    emit(
        "chat_message",
        {"id": notice_id(), "content": f"_{err}_", "refused": True},
        room=request.sid,
    )
    return True


@socketio.on("chat_message")
def handle_message(data):
    if not isinstance(data, dict):
        return
    room_name = data.get("room_name")
    raw_message = data.get("message")
    if (
        not isinstance(room_name, str)
        or not room_name
        or not isinstance(raw_message, str)
    ):
        return
    message = raw_message.strip()
    if not message:
        return
    models = _normalize_requested_models(data)
    existing = Room.query.filter_by(name=room_name).first()
    if existing is None and not valid_room_name(room_name):
        return
    user = auth.get_current_user()
    if room_access_denied(existing, user):
        return
    username = resolve_username(data.get("username"))
    is_aside = bool(re.match(r"/btw(\s|$)", message))
    if over_a_message_limit(existing, message, models, is_aside):
        return  # neither stored nor dispatched
    if is_aside:
        # An aside is never stored: no reply reads it (aside.py).
        ask_aside(room_name, username, message, models[0])
        return
    if existing is None and new_room_refused():
        return
    room = existing
    if room is None:
        room = Room(name=room_name)
        auth.mark_new_room(room, user)
        db.session.add(room)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            room = Room.query.filter_by(name=room_name).first()
            if room is None or room_access_denied(room, user):
                return

    new_message = Message(
        username=username,
        content=message,
        room_id=room.id,
    )
    db.session.add(new_message)

    # Update room's updated_at timestamp (Unix epoch). time.time() is the
    # real epoch; the old utcnow().timestamp() read a UTC clock as local
    # time & skewed rooms by the server's UTC offset.
    room.updated_at = int(time.time())
    db.session.add(room)

    db.session.commit()
    chain.append(
        room.id,
        room.name,
        "user",
        messageId=new_message.id,
        username=username,
        contentSha256=chain.sha256_text(new_message.content),
    )

    emit(
        "chat_message",
        {
            "id": new_message.id,
            "username": username,
            "content": message,
            "created_at": new_message.created_at,
        },
        room=room.name,
    )
    emit_room_stats(room)

    dispatch_message(
        room,
        username,
        message,
        models,
        data.get("enable_thinking", True),
        tool_context=tools.context(request.sid, user, bare=data.get("bare") is True),
        message_id=new_message.id,
        is_owner=auth.may_remove(room, user),
        can_retitle=may_retitle(room, user),
    )


@socketio.on("ask_another_model")
def handle_ask_another_model(data):
    """Ask a different model to reply to the room's current conversation
    without storing a duplicate user message."""
    if not isinstance(data, dict):
        return
    room_name = data.get("room_name")
    raw_model = data.get("model")
    if not isinstance(room_name, str) or not room_name.strip():
        emit("message_refused", {"error": "Missing room name."}, room=request.sid)
        return
    room_name = room_name.strip()
    model = raw_model.strip() if isinstance(raw_model, str) else ""
    if not model or model == "None":
        emit("message_refused", {"error": "Pick a model to ask."}, room=request.sid)
        return

    user = auth.get_current_user()
    room = Room.query.filter_by(name=room_name).first()
    if room is None or room_access_denied(room, user):
        emit("message_refused", {"error": "Cannot access this room."}, room=request.sid)
        return

    if in_an_activity(room):
        emit(
            "message_refused",
            {"error": "Cannot ask another model while an activity is running."},
            room=request.sid,
        )
        return

    if not _is_configured_model(model):
        emit(
            "message_refused",
            {"error": f"Model {model} is not configured on this server."},
            room=request.sid,
        )
        return

    if _inflight_replies.get((room_name, model), 0) > 0:
        emit(
            "message_refused",
            {"error": f"{model} is already replying in this room."},
            room=request.sid,
        )
        return

    if Message.visible(room.id).first() is None:
        emit(
            "message_refused",
            {"error": "There are no messages in this room yet."},
            room=request.sid,
        )
        return

    image_prompt = None
    if is_image_model(model) and not bedrock.allowed(model):
        for msg in Message.visible(room.id).order_by(Message.id.desc()).limit(50).all():
            if not is_system_user(msg.username) and (msg.content or "").strip():
                image_prompt = msg.content.strip()
                break
        if not image_prompt:
            emit(
                "message_refused",
                {"error": "No user prompt found in this room for image generation."},
                room=request.sid,
            )
            return

    limit_err = message_limit_error(room, "", [model], is_aside=False)
    if limit_err:
        emit("message_refused", {"error": limit_err}, room=request.sid)
        return

    joined = UserSession.query.filter_by(
        session_id=request.sid, room_id=room.id
    ).first()
    username = (
        joined.username
        if joined and joined.username
        else resolve_username(data.get("username"))
    )
    enable_thinking = bool(data.get("enable_thinking", True))
    bare = data.get("bare") is True
    tool_context = tools.context(request.sid, user, bare=bare)

    emit(
        "chat_message",
        {
            "id": notice_id("processing"),
            "content": "<span id='processing'>Processing...</span>",
        },
        room=room.name,
    )
    if is_image_model(model) and not bedrock.allowed(model):
        gevent.spawn(generate_image, room_name, image_prompt, username, model)
    elif bedrock.allowed(model):
        _spawn_reply(chat_claude, username, room_name, model_name=model, bare=bare)
    else:
        _spawn_reply(
            chat_gpt,
            username,
            room_name,
            model_name=model,
            enable_thinking=enable_thinking,
            tool_context=tool_context,
        )


def dispatch_message(
    room,
    username,
    message,
    models,
    enable_thinking=True,
    tool_context=None,
    message_id=None,
    is_owner=False,
    can_retitle=None,
):
    """What a posted message sets off: a slash command, the room's running
    activity, or a reply from each of `models` ("None" = people only).
    `is_owner` (auth.may_remove for whoever posted it) opens what only a
    room's owner may ask for.
    `tool_context` (tools.context: the asker's socket & sign in) decides
    which tools a reply may call; None offers none. A model already
    replying in this room takes the message (`message_id`, stored) into
    that reply instead (steer_running_reply)."""
    room_name = room.name
    cmd, command = _first_slash_command(message)
    if cmd == "/help" and command.startswith("/help"):
        socketio.emit(
            "chat_message",
            {"id": notice_id(), "username": "System", "content": HELP_MESSAGE},
            room=room_name,
        )
        return
    if cmd == "/activity cancel" and command.startswith("/activity cancel"):
        gevent.spawn(activity.cancel_activity, room_name, username)
        return
    if cmd == "/activity info" and command.startswith("/activity info"):
        gevent.spawn(activity.display_activity_info, room_name, username)
        return
    if cmd == "/activity metadata" and command.startswith("/activity metadata"):
        # A game's hidden state (a vault's code, an enemy fleet): shown
        # to the whole room, so only its owner may ask.
        if not is_owner:
            socketio.emit(
                "chat_message",
                {
                    "id": notice_id(),
                    "username": "System",
                    "content": "_`/activity metadata` is for this room's owner._",
                },
                room=room_name,
            )
            return
        gevent.spawn(activity.display_activity_metadata, room_name, username)
        return
    if cmd == "/activity" and command.startswith("/activity"):
        activity_path = command[len("/activity") :].strip()
        if not activity_path:
            socketio.emit(
                "chat_message",
                {
                    "id": notice_id(),
                    "username": "System",
                    "content": "_Usage: `/activity <path>`_",
                },
                room=room_name,
            )
            return
        gevent.spawn(activity.start_activity, room_name, activity_path, username)
        return
    if cmd == "/title new" and command.startswith("/title new"):
        allowed = (
            can_retitle
            if can_retitle is not None
            else (room.owner_id is None or is_owner)
        )
        if not allowed:
            socketio.emit(
                "chat_message",
                {
                    "id": notice_id(),
                    "username": "System",
                    "content": "_Only this chat's owner can rename it._",
                },
                room=room_name,
            )
            return
        gevent.spawn(generate_new_title, room_name, username)
        return
    if cmd == "/cancel" and command.startswith("/cancel"):
        gevent.spawn(cancel_generation, room_name)
        return

    activity_state = ActivityState.query.filter_by(room_id=room.id).first()
    if activity_state:
        gevent.spawn(
            activity.handle_activity_response,
            room_name,
            message,
            username,
            models[0] if models else "None",
        )
        return

    bare = bool(tool_context and tool_context.bare)
    seen_models = set()
    for model in models:
        if isinstance(model, str):
            model = model.strip() or "None"
        if model in (None, "None") or model in seen_models:
            continue
        seen_models.add(model)
        if steer_running_reply(
            room_name, model, message_id, message, username, tool_context
        ):
            continue
        if is_image_model(model) and not bedrock.allowed(model):
            if not endpoints_for_model(model) and get_client_for_model(model) is None:
                socketio.emit(
                    "chat_message",
                    {
                        "id": notice_id(),
                        "content": f"_Image model {model} is not configured on this server._",
                    },
                    room=room.name,
                )
                continue
            emit(
                "chat_message",
                {
                    "id": notice_id("processing"),
                    "content": "<span id='processing'>Processing...</span>",
                },
                room=room.name,
            )
            gevent.spawn(generate_image, room_name, message, username, model)
            continue
        key = (room_name, model)
        if _inflight_replies.get(key, 0) > 0:
            if message_id is not None:
                _queue_pending_reply(
                    room_name,
                    model,
                    message_id,
                    message,
                    username,
                    enable_thinking,
                    tool_context,
                )
            continue
        emit(
            "chat_message",
            {
                "id": notice_id("processing"),
                "content": "<span id='processing'>Processing...</span>",
            },
            room=room.name,
        )
        # elif: a Claude model once also fell through to chat_gpt, so two
        # replies streamed for one message.
        if bedrock.allowed(model):
            _spawn_reply(chat_claude, username, room_name, model_name=model, bare=bare)
        else:
            # Every other chat model answers through an OpenAI-compatible client
            _spawn_reply(
                chat_gpt,
                username,
                room_name,
                model_name=model,
                enable_thinking=enable_thinking,
                tool_context=tool_context,
            )


def ask_aside(room_name, username, message, model):
    """`/btw <question>`: shown to the room as an aside, answered beside
    any running reply (answer_aside), stored nowhere."""
    question = message[len("/btw") :].strip()
    if not question:
        emit(
            "chat_message",
            {"id": notice_id(), "content": "_Usage: `/btw <question>`_"},
            room=request.sid,
        )
        return
    socketio.emit(
        "chat_message",
        {
            "id": notice_id("aside"),
            "username": username,
            "content": message,
            "aside": True,
        },
        room=room_name,
    )
    gevent.spawn(answer_aside, room_name, question, model)


def running_reply(room_name, model):
    """The reply streaming in room_name an aside is about: model's, else
    the newest one, else None."""
    running = [r for r in live_replies.values() if r.room_name == room_name]
    for reply in running:
        if model in reply.asked_as:
            return reply
    return running[-1] if running else None


def aside_now(room_name):
    """Every reply running in room_name, in words: what each is doing &
    what was sent to it unread; None when none is."""
    said = []
    for reply in [r for r in live_replies.values() if r.room_name == room_name]:
        said.append(
            aside.running_now(
                reply.model_name,
                time.monotonic() - reply.started_at,
                reply.buffer[reply.round_start :],
                reply.shown_trail,
            )
        )
        waiting = [(e[2], e[1]) for e in reply.steering if reply.still_said(e[0])]
        said.append(aside.waiting(waiting))
    return "\n\n".join(part for part in said if part) or None


def aside_facts(room_name):
    """What an aside knows of a chat besides its conversation: the room &
    who is in it, its running activity (as learners see it) & its
    sandbox. Each part best effort: one that fails is left out."""
    from models import Sandbox

    facts = []
    with app.app_context():
        room = Room.query.filter_by(name=room_name).first()
        if room is None:
            return facts
        try:
            people = {
                s.username
                for s in UserSession.query.filter_by(room_id=room.id).all()
                if s.username
            }
            facts.append(
                aside.room_facts(
                    room.title,
                    room.is_private,
                    people,
                    Message.visible(room.id).count(),
                )
            )
        except Exception as e:  # noqa: BLE001 — an aside answers without it
            print(f"[WARN] aside: room facts skipped: {e}")
        try:
            state = ActivityState.query.filter_by(room_id=room.id).first()
            if state:
                content = activity.get_activity_content(state.s3_file_path)
                step = activity_engine.current_step(content, state) or {}
                facts.append(
                    aside.activity_facts(
                        activity_gallery.derive_title(state.s3_file_path, content),
                        state.section_id,
                        state.step_id,
                        step.get("question"),
                        state.attempts,
                        state.max_attempts,
                    )
                )
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] aside: activity facts skipped: {e}")
        try:
            sandbox = Sandbox.query.filter_by(room_id=room.id).first()
            if sandbox:
                last = sandbox.last_used_at
                facts.append(
                    aside.sandbox_facts(
                        sandbox.state,
                        f"{sandbox.created_at:%Y-%m-%d %H:%M} UTC",
                        (
                            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(last))
                            if last
                            else None
                        ),
                        bool(sandbox.delegate_session_id),
                        sandbox.model,
                    )
                )
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] aside: sandbox facts skipped: {e}")
    return facts


def answer_aside(room_name, question, model):
    """One ask, no tools & no thinking, of the running reply's model (else
    the picked one), over a copy of what that reply knows right now (its
    conversation & rounds so far), every reply running in the room & what
    the chat holds (aside_facts: room, activity, sandbox), else the room's
    history; the answer goes to the room as an aside & is kept nowhere."""
    reply = running_reply(room_name, model)
    try:
        if reply is not None:
            client, model_name = reply.openai_client, reply.model_name
            turns = list(reply.with_tools)
        elif model in (None, "None") or (isinstance(model, str) and not model.strip()):
            socketio.emit(
                "chat_message",
                {
                    "id": notice_id("aside"),
                    "content": "_Pick a model to ask an aside; nothing is replying here now._",
                    "aside": True,
                },
                room=room_name,
            )
            return
        else:
            client, model_name = get_openai_client_and_model(model)
            _, turns = reply_history(room_name, model_name)
        now = aside_now(room_name)
        ask = dict(chat_sampling(model_name), max_tokens=aside.MAX_TOKENS)
        response = create_completion_skip_thinking(
            client,
            model=model_name,
            messages=aside.messages(question, turns, now, aside_facts(room_name)),
            **ask,
        )
        answer = (strip_reasoning(response.choices[0].message.content) or "").strip()
        answer = answer or "_It had nothing to say._"
    except Exception as e:  # noqa: BLE001 — said in the room
        model_name = locals().get("model_name") or model
        answer = (
            f"_Could not answer this aside: {_safe_provider_error(e, 'answer_aside')}_"
        )
    socketio.emit(
        "chat_message",
        {
            "id": notice_id("aside"),
            "username": f"{model_name} (aside)",
            "content": answer,
            "aside": True,
        },
        room=room_name,
    )


def steer_running_reply(room_name, model, message_id, message, username, context):
    """A message sent while `model` is replying in this room joins that
    reply instead of starting one of its own beside it: the model reads it
    after its current tool round (ReplyStream.steer_turns), & one it can no
    longer read (its reply was already answering) is answered by one reply
    once it ends (follow_steering). Read mid-reply only when the reply runs
    no tool its sender could not call themselves, so nobody steers another
    person's sandbox, browser, code-run quota or our network; else it waits
    for that next reply. The reply that took it, or None: then it gets a
    reply of its own."""
    if message_id is None or context is None:
        return None
    for reply in list(live_replies.values()):
        if not getattr(reply, "steerable", True):
            continue
        if reply.room_name != room_name or model not in reply.asked_as:
            continue
        # Name & where it runs: a guest's search runs in their browser, an
        # egress user's on our network, & those are not one tool.
        own = tools.offered(dataclasses.replace(context, model=reply.model_name))
        readable = reply.offered_where.items() <= own.items()
        if readable and "browser" in reply.offered_where.values():
            owner_sid = getattr(reply.tool_context, "sid", None)
            if not owner_sid or context.sid != owner_sid:
                readable = False
        if readable and "unsandbox" in reply.offered_where.values():
            owner_addr = getattr(reply.tool_context, "address", None)
            owner_sid = getattr(reply.tool_context, "sid", None)
            owner_email = getattr(reply.tool_context, "email", None)
            if owner_addr or context.address:
                if context.address != owner_addr:
                    readable = False
            elif owner_email and context.email == owner_email:
                pass
            elif not owner_sid or context.sid != owner_sid:
                readable = False
        if reply.take_steer(message_id, message, username, context, readable):
            return reply
    return None


# At most this many messages wait on one reply; a delegate may run an hour.
STEER_QUEUE_MAX = 20
STEER_FORWARD_TRIES = 3


def follow_steering(reply, enable_thinking):
    """Messages a reply took but never read (steer_running_reply) get one
    reply of its model's after it, with the last sender's tools; they are
    in the room, so its history holds them all. Stop drops what waited
    when it was pressed (each is told so), never what was sent after: that
    is answered once the room's stopped replies have ended."""
    pending = reply.close_steering()
    stopped = reply.room_name in stop_requests
    if stopped:
        for dropped in (entry for entry in pending if not entry[5]):
            reply.emit_steered(dropped[0], "dropped")
        pending = [entry for entry in pending if entry[5]]
    if not pending:
        return
    with app.app_context():
        if Room.query.filter_by(name=reply.room_name).first() is None:
            return
    _, _, username, context = pending[-1][:4]
    for waiting in pending:
        reply.emit_steered(waiting[0], "answering")
    socketio.emit(
        "chat_message",
        {
            "id": notice_id("processing"),
            "content": "<span id='processing'>Processing...</span>",
        },
        room=reply.room_name,
    )
    if stopped:
        gevent.spawn(
            reply_once_stop_clears,
            chat_gpt,
            username,
            reply.room_name,
            model_name=reply.model_name,
            enable_thinking=enable_thinking,
            tool_context=context,
        )
    else:
        _spawn_reply(
            chat_gpt,
            username,
            reply.room_name,
            model_name=reply.model_name,
            enable_thinking=enable_thinking,
            tool_context=context,
        )


def reply_once_stop_clears(reply, username, room_name, **kwargs):
    """stoppable_reply, once the room's Stop is over: a reply begun while
    stop_requests still names its room would be stopped with the rest."""
    for _ in range(300):  # replies winding down; a minute at most
        if room_name not in stop_requests:
            break
        socketio.sleep(0.2)
    model_name = kwargs.get("model_name")
    key = (room_name, model_name) if model_name else None
    return stoppable_reply(reply, username, room_name, _inflight_key=key, **kwargs)


def _queue_pending_reply(
    room_name, model, message_id, message, username, enable_thinking, tool_context
):
    """Queue a stored user message that arrived while `(room_name, model)` had
    an in-flight reply not yet accepting steering (startup, chat_claude, or
    handoff). Bounded to STEER_QUEUE_MAX per (room, model)."""
    key = (room_name, model)
    queue = _pending_replies.setdefault(key, [])
    if any(entry["message_id"] == message_id for entry in queue):
        return
    if len(queue) >= STEER_QUEUE_MAX:
        queue.pop(0)
    queue.append(
        {
            "message_id": message_id,
            "message": message,
            "username": username,
            "enable_thinking": enable_thinking,
            "tool_context": tool_context,
            "after_stop": room_name in stop_requests,
        }
    )


def _clear_pending_replies(room_name, keep_after_stop=False):
    """Drop queued pending replies for `room_name` (all on delete, or pre-stop
    entries when Stop is pressed)."""
    for key in [k for k in _pending_replies if k[0] == room_name]:
        if keep_after_stop:
            kept = [e for e in _pending_replies.get(key, []) if e.get("after_stop")]
            if kept:
                _pending_replies[key] = kept
            else:
                _pending_replies.pop(key, None)
        else:
            _pending_replies.pop(key, None)


def _drain_pending_to_reply(reply, seen_ids=None):
    """Hand pending startup messages for `reply` into its steering queue (or
    discard ones `reply_history` already included)."""
    seen = seen_ids or set()
    for model_alias in list(reply.asked_as):
        key = (reply.room_name, model_alias)
        pending = _pending_replies.pop(key, None)
        if not pending:
            continue
        remaining = []
        for entry in pending:
            if entry["message_id"] in seen:
                continue
            if (
                reply.steerable
                and entry["tool_context"] is not None
                and steer_running_reply(
                    reply.room_name,
                    model_alias,
                    entry["message_id"],
                    entry["message"],
                    entry["username"],
                    entry["tool_context"],
                )
            ):
                continue
            remaining.append(entry)
        if remaining:
            _pending_replies[key] = remaining[-STEER_QUEUE_MAX:]


def _drain_pending_after_reply(key, stopped):
    """Spawn one follow-up reply for any messages queued while `key` was
    in-flight (e.g. during chat_claude or chat_gpt handoff)."""
    room_name, model = key
    if _inflight_replies.get(key, 0) > 0:
        return
    pending = _pending_replies.pop(key, None)
    if not pending:
        return
    if stopped:
        pending = [entry for entry in pending if entry.get("after_stop")]
    if not pending:
        return
    with app.app_context():
        if Room.query.filter_by(name=room_name).first() is None:
            return
        visible = []
        for entry in pending:
            msg = db.session.get(Message, entry["message_id"])
            if (
                msg is not None
                and msg.deleted_at is None
                and msg.superseded_by_id is None
            ):
                visible.append(entry)
        pending = visible
    if not pending:
        return
    # If another live reply for this (room, model) is already running (e.g. from
    # follow_steering), steer into it instead of spawning a duplicate reply.
    unsteered = []
    for entry in pending:
        if entry["tool_context"] is not None and steer_running_reply(
            room_name,
            model,
            entry["message_id"],
            entry["message"],
            entry["username"],
            entry["tool_context"],
        ):
            continue
        unsteered.append(entry)
    if not unsteered:
        return
    last = unsteered[-1]
    socketio.emit(
        "chat_message",
        {
            "id": notice_id("processing"),
            "content": "<span id='processing'>Processing...</span>",
        },
        room=room_name,
    )
    if bedrock.allowed(model):
        bare = bool(last["tool_context"] and last["tool_context"].bare)
        if room_name in stop_requests:
            gevent.spawn(
                reply_once_stop_clears,
                chat_claude,
                last["username"],
                room_name,
                model_name=model,
                bare=bare,
            )
        else:
            _spawn_reply(
                chat_claude, last["username"], room_name, model_name=model, bare=bare
            )
    else:
        if room_name in stop_requests:
            gevent.spawn(
                reply_once_stop_clears,
                chat_gpt,
                last["username"],
                room_name,
                model_name=model,
                enable_thinking=last["enable_thinking"],
                tool_context=last["tool_context"],
            )
        else:
            _spawn_reply(
                chat_gpt,
                last["username"],
                room_name,
                model_name=model,
                enable_thinking=last["enable_thinking"],
                tool_context=last["tool_context"],
            )


def stop_room(room_name):
    """Stop any in-flight streaming replies in `room_name` and clear queued
    pending replies. Only adds `room_name` to `stop_requests` when replies are
    actually streaming, avoiding unbounded leaks for idle deleted rooms."""
    _clear_pending_replies(room_name, keep_after_stop=False)
    for msg_id, r in list(live_replies.items()):
        if r.room_name == room_name:
            cancellation_requests[msg_id] = True
    if streaming_replies.get(room_name, 0) > 0:
        stop_requests.add(room_name)


def emit_streaming(room_name, to=None):
    """Tell a room (or one client) how many replies are streaming in it, so
    our Stop button shows while there is something to stop."""
    socketio.emit(
        "replies_streaming",
        {"count": streaming_replies.get(room_name, 0)},
        room=to or room_name,
    )


def _reserve_reply(room_name, inflight_key=None):
    streaming_replies[room_name] = streaming_replies.get(room_name, 0) + 1
    if inflight_key is not None:
        _inflight_replies[inflight_key] = _inflight_replies.get(inflight_key, 0) + 1
    emit_streaming(room_name)


def _release_reply(room_name, inflight_key=None):
    if inflight_key is not None:
        rem = _inflight_replies.get(inflight_key, 0) - 1
        if rem > 0:
            _inflight_replies[inflight_key] = rem
        else:
            _inflight_replies.pop(inflight_key, None)
    count = streaming_replies.get(room_name, 0) - 1
    if count > 0:
        streaming_replies[room_name] = count
    else:
        streaming_replies.pop(room_name, None)
        stop_requests.discard(room_name)
    emit_streaming(room_name)


def _spawn_reply(reply, username, room_name, **kwargs):
    """Reserve streaming/in-flight slots synchronously before spawning
    `stoppable_reply`, eliminating duplicate concurrent replies and zero-count
    handoff gaps. Releases immediately if gevent.spawn fails or is stubbed."""
    model_name = kwargs.get("model_name")
    key = (room_name, model_name) if model_name else None
    _reserve_reply(room_name, key)
    try:
        greenlet = gevent.spawn(
            stoppable_reply,
            reply,
            username,
            room_name,
            _already_reserved=True,
            _inflight_key=key,
            **kwargs,
        )
    except Exception:
        _release_reply(room_name, key)
        raise
    if greenlet is None:
        _release_reply(room_name, key)
    return greenlet


def stoppable_reply(
    reply, username, room_name, _already_reserved=False, _inflight_key=None, **kwargs
):
    """Run a model reply (chat_gpt, chat_claude) counted as streaming in
    its room, so Stop can end it; the count drops however the reply ends."""
    if not _already_reserved:
        _reserve_reply(room_name, _inflight_key)
    try:
        return reply(username, room_name, **kwargs)
    finally:
        stopped = room_name in stop_requests
        _release_reply(room_name, _inflight_key)
        if _inflight_key is not None:
            _drain_pending_after_reply(_inflight_key, stopped)


@socketio.on("stop_replies")
def on_stop_replies(data):
    """Our Stop button: end every reply streaming in this room now. What
    was written so far stays. The one who pressed it hears `stop_received`
    with how many replies are still streaming: 0 means nothing is left to
    stop, so their button stops waiting; otherwise it waits for
    `replies_streaming` to reach 0. A room they may not use answers
    nothing, as before."""
    if not isinstance(data, dict):
        return
    room_name = data.get("room_name")
    if not isinstance(room_name, str) or not room_name:
        return
    room = Room.query.filter_by(name=room_name).first()
    if room is None or room_access_denied(room, auth.get_current_user()):
        return
    _clear_pending_replies(room_name, keep_after_stop=True)
    count = streaming_replies.get(room_name, 0)
    if count:
        stop_requests.add(room_name)
    emit("stop_received", {"count": count}, room=request.sid)


def message_in_room(message_id, room_name, deleted=False):
    """(message, room) when `message_id` lives in `room_name` & the caller
    may use that room, else (None, None). Edits & deletes act on one room's
    messages only; an ID from another room, or a private room the caller
    does not own, is ignored. A deleted message is as unknown as a missing
    one, except to Restore (`deleted=True`), which finds only those."""
    room = Room.query.filter_by(name=room_name).first()
    if not room or room_access_denied(room, auth.get_current_user()):
        return None, None
    message = db.session.get(Message, message_id)
    if not message or message.room_id != room.id:
        return None, None
    if (message.deleted_at is not None) != deleted:
        return None, None
    return message, room


def acting(room):
    """Who is doing this, for a chained event: `by`, the name this socket
    joined the room under (never a name the event claims; None when it
    never joined), & `byUserId`, their account when signed in. In a public
    chatroom anyone may edit or delete any message, so a chain that named
    only a message's author could never say who changed it."""
    joined = UserSession.query.filter_by(
        session_id=request.sid, room_id=room.id
    ).first()
    user = auth.get_current_user()
    return {
        "by": joined.username if joined else None,
        "byUserId": user.id if user else None,
    }


@socketio.on("delete_message")
def handle_delete_message(data):
    if not isinstance(data, dict):
        return
    msg_id = _int_id(data.get("message_id"))
    room_name = data.get("room_name")
    if msg_id is None or not isinstance(room_name, str) or not room_name:
        return
    message, room = message_in_room(msg_id, room_name)
    if not message:
        return
    if message.superseded_by_id:
        return  # an earlier version is read only; our page never offers it
    # If this message is currently streaming, signal its ReplyStream to stop.
    if msg_id in live_replies:
        cancellation_requests[msg_id] = True
    # The row stays, marked: every reader skips it (Message.visible) & a
    # Restore brings it back. Anyone may delete here, so a delete that
    # could not be undone was vandalism nobody could repair.
    who = acting(room)
    author = message.username
    message.deleted_at = int(time.time())
    message.deleted_by = who["by"]
    message.resume_state = None
    db.session.commit()
    # username stays the message's author, as every such line has read.
    chain.append(
        room.id,
        room.name,
        "delete",
        messageId=msg_id,
        username=author,
        **who,
    )

    # Everyone in the room swaps the message for a line offering Restore
    # (with no Restore window, it just goes).
    marker = deleted_marker(msg_id, author, who["by"])
    marker["restorable"] = restorable(message)
    emit("message_deleted", marker, room=room.name)
    emit_room_stats(room)


@socketio.on("restore_message")
def handle_restore_message(data):
    """Undo a delete, for everyone in the room: the message returns to its
    place with the words it had. Anyone who may open the room may restore,
    as anyone may delete; the chain names who (`by`).

    Not refused while a reply streams: a streaming reply read its history
    when it began, so a message returning changes nothing it holds, &
    Delete is not refused then either (an undo must be no harder to reach
    than what it undoes)."""
    if not isinstance(data, dict):
        return
    msg_id = data.get("message_id")
    room_name = data.get("room_name")
    if (
        not isinstance(msg_id, int)
        or isinstance(msg_id, bool)
        or not isinstance(room_name, str)
        or not room_name
    ):
        return
    message, room = message_in_room(msg_id, room_name, deleted=True)
    if not message:
        return
    refusal = None
    if message.superseded_by_id:
        # Edit & resend replaced this part of the conversation since: back
        # in place it would sit inside a branch nobody is reading.
        refusal = (
            "An Edit & resend replaced that part of our chat since: "
            "it can't be restored."
        )
    elif not restorable(message):
        refusal = "That message was deleted too long ago to restore here."
    if refusal:
        emit(
            "restore_refused",
            {"message_id": msg_id, "error": refusal},
            room=request.sid,
        )
        return
    message.deleted_at = None
    message.deleted_by = None
    db.session.commit()
    chain.append(
        room.id,
        room.name,
        "restore",
        messageId=message.id,
        username=message.username,
        contentSha256=chain.sha256_text(message.content),
        **acting(room),
    )
    emit("message_restored", history_entry(message, room.name), room=room.name)
    emit_room_stats(room)


@socketio.on("update_message")
def handle_update_message(data):
    if not isinstance(data, dict):
        return
    message_id = _int_id(data.get("message_id"))
    new_content = data.get("content")
    room_name = data.get("room_name")
    if (
        message_id is None
        or not isinstance(new_content, str)
        or not isinstance(room_name, str)
        or not room_name
    ):
        return
    # Never edit a reply while it is still streaming: finish() would clobber
    # the edit & desynchronize the hash chain.
    if message_id in live_replies:
        return
    message, room = message_in_room(message_id, room_name)
    if not message:
        return
    # A row an Edit & resend hid belongs to an earlier version: read only.
    if message.superseded_by_id is not None:
        return
    # Update the message content
    message.content = new_content
    message.count_tokens(fresh=True)
    db.session.add(message)
    db.session.commit()
    chain.append(
        room.id,
        room.name,
        "edit",
        messageId=message.id,
        username=message.username,
        contentSha256=chain.sha256_text(new_content),
        **acting(room),
    )

    # Emit an event to update the message on all clients
    emit(
        "message_updated",
        {
            "message_id": message_id,
            "content": new_content,
            "username": message.username,
        },
        room=room.name,
    )
    emit_room_stats(room)


def models_that_answered(message):
    """The models that replied to `message`: the model messages right after
    it, up to the next one a person (or "system") wrote, in order."""
    later = (
        Message.visible(message.room_id)
        .filter(Message.id > message.id)
        .order_by(Message.id)
    )
    models = []
    for reply in later:
        if not is_system_user(reply.username) or reply.username == "system":
            break
        if reply.username not in models:
            models.append(reply.username)
    return models


@socketio.on("edit_and_resend")
def handle_edit_and_resend(data):
    """Edit a person's message & have it answered again, for everyone in
    the room: the old message & everything after it are hidden (superseded
    by the revision, never deleted), the revision is posted in its place &
    the models that answered the old one answer again (else our picker's
    model)."""
    if not isinstance(data, dict):
        return
    msg_id = _int_id(data.get("message_id"))
    room_name = data.get("room_name")
    raw_content = data.get("content")
    if (
        msg_id is None
        or not isinstance(room_name, str)
        or not room_name
        or not isinstance(raw_content, str)
    ):
        return
    message, room = message_in_room(msg_id, room_name)
    content = raw_content.strip()
    if not message or not content or message.superseded_by_id:
        return
    if is_system_user(message.username):
        return  # a model's reply is edited in place, never resent
    # Only its author resends a message (it hides everything after it for
    # everyone): the name this socket joined the room under, never a name
    # the event claims.
    joined = UserSession.query.filter_by(
        session_id=request.sid, room_id=room.id
    ).first()
    if not joined or joined.username != message.username:
        emit(
            "edit_resend_refused",
            {"error": "Only its author can resend a message."},
            room=request.sid,
        )
        return
    if streaming_replies.get(room.name):
        emit(
            "edit_resend_refused",
            {"error": "A reply is still streaming: Stop it, then resend."},
            room=request.sid,
        )
        return

    models = models_that_answered(message) or _normalize_requested_models(data)
    limit_err = message_limit_error(room, content, models, is_aside=False)
    if limit_err:
        emit("edit_resend_refused", {"error": limit_err}, room=request.sid)
        return
    # Deleted messages in the branch are superseded with it, so none can
    # be restored into a conversation that moved on.
    branch = (
        Message.query.filter_by(room_id=room.id, superseded_by_id=None)
        .filter(Message.id >= message.id)
        .order_by(Message.id)
        .all()
    )
    revision = Message(username=message.username, content=content, room_id=room.id)
    revision.revision_of_id = message.id
    db.session.add(revision)
    db.session.flush()
    for old in branch:
        old.superseded_by_id = revision.id
        old.resume_state = None
    room.updated_at = int(time.time())
    db.session.commit()
    chain.append(
        room.id,
        room.name,
        "user",
        messageId=revision.id,
        username=revision.username,
        contentSha256=chain.sha256_text(revision.content),
    )
    chain.append(
        room.id,
        room.name,
        "supersede",
        revisionId=revision.id,
        revisionOf=message.id,
        supersededIds=[old.id for old in branch],
    )

    emit(
        "messages_hidden",
        {"ids": [old.id for old in branch], "revision_id": revision.id},
        room=room.name,
    )
    emit(
        "chat_message",
        {
            "id": revision.id,
            "username": revision.username,
            "content": content,
            "versions": revision.version_count(),
            "created_at": revision.created_at,
        },
        room=room.name,
    )
    emit_room_stats(room)
    user = auth.get_current_user()
    dispatch_message(
        room,
        revision.username,
        content,
        models,
        data.get("enable_thinking", True),
        tool_context=tools.context(request.sid, user, bare=data.get("bare") is True),
        is_owner=auth.may_remove(room, user),
        can_retitle=may_retitle(room, user),
    )


@socketio.on("get_activity_status")
def handle_get_activity_status(data):
    """Get the current activity status for a room.

    A room that does not exist, or someone else's private room, answers
    "no activity": asking must neither create a room nor reveal what
    runs in a private one.
    """
    if not isinstance(data, dict):
        return
    room_name = data.get("room_name")
    if not isinstance(room_name, str) or not room_name:
        emit("activity_status", {"active": False}, room=request.sid)
        return
    room = Room.query.filter_by(name=room_name).first()
    if not room or room_access_denied(room, auth.get_current_user()):
        emit("activity_status", {"active": False}, room=request.sid)
        return
    activity.handle_get_activity_status(data)


# Thinking is counted in characters as it streams; ~4 per token.
THINKING_CHARS_PER_TOKEN = 4


# What a reply whose stream broke is told when it is asked to carry on.
STREAM_BROKE_NOTE = (
    "(Your reply was cut off by a network error. Continue exactly where it "
    "stopped, without repeating anything.)"
)


# Words a server's 400 uses when it is the tools it refuses (llama.cpp:
# "tools param requires --jinja flag"; groq: "`tool calling` is not
# supported"). Any other 400 (a prompt past the context, say) keeps them.
TOOL_REFUSAL_WORDS = ("tool", "function", "jinja")


# What a server's 400 says about its context: "maximum context length is
# 65536 tokens ... your prompt contains at least 40961 input tokens".
CONTEXT_LENGTH = re.compile(r"maximum context length is (\d+)")
PROMPT_TOKENS = re.compile(r"(\d+) input tokens|prompt contains (?:at least )?(\d+)")
# Room kept between our guess of a prompt's tokens & a server's count.
CONTEXT_MARGIN = 256
# Below this much room an answer cannot fit; max_tokens is dropped instead
# & the server stops at its context, as before.
MIN_ANSWER_TOKENS = 512
# Characters a token holds before a server has told us (more tokens than
# most text holds, so the guess errs short of the window).
CHARS_PER_TOKEN = 3.0


def fit_max_tokens(kwargs):
    """Lower kwargs' max_tokens to what the model's learned context leaves
    after its prompt."""
    learned = CONTEXT_WINDOWS.get(kwargs.get("model"))
    if not learned or "max_tokens" not in kwargs:
        return
    window, per_token = learned
    room = int(window - prompt_chars(kwargs) / per_token) - CONTEXT_MARGIN
    if room < kwargs["max_tokens"]:
        kwargs["max_tokens"] = max(room, MIN_ANSWER_TOKENS)


def room_from_refusal(kwargs, text):
    """The max_tokens that fits, from a refusal naming the context length &
    the prompt's tokens (both remembered for the model), else None.

    vLLM's "your prompt contains at least N input tokens" is no count: N is
    the window less what we asked for, plus one, a floor on the prompt. Taken
    as the count, each retry gave back ~257 tokens & was refused again until
    the reply broke (fox, 2026-11-04). After a floor the retry asks for at
    most half as much, & for what our own estimate of the prompt leaves,
    whichever is less."""
    model = kwargs.get("model")
    length = CONTEXT_LENGTH.search(text)
    if not length:
        return None
    window = int(length.group(1))
    used = PROMPT_TOKENS.search(text)
    used = int(used.group(1) or used.group(2)) if used else 0
    floor = "at least" in text.lower()
    learned = CONTEXT_WINDOWS.get(model)
    per_token = learned[1] if learned else CHARS_PER_TOKEN
    if used:
        # 10% fewer characters a token than measured: a later prompt of
        # other text may tokenize a little denser. A floor on the prompt's
        # tokens is a ceiling on its characters a token: still safe to keep.
        per_token = min(per_token, 0.9 * prompt_chars(kwargs) / used)
    if model:
        if model not in CONTEXT_WINDOWS:
            print(f"[INFO] {model}: {window}-token context; fitting max_tokens to it")
        CONTEXT_WINDOWS[model] = (window, max(per_token, 1.0))
    if not used:
        return None
    if floor:
        estimate = int(prompt_chars(kwargs) / max(per_token, 1.0))
        room = min(
            window - max(used, estimate) - CONTEXT_MARGIN,
            kwargs.get("max_tokens", window) // 2,
        )
    else:
        room = window - used - CONTEXT_MARGIN
    return room if room >= MIN_ANSWER_TOKENS else None


def _fade_budget(window, max_tokens=None):
    """Prompt token budget leaving answer_room() (capped at half the window
    and at max_tokens when given) for the answer, or None when fading is off."""
    room = answer_room()
    if not room:
        return None
    if max_tokens:
        room = min(room, max_tokens)
    # A window smaller than twice our answer room (a 4k model, 8k room)
    # would fade everything away: keep half of it for the conversation.
    room = min(room, window // 2)
    return window - room - CONTEXT_MARGIN


def fade_to_fit(kwargs):
    """Fade kwargs' messages so the prompt leaves answer_room() (or its
    max_tokens, if less) for the answer, when the model's context is known.
    Returns the fade's step (0: nothing faded)."""
    learned = CONTEXT_WINDOWS.get(kwargs.get("model"))
    if not learned or not kwargs.get("messages"):
        return 0
    window, per_token = learned
    budget = _fade_budget(window, kwargs.get("max_tokens"))
    if budget is None:
        return 0
    faded, step = fade.fit(kwargs["messages"], kwargs.get("tools"), budget, per_token)
    if step:
        kwargs["messages"] = faded
        print(f"[INFO] {kwargs.get('model')}: conversation faded (step {step}) to fit")
    return step


def _strip_tool_turns(messages):
    """Drop tool guidance, role='tool' messages, and tool_calls from messages,
    collapsing consecutive plain assistant text turns before retrying without
    tools."""
    cleaned = []
    for m in messages:
        if not isinstance(m, dict) or tools.is_guidance(m):
            continue
        role = m.get("role")
        if role == "tool":
            continue
        if role == "assistant" and m.get("tool_calls"):
            text = m.get("content") or ""
            if not isinstance(text, str) or not text.strip():
                continue
            if (
                cleaned
                and cleaned[-1].get("role") == "assistant"
                and isinstance(cleaned[-1].get("content"), str)
            ):
                cleaned[-1] = dict(cleaned[-1], content=cleaned[-1]["content"] + text)
            else:
                cleaned.append({"role": "assistant", "content": text})
            continue
        if (
            role == "assistant"
            and cleaned
            and cleaned[-1].get("role") == "assistant"
            and isinstance(cleaned[-1].get("content"), str)
            and isinstance(m.get("content"), str)
        ):
            cleaned[-1] = dict(
                cleaned[-1], content=cleaned[-1]["content"] + m["content"]
            )
            continue
        cleaned.append(m)
    return cleaned


def room_brief_message(instructions):
    """System message for a room's optional shared instructions ("Room Brief"),
    or None when empty. Intentionally does not match tools.is_guidance() so
    _strip_tool_turns() preserves the Room Brief if a server refuses tools."""
    if not isinstance(instructions, str):
        return None
    text = instructions.strip()
    if not text:
        return None
    return {
        "role": "system",
        "content": f"Room brief (shared instructions for this room):\n{text}",
    }


def _merge_leading_system_messages(messages):
    """Merge 2+ consecutive leading `role == 'system'` messages into a single
    leading system message joined by '\\n\\n' right before sending. Keeps
    0/1 leading system messages untouched and keeps OpenAI-compatible servers
    (llama.cpp, vLLM) that require a single leading system turn working while
    preserving separate turns in `kwargs['messages']` for `_strip_tool_turns`."""
    if not isinstance(messages, list) or len(messages) < 2:
        return messages
    sys_end = 0
    while (
        sys_end < len(messages)
        and isinstance(messages[sys_end], dict)
        and messages[sys_end].get("role") == "system"
    ):
        sys_end += 1
    if sys_end < 2:
        return messages
    parts = [
        str(m.get("content") or "").strip()
        for m in messages[:sys_end]
        if str(m.get("content") or "").strip()
    ]
    if not parts:
        return messages[sys_end:]
    return [{"role": "system", "content": "\n\n".join(parts)}] + list(
        messages[sys_end:]
    )


def open_completion(client, kwargs, skip_thinking=False, refusals=None, sent=None):
    """Start a streamed chat completion, forgiving the asks a server may
    refuse with a 400: an unknown `top_k` (dropped), a max_tokens past what
    its context has room for (cut to the room its refusal names, & the
    context remembered so the next ask fits first time; dropped when the
    refusal names no room, & the server then stops at its context, our loop
    guard & thinking budget still holding) & `tools` on a server or
    model that says it can't call them (dropped, with the note telling the
    model it has them, & the reason added to `refusals` so the reply says
    it went without). Any other 400 is raised: a reply never loses its
    tools to an error that was about something else."""
    kwargs = dict(kwargs)
    faded = fade_to_fit(kwargs)
    fit_max_tokens(kwargs)
    for _ in range(16):
        send_kwargs = dict(kwargs)
        if "messages" in send_kwargs:
            send_kwargs["messages"] = _merge_leading_system_messages(
                send_kwargs["messages"]
            )
        try:
            if sent is not None:
                sent.update(max_tokens=send_kwargs.get("max_tokens"), faded=faded)
            if skip_thinking:
                return create_completion_skip_thinking(client, **send_kwargs)
            return client.chat.completions.create(**send_kwargs)
        except openai.BadRequestError as e:
            text = str(e).lower()
            extra = dict(kwargs.get("extra_body") or {})
            if "top_k" in text and "top_k" in extra:
                extra.pop("top_k")
                if extra:
                    kwargs["extra_body"] = extra
                else:
                    kwargs.pop("extra_body", None)
                continue
            if "max_tokens" in kwargs and (
                "context" in text or "max_tokens" in text or "maximum" in text
            ):
                room = room_from_refusal(kwargs, str(e))
                if room is not None and room < kwargs["max_tokens"]:
                    # Ask again for what fits: the cap still holds.
                    kwargs["max_tokens"] = room
                    continue
                print(f"[WARN] {kwargs.get('model')} refused max_tokens: {e}")
                kwargs.pop("max_tokens")
                continue
            if CONTEXT_LENGTH.search(str(e)):
                # Learn the model's context even without max_tokens, then fade
                # before falling back to dropping whole turns.
                room_from_refusal(kwargs, str(e))
                step = fade_to_fit(kwargs)
                if step:
                    faded = max(faded, step)
                    continue
                if shrink_history(kwargs):
                    # The prompt alone is past its context: older turns go
                    print(
                        f"[WARN] {kwargs.get('model')}: prompt past its context, shortened"
                    )
                    continue
            if "tool_choice" in kwargs and "tool" in text:
                # Can't force a named tool: still offer them all.
                print(f"[WARN] {kwargs.get('model')} refused tool_choice: {e}")
                kwargs.pop("tool_choice")
                continue
            if "tools" in kwargs and any(w in text for w in TOOL_REFUSAL_WORDS):
                print(f"[WARN] {kwargs.get('model')} refused tools: {e}")
                kwargs.pop("tools")
                kwargs.pop("tool_choice", None)
                kwargs["messages"] = _strip_tool_turns(kwargs.get("messages", []))
                if refusals is not None:
                    refusals.append(str(e)[:200])
                continue
            raise
    send_kwargs = dict(kwargs)
    if "messages" in send_kwargs:
        send_kwargs["messages"] = _merge_leading_system_messages(
            send_kwargs["messages"]
        )
    if skip_thinking:
        return create_completion_skip_thinking(client, **send_kwargs)
    return client.chat.completions.create(**send_kwargs)


def newest_image_id(last_messages, room_id):
    """The id of the newest user message carrying an image (only it gets
    base64), or None. Assistant messages are excluded so a model sharing or
    generating an image does not displace the user's image."""
    for msg in last_messages:  # newest first
        if is_system_user(msg.username):
            continue
        is_image_msg = (
            msg.is_base64_image()
            or extract_external_image_url(msg.content)
            or has_image_attachment(msg.content, room_id)
        )
        if is_image_msg:
            print(f"Vision: will include base64 for most recent image (msg {msg.id})")
            return msg.id
    return None


DEFAULT_HISTORY_LIMIT = 200
UNFITTED_HISTORY_LIMIT = 20


def history_limit(model_name):
    """How many of a room's latest messages a reply reads. With its model's
    context known, OPENCOMPLETION_HISTORY_LIMIT (200): the fade (fade.py)
    then fits them to the window, so a long room keeps what fits instead of
    a fixed 20 (fox, 2026-11-07: a reply sent 17.8k of 64k). Unknown, 20."""
    if model_name and "gpt-4" in model_name:
        return 1000
    if CONTEXT_WINDOWS.get(model_name):
        return max(1, _env_int("OPENCOMPLETION_HISTORY_LIMIT", DEFAULT_HISTORY_LIMIT))
    return UNFITTED_HISTORY_LIMIT


DEFAULT_BARE_CONTEXT = 8192


def bare_model(model_name):
    """Whether model_name answers bare: the conversation alone, no tools, no
    tool guidance & no follow-up asks. A small model (andrea, 4k tokens)
    offered every tool spent its window on their schemas & answered "hello
    i am looking for food" with a list of our tools (fox, 2026-11-25).
    Bare when its learned context is at most OPENCOMPLETION_BARE_CONTEXT
    tokens (8192; 0 = never by size); a person asks for it with chat's Bare
    replies toggle (ToolContext.bare) whatever the model."""
    if not model_name:
        return False
    limit = _env_int("OPENCOMPLETION_BARE_CONTEXT", DEFAULT_BARE_CONTEXT)
    learned = CONTEXT_WINDOWS.get(model_name)
    return bool(limit and learned and learned[0] <= limit)


def reply_history(
    room_name,
    model_name,
    resume=None,
    bare=False,
    probe=True,
    fetch_external=True,
    seen_ids=None,
):
    """(room_id, chat_history): the room's latest messages, oldest first, as
    model_name reads them. Returns (None, []) when the room no longer exists.
    A resumed reply is left out of its own history. When `bare` is True,
    assistant turns are emitted as plain text without tool_calls/tool turns."""
    limit = history_limit(model_name)

    # Check if this is a vision-capable model
    vision_enabled = is_vision_model(model_name)
    if vision_enabled:
        print(f"Vision model detected: {model_name}")

    with app.app_context():
        room = get_room(room_name, create=False)
        if room is None:
            return None, []
        room_id = room.id  # Save room_id to avoid DetachedInstanceError later
        visible = Message.visible(room_id)
        if resume:
            # The reply being resumed is not history: it is being written.
            visible = visible.filter(Message.id != resume["message_id"])
        last_messages = visible.order_by(Message.id.desc()).limit(limit).all()
        if seen_ids is not None:
            seen_ids.update(m.id for m in last_messages)
        # A model whose name says nothing is asked once whether it reads
        # images, & only when this room holds one (sees_images).
        if probe and not vision_enabled and newest_image_id(last_messages, room_id):
            vision_enabled = sees_images(model_name)

        chat_history = []

        # Find the most recent image message ID (only this one gets base64)
        most_recent_image_id = (
            newest_image_id(last_messages, room_id) if vision_enabled else None
        )

        # Build chat history (oldest first) - include all text, only most recent image
        for msg in reversed(last_messages):
            is_image_msg = msg.is_base64_image() or extract_external_image_url(
                msg.content
            )

            # Skip ALL images for non-vision models
            if is_image_msg and not vision_enabled:
                continue

            role = "assistant" if is_system_user(msg.username) else "user"

            # For vision: only include base64 for the most recent image
            # Older images are skipped entirely (they're just base64, no useful text)
            if vision_enabled and is_image_msg:
                if msg.id == most_recent_image_id:
                    content = build_message_content(
                        msg,
                        vision_enabled,
                        room_id=room_id,
                        fetch_external=fetch_external,
                    )
                    chat_history.append({"role": role, "content": content})
                # Skip older image messages - they have no text context
                continue

            if role == "assistant":
                if bare:
                    piece = without_echoed_notes(msg.content or "")
                    content = attachment_context(piece, room_id) if piece else piece
                    chat_history.append({"role": "assistant", "content": content})
                    continue
                # As it happened: words, the calls between them, their
                # results (split on its saved words, where the trail's
                # offsets point, then each piece's files inlined)
                for turn in tools.loop.reply_turns(
                    msg.content or "", msg.tool_trail, msg.id
                ):
                    if turn["role"] == "assistant":
                        piece = without_echoed_notes(turn["content"])
                        turn["content"] = (
                            attachment_context(piece, room_id) if piece else piece
                        )
                    chat_history.append(turn)
                continue

            # Regular text message - always include, with the text & code
            # files it carries inlined (& its images, for a vision model's
            # newest image turn)
            content = attachment_context(
                msg.content,
                room_id,
                include_images=vision_enabled and msg.id == most_recent_image_id,
            )
            chat_history.append({"role": role, "content": content})
    return room_id, chat_history


def start_reply_message(model_name, room_id, resume=None):
    """The reply's Message: (msg_id, its words so far, its finished tool
    calls), or None when the room or message a resume names is gone."""
    if room_id is None:
        return None
    if resume:
        with app.app_context():
            if db.session.get(Room, room_id) is None:
                return None
            resumed_message = db.session.get(Message, resume["message_id"])
            if (
                resumed_message is None
                or resumed_message.deleted_at is not None
                or resumed_message.superseded_by_id is not None
            ):
                return None
            resumed_trail = [
                entry
                for entry in json.loads(resumed_message.tool_trail or "[]")
                if entry.get("status") != "running"
            ]
            return resumed_message.id, resumed_message.content or "", resumed_trail
    # save empty message, we need the ID when we chunk the response.
    with app.app_context():
        if isinstance(room_id, int) and db.session.get(Room, room_id) is None:
            return None
        new_message = Message(username=model_name, content="", room_id=room_id)
        db.session.add(new_message)
        db.session.commit()
        return new_message.id, "", []


def _close(stream):
    close = getattr(stream, "close", None)
    if close:
        try:
            close()
        except Exception:  # noqa: BLE001
            pass


class ReplyStream:
    """One model reply streaming into a room (chat_gpt): its words so far
    (buffer), its thinking, its tool calls & rounds, & what emits each piece
    to the room & keeps it in its Message as it goes."""

    def __init__(
        self,
        username,
        room_name,
        model_name,
        room_id,
        started,
        resume,
        enable_thinking,
        openai_client,
        chat_history,
    ):
        self.username = username
        self.room_name = room_name
        self.model_name = model_name
        self.room_id = room_id
        self.tool_events = []  # chain hashes of this reply's tool results
        # buffer: Content buffer for accumulating the chunks
        self.msg_id, self.buffer, resumed_trail = started
        self.enable_thinking = enable_thinking
        self.openai_client = openai_client
        self.chat_history = chat_history
        # A resumed reply already has its words on everyone's screen: new ones
        # join them rather than start it over.
        self.first_chunk = not (resume and self.buffer)
        # Every piece of thinking, kept with the reply (Message.thinking) & handed
        # back to the model if its thinking runs past its budget.
        self.thinking_parts = []
        self.tool_trail = list(
            resumed_trail
        )  # each finished tool call, Message.tool_trail
        # This round's place, for save_checkpoint: its calls & text, & the
        # reply's own messages before it (prior), past chat_history.
        self.round_info = {}
        self.tool_context = None
        self.tool_schemas = None
        self.bare = False  # set by prepare (bare_model)
        # When its Message was made (Message.created_at), for its time stamp
        self.created_at = time.time()
        try:
            with app.app_context():
                row = db.session.get(Message, self.msg_id)
                if row is not None and row.created_at:
                    self.created_at = row.created_at
        except Exception:  # noqa: BLE001 - our clock's time will do
            pass
        self.finish_reason = None  # how the last ask's stream ended
        self.lost_call_asked = False  # lost_call asked again already
        self.offered = []
        self.offered_where = {}  # tool name -> where it runs, for steering
        self.tool_calls = None
        # Why a server refused this reply's tools, if it did (open_completion).
        self.tool_refusals = []
        self.sent = {}  # what the last ask sent: max_tokens, fade step
        self.with_tools, self.rounds, self.round_start = chat_history, 0, 0
        self.chunks = None
        self.looped, self.cut_at_limit = None, False
        # The ask being streamed (its kwargs, skip_thinking), so a stream
        # that breaks is asked again (carry_on); breaks so far this reply.
        self.last_ask, self.stream_breaks = None, 0
        self.cap, self.cap_name = None, "OPENCOMPLETION_MAX_TOKENS"
        self.footnote = ""
        self.notice = ""
        # The tool lines the room sees now: tool_trail plus one still running.
        self.shown_trail = list(self.tool_trail)
        # Messages sent to this reply while it runs (steer_running_reply):
        # (message_id, words, sender, their tool context, readable mid-reply).
        # The names it was asked for by (MODEL_n or its id), to match them.
        self.steering, self.steerable = [], True
        self.forwarded = set()  # message ids its running delegate was passed
        self.forward_tries = {}  # message id -> times its delegate refused it
        self.started_at = time.monotonic()  # for an aside (/btw)
        self.asked_as = {model_name}

    def take_steer(self, message_id, content, username, context, readable):
        """Queue a message for this reply; False when it takes no more (it
        ended, or STEER_QUEUE_MAX wait already: that one gets a reply of
        its own). One sent after Stop was pressed is marked: Stop drops
        what waited before it, never what was said after."""
        if not self.steerable or len(self.steering) >= STEER_QUEUE_MAX:
            return False
        after_stop = self.room_name in stop_requests
        self.steering.append(
            (message_id, content, username, context, readable, after_stop)
        )
        self.emit_steered(message_id, "queued")
        return True

    def still_said(self, message_id):
        """False once the room is gone or a queued message was deleted or
        replaced by an edit: what Message.visible() hides no model reads,
        queued or not."""
        with app.app_context():
            if Room.query.filter_by(name=self.room_name).first() is None:
                return False
            message = db.session.get(Message, message_id)
            return message is None or (
                message.deleted_at is None and message.superseded_by_id is None
            )

    def steer_turns(self):
        """The readable messages sent since its last round, as user turns,
        for its next ask; each sender sees it was read."""
        self.steering = [e for e in self.steering if self.still_said(e[0])]
        taken = [entry for entry in self.steering if entry[4]]
        if not taken:
            return []
        self.steering = [entry for entry in self.steering if not entry[4]]
        with app.app_context():
            turns = [
                {"role": "user", "content": attachment_context(entry[1], self.room_id)}
                for entry in taken
            ]
        for entry in taken:
            self.emit_steered(entry[0], "read")
        return turns

    def forward_steering(self, deliver):
        """Each readable message not yet passed to this reply's running
        delegate goes to deliver(words) -> True once it has it (a delegate
        runs for an hour; steer_turns reads only after its round). It
        stays queued: the model still reads it after the round. Unreadable
        ones never go: nobody steers another person's sandbox. One the run
        will not take is offered STEER_FORWARD_TRIES times, then left to
        the model alone."""
        for entry in list(self.steering):
            message_id = entry[0]
            if not entry[4] or message_id in self.forwarded:
                continue
            if not self.still_said(message_id):
                continue
            if deliver(entry[1]):
                self.forwarded.add(message_id)
                self.emit_steered(message_id, "forwarded")
                continue
            tries = self.forward_tries[message_id] = (
                self.forward_tries.get(message_id, 0) + 1
            )
            if tries >= STEER_FORWARD_TRIES:
                self.forwarded.add(message_id)

    def close_steering(self):
        """It takes no more: what it never read, (id, words, sender,
        context, readable, sent after Stop)."""
        self.steerable = False
        pending, self.steering = self.steering, []
        return [entry for entry in pending if self.still_said(entry[0])]

    def emit_steered(self, message_id, status):
        socketio.emit(
            "message_steered",
            {"message_id": message_id, "model_name": self.model_name, "status": status},
            room=self.room_name,
        )

    def snapshot(self):
        """This reply as it stands, for a client joining while it streams
        (on_join). Memory only: reading it never yields to the stream."""
        now = {
            "content": self.buffer,
            "tools": list(self.shown_trail) or None,
            "streaming": True,
        }
        # A resumed reply's earlier thinking is in its Message, not here.
        if self.thinking_parts:
            now["thinking"] = "".join(self.thinking_parts)
        return now

    def _use_client(self, client):
        self.openai_client = client

    def is_stopped(self):
        """True when this room was stopped or this reply message was cancelled/deleted."""
        return self.room_name in stop_requests or bool(
            cancellation_requests.get(self.msg_id)
        )

    def _room_instructions(self):
        """Read this room's optional Room Brief instructions, best effort."""
        if not isinstance(self.room_id, int):
            return None
        try:
            with app.app_context():
                room = db.session.get(Room, self.room_id)
                return room.instructions if room is not None else None
        except Exception:  # noqa: BLE001 — unit tests may run without DB tables
            return None

    def prepare(self, tool_context, resume):
        """The first ask's arguments, with the Room Brief & tools this reply may call."""
        model_name = self.model_name
        self.create_kwargs = {
            "model": model_name,
            "messages": self.chat_history,
            "n": 1,
            "stream": True,
            **chat_sampling(model_name),
        }
        # The tools this reply may call (tools/, docs/TOOLS.md), by who asked
        # (tool_context), in this chat, for this model; none offered leaves
        # this a plain chat reply.
        if tool_context is not None:
            tool_context = dataclasses.replace(
                tool_context,
                room_id=self.room_id,
                model=model_name,
                stopped=self.is_stopped,
                summarize=(
                    (
                        lambda previous, fresh, final=False: summarize_delegate(
                            self.openai_client,
                            model_name,
                            previous,
                            fresh,
                            final=final,
                        )
                    )
                    if tools.policy.delegate_summaries_enabled()
                    else None
                ),
                checkpoint=lambda state: self.save_checkpoint(state),
                oversee=lambda digest: oversee_delegate(
                    self.openai_client, model_name, digest
                ),
                notes=self.forward_steering,
            )
        self.tool_context = tool_context
        # A bare reply (chat's Bare toggle, or bare_model) reads the
        # conversation alone: no tools, no tool guidance, no Room Brief.
        self.bare = bool(tool_context and tool_context.bare) or bare_model(model_name)
        self.tool_schemas = [] if self.bare else tools.schemas(tool_context)
        if not self.bare:
            brief = room_brief_message(self._room_instructions())
            if brief is not None:
                self.chat_history.insert(0, brief)
        if self.tool_schemas:
            self._offer_tools(resume)
        # The calls the model streams in its current ask, when it may call any.
        self.tool_calls = tools.ToolCallCollector() if self.tool_schemas else None

    def _offer_tools(self, resume):
        chat_history = self.chat_history
        self.create_kwargs["tools"] = self.tool_schemas
        # Which tools it has & that it never claims a run it did not make.
        chat_history.insert(0, tools.guidance(self.tool_context))
        self.offered_where = dict(tools.offered(self.tool_context))
        self.offered = list(self.offered_where)
        if not resume:
            print(
                f"[INFO] {self.model_name} may call {', '.join(self.offered)} "
                f"for {self.username}"
            )
        # Asked for a tool by name: the first ask must call it.
        last_turn = chat_history[-1] if chat_history else None
        last_content = (
            last_turn.get("content")
            if isinstance(last_turn, dict) and last_turn.get("role") != "system"
            else None
        )
        named = tools.named_tool(self.tool_context, last_content)
        if named:
            self.create_kwargs["tool_choice"] = {
                "type": "function",
                "function": {"name": named},
            }

    def open_stream(self, client):
        # Without thinking, chain-of-thought is suppressed at the template
        # level. Endpoints that reject the chat_template_kwargs param
        # (OpenAI, Groq, Mistral, Gemini) get retried without it inside the
        # helper; templates that ignore the kwarg (e.g. Hermes) simply drop it.
        self.last_ask = (self.create_kwargs, not self.enable_thinking)
        return open_completion(
            client,
            self.create_kwargs,
            skip_thinking=not self.enable_thinking,
            refusals=self.tool_refusals,
            sent=self.sent,
        )

    def open_ask(self, kwargs, skip_thinking, remember=True):
        """Open a stream for `kwargs`, failing over to another endpoint
        serving this model; remembered as the ask being read (carry_on)."""
        if remember:
            self.last_ask = (kwargs, skip_thinking)
        return open_with_failover(
            self.openai_client,
            self.model_name,
            lambda client: open_completion(
                client,
                kwargs,
                skip_thinking=skip_thinking,
                refusals=self.tool_refusals,
                sent=self.sent,
            ),
            on_client=self._use_client,
        )

    def carry_on(self, error, ask_start):
        """The stream broke while it was read: ask again, handing the model
        what it wrote of this ask (from ask_start) to continue from, up to
        stream_retries() times a reply. The new stream, or None when the
        reply ends here (saying why)."""
        self.finish_reason = None
        if self.is_stopped() or self.last_ask is None:
            return None
        self.stream_breaks += 1
        print(
            f"[WARN] {self.model_name} stream broke in {self.room_name} "
            f"({self.stream_breaks}/{stream_retries()}): {error}"
        )
        if self.stream_breaks <= stream_retries():
            kwargs, skip_thinking = self.last_ask
            partial = self.buffer[ask_start:]
            if partial:
                kwargs = dict(
                    kwargs,
                    messages=list(kwargs["messages"])
                    + [
                        {"role": "assistant", "content": partial},
                        {"role": "user", "content": STREAM_BROKE_NOTE},
                    ],
                )
            if self.tool_calls is not None:  # half-streamed calls are dropped
                self.tool_calls = tools.ToolCallCollector()
            try:
                return self.open_ask(kwargs, skip_thinking, remember=False)
            except Exception as e:  # noqa: BLE001 — said below, like the break
                error = e
        safe_err = _safe_provider_error(error, f"{self.model_name} stream broke")
        self.notice = f"\n\n_The stream from {self.model_name} broke ({safe_err})._"
        return None

    def fail(self, e):
        """The first ask failed: the reply becomes its error."""
        msg_id, model_name = self.msg_id, self.model_name
        live_replies.pop(msg_id, None)
        cancellation_requests.pop(msg_id, None)
        stored = False
        safe_err = _safe_provider_error(e, f"{model_name} fail")
        message_content = f"{model_name} Error: {safe_err}"
        with app.app_context():
            new_message = (
                db.session.query(Message).filter(Message.id == msg_id).one_or_none()
            )
            if (
                new_message is not None
                and new_message.deleted_at is None
                and new_message.superseded_by_id is None
            ):
                new_message.content = message_content
                new_message.resume_state = None
                new_message.count_tokens(fresh=True)
                db.session.add(new_message)
                if isinstance(self.room_id, int):
                    room = db.session.get(Room, self.room_id)
                    if room is not None:
                        room.updated_at = int(time.time())
                        db.session.add(room)
                db.session.commit()
                chain.append(
                    self.room_id,
                    self.room_name,
                    "assistant",
                    messageId=msg_id,
                    model=model_name,
                    contentSha256=chain.sha256_text(message_content),
                    toolsOffered=list(getattr(self, "offered", None) or []),
                    toolEvents=list(self.tool_events),
                )
                stored = True
        if stored:
            socketio.emit(
                "chat_message",
                {
                    "id": msg_id,
                    "username": model_name,
                    "content": message_content,
                },
                room=self.room_name,
            )
        socketio.emit("delete_processing_message", msg_id, room=self.room_name)

    def emit_content(self, content):
        self.buffer += content
        if self.first_chunk:
            socketio.emit(
                "message_chunk",
                {
                    "id": self.msg_id,
                    "content": content,
                    "username": self.username,
                    "model_name": self.model_name,
                    "is_first_chunk": True,
                },
                room=self.room_name,
            )
            self.first_chunk = False
        else:
            socketio.emit(
                "message_chunk",
                {"id": self.msg_id, "content": content},
                room=self.room_name,
            )
        socketio.sleep(0)  # Force immediate handling

    def consume(self, chunks, budget_chars):
        """Stream one completion into our reply. Returns (looped, cut at the
        token cap, thinking ran past budget_chars before any answer)."""
        msg_id, room_name = self.msg_id, self.room_name
        self.finish_reason = None
        # One guard per channel: a model looping in its thinking or its
        # answer is cut off, and closing our stream makes the server stop.
        thinking_guard, answer_guard = RepetitionGuard(), RepetitionGuard()
        thought, cut = 0, False
        ask_start = len(self.buffer)
        while True:
            try:
                for chunk in chunks:
                    # Check if there has been a cancellation request, stop if so.
                    if self.is_stopped():
                        # Hang up, so the model server stops generating too.
                        _close(chunks)
                        return None, False, False
                    if not chunk.choices:
                        continue
                    finish = getattr(chunk.choices[0], "finish_reason", None)
                    if finish:
                        self.finish_reason = finish
                    if finish == "length":
                        cut = True
                    delta = chunk.choices[0].delta
                    # Qwen3.x / Deepseek-R1 / o1: thinking streams via
                    # delta.reasoning_content (vLLM >= 0.31: delta.reasoning), the
                    # answer via delta.content. Thinking goes to the client as its
                    # own channel (a collapsible block) & is saved apart from the
                    # answer, never sent back to a model as history.
                    reasoning = getattr(delta, "reasoning_content", None) or getattr(
                        delta, "reasoning", None
                    )
                    if reasoning:
                        self.thinking_parts.append(reasoning)
                        socketio.emit(
                            "message_chunk",
                            {"id": msg_id, "reasoning_content": reasoning},
                            room=room_name,
                        )
                        socketio.sleep(0)
                        thought += len(reasoning)
                        if thinking_guard.add(reasoning):
                            _close(chunks)
                            return ("thinking", thinking_guard.looping), False, False
                        if budget_chars and self.first_chunk and thought > budget_chars:
                            return None, False, True
                    if self.tool_calls is not None and getattr(
                        delta, "tool_calls", None
                    ):
                        self.tool_calls.add(delta.tool_calls)
                    content = delta.content
                    if content:
                        self.emit_content(content)
                        if answer_guard.add(content):
                            _close(chunks)
                            return ("reply", answer_guard.looping), False, False
                return None, cut, False
            except Exception as e:  # noqa: BLE001 — a broken stream carries on
                chunks = self.carry_on(e, ask_start)
                if chunks is None:
                    return None, False, False
                self.chunks = chunks

    def save_checkpoint(self, state):
        """A long call (delegate) started: keep where to pick this reply up
        if our server restarts before it ends (Message.resume_state)."""
        checkpoint = dict(
            self.round_info,
            **state,
            username=self.username,
            model_name=self.model_name,
            enable_thinking=self.enable_thinking,
            email=getattr(self.tool_context, "email", None),
        )
        with app.app_context():
            reply = db.session.get(Message, self.msg_id)
            if (
                reply is not None
                and reply.deleted_at is None
                and reply.superseded_by_id is None
            ):
                reply.resume_state = json.dumps(checkpoint)
                db.session.commit()

    def clear_checkpoint(self):
        with app.app_context():
            reply = db.session.get(Message, self.msg_id)
            if reply is not None and reply.resume_state:
                reply.resume_state = None
                db.session.commit()

    def save_progress(self, trail):
        self.shown_trail = list(trail)
        with app.app_context():
            reply = db.session.get(Message, self.msg_id)
            if (
                reply is not None
                and reply.deleted_at is None
                and reply.superseded_by_id is None
            ):
                reply.content = self.buffer
                reply.tool_trail = json.dumps(trail) if trail else None
                db.session.commit()

    def notify_tool(self, event):
        """Show the room a tool starting & ending, inside this reply, at the
        point of its text where it happened (`at`, an offset into it), so
        text & tools read in the order they came."""
        event = dict(event, asker=self.username, at=len(self.buffer))
        if event["status"] != "running":
            self.tool_trail.append(event)
            # Evidence chained before the reply that may cite it (the
            # list of tools offered goes on the reply's own event)
            with app.app_context():
                digest = event.get("tool") != "offered" and chain.append(
                    self.room_id,
                    self.room_name,
                    "tool",
                    messageId=self.msg_id,
                    tool=event.get("tool"),
                    label=event.get("label"),
                    where=event.get("where"),
                    asker=self.username,
                    status=event.get("status"),
                    error=event.get("error"),
                    sources=[
                        s.get("url")
                        for s in event.get("sources") or []
                        if isinstance(s, dict)
                    ],
                    resultSha256=event.get("result_sha256"),
                    **tools.loop.repair_marks(event),
                )
            if digest:
                self.tool_events.append(digest)
        # Saved as it goes, so a page opened (or refreshed) mid-reply shows
        # the tool still running & the words so far, not an empty reply.
        self.save_progress(
            self.tool_trail + ([event] if event["status"] == "running" else [])
        )
        socketio.emit(
            "tool_activity",
            dict(event, id=self.msg_id, model_name=self.model_name),
            room=self.room_name,
        )
        socketio.sleep(0)

    def first_answer(self, resume):
        """Stream the first ask (a resumed reply has none: it picks up at the
        tool call it was waiting on), answering from notes when its thinking
        runs past its budget."""
        budget = thinking_budget() if self.enable_thinking else 0
        over_budget = False
        if resume:
            self.tool_calls = SimpleNamespace(calls=resume.get("calls") or [])
        else:
            self.looped, self.cut_at_limit, over_budget = self.consume(
                self.chunks, budget * THINKING_CHARS_PER_TOKEN
            )
        self.cap = self.create_kwargs.get("max_tokens")
        if over_budget:
            self.answer_past_budget(budget)

    def answer_past_budget(self, budget):
        # Thinking ran past its budget with no answer begun: hang up & ask
        # again without thinking, handing the model its notes, so a long
        # think still ends in an answer instead of a cap. Works on any
        # OpenAI-compatible server (no assistant-prefix continuation).
        model_name = self.model_name
        getattr(self.chunks, "close", lambda: None)()
        print(f"[INFO] {model_name} thought past {budget} tokens in {self.room_name}")
        answer_kwargs = dict(
            self.create_kwargs,
            messages=answer_from_notes(self.chat_history, "".join(self.thinking_parts)),
        )
        answer_kwargs.pop("tools", None)  # answering from notes: no tools
        answer_kwargs.pop("tool_choice", None)
        self.tool_calls = None
        self.cap, self.cap_name = answer_tokens(), "OPENCOMPLETION_ANSWER_TOKENS"
        if self.cap:
            answer_kwargs["max_tokens"] = self.cap
        else:
            answer_kwargs.pop("max_tokens", None)
        try:
            self.chunks = self.open_ask(answer_kwargs, True)
            self.looped, self.cut_at_limit, _ = self.consume(self.chunks, 0)
            self.footnote = (
                f"\n\n_Thought past its {budget}-token budget "
                "(OPENCOMPLETION_THINKING_BUDGET), so it answered from its notes._"
            )
        except Exception as e:
            self.looped = None
            safe_err = _safe_provider_error(e, f"{model_name} answer_past_budget")
            self.emit_content(
                f"\n\n_{model_name} could not answer from its notes: {safe_err}_"
            )

    def run_tool_rounds(self, resume):
        # The model asked for tools: run them (tools.run_round: in the asker's
        # browser or on our server, tools/policy.py says which), hand it what
        # they found & stream its next ask into this same reply. Its last
        # round goes without tools, so a reply always ends in an answer.
        # The conversation so far (with_tools), its tool rounds & where this
        # round's text began are kept on the reply, so a correction round
        # (correct_dead_links) carries on from them.
        chat_history = self.chat_history
        if resume:
            self.rounds = max(0, int(resume.get("rounds") or 1) - 1)
            self.round_start = int(resume.get("round_start") or 0)
            self.with_tools = chat_history + list(resume.get("prior") or [])
        resume_round = resume
        while self.tool_calls is not None and self.tool_calls.calls and not self.looped:
            if self.is_stopped():
                break
            self.rounds += 1
            self.round_info.update(
                calls=self.tool_calls.calls,
                round_start=self.round_start,
                rounds=self.rounds,
                prior=self.with_tools[len(chat_history) :],
            )
            with app.app_context():  # sandboxes & run artifacts are rows
                self.with_tools = self.with_tools + tools.run_round(
                    self.tool_context,
                    self.tool_calls.calls,
                    self.buffer[self.round_start :],
                    self.notify_tool,
                    resume=resume_round,
                    cut_off=self.cut_off_limit(),
                )
            resume_round = None
            self.clear_checkpoint()  # the round ended: nothing left to pick up
            if self.is_stopped():  # Stop pressed or message deleted while a tool ran
                break
            self.round_start = len(self.buffer)
            # What people sent while that round ran, read before its next ask.
            self.with_tools = self.with_tools + self.steer_turns()
            if not self._ask_after_tools(self.with_tools, self.rounds):
                break
            if self.lost_call() and not self._ask_after_tools(
                self.with_tools + [{"role": "user", "content": LOST_CALL}],
                self.rounds,
            ):
                break

    def cut_off_limit(self):
        """The token limit the last ask stopped at (its max_tokens), when it
        did, for calls it was cut off writing (tools.loop.CUT_OFF)."""
        if not self.cut_at_limit:
            return None
        return self.sent.get("max_tokens") or self.cap or True

    def correct_dead_links(self):
        """A reply linking files that do not exist (a sandbox path with no
        file, an /attachments/ link no file of this chat has) gets one more
        ask, with its tools, naming them: it makes & shares them or says
        they are not there, in this same reply. Once per reply."""
        if not self.tool_schemas or self.looped or self.is_stopped():
            return
        if self.rounds >= tools.max_rounds():
            return
        dead = self.dead_links()
        if not dead:
            return
        print(f"[INFO] {self.model_name} linked missing files in {self.room_name}")
        self.with_tools = self.with_tools + [
            {"role": "assistant", "content": self.buffer[self.round_start :]},
            {"role": "user", "content": DEAD_LINKS_NOTE.format(links=", ".join(dead))},
        ]
        self.round_start = len(self.buffer)
        self.emit_content("\n\n")
        if self._ask_after_tools(self.with_tools, self.rounds, keep_tools=True):
            self.run_tool_rounds(None)

    def dead_links(self):
        """Every link of this reply to a file that is not there."""
        with app.app_context():
            dead = dead_attachment_links(self.buffer, self.room_id)
            if "sandbox_share_file" in self.offered:
                try:
                    dead += tool_sandbox.missing_linked_files(
                        self.tool_context, self.buffer
                    )
                except Exception as e:  # noqa: BLE001 — unknown is not missing
                    print(f"[WARN] could not check sandbox links: {e}")
        return dead

    def lost_call(self):
        """The ask ended to call a tool (finish_reason tool_calls) but no
        call came through: the server's tool parser lost it, & the reply
        would end on words announcing a step (fox, 2026-11-25: "Let me grab
        the last few I'm missing" & nothing after). Once a reply; True asks
        again with LOST_CALL."""
        if (
            self.finish_reason != "tool_calls"
            or self.lost_call_asked
            or self.is_stopped()
            or self.looped
            or self.notice
        ):
            return False
        if self.tool_calls is None or self.tool_calls.calls:
            return False
        self.lost_call_asked = True
        print(f"[WARN] {self.model_name}: a tool call was lost; asking again")
        return True

    def _ask_after_tools(self, with_tools, rounds, keep_tools=False):
        """Stream the ask after a round of tools: False when it would not
        open. keep_tools: a correction ask, never the out-of-rounds one."""
        ask = dict(self.create_kwargs, messages=with_tools)
        ask.pop("tool_choice", None)  # forced on the first ask only
        if rounds >= tools.max_rounds() and not keep_tools:
            ask.pop("tools", None)
            ask["messages"] = with_tools + [tools.out_of_rounds(rounds)]
        self.tool_calls = tools.ToolCallCollector() if "tools" in ask else None
        try:
            self.chunks = self.open_ask(ask, not self.enable_thinking)
        except Exception as e:
            safe_err = _safe_provider_error(e, f"{self.model_name} ask_after_tools")
            self.emit_content(
                f"\n\n_{self.model_name} could not answer after its tools: {safe_err}_"
            )
            return False
        self.looped, self.cut_at_limit, _ = self.consume(self.chunks, 0)
        return True

    def add_closing_notices(self):
        """Say why the reply ended short (refused tools, the token cap, a
        loop) at its end."""
        model_name = self.model_name
        if self.tool_refusals:
            # Say so: without tools, nothing in this reply was run or checked.
            self.footnote += (
                f"\n\n_No tools this reply: {model_name} refused them "
                f"({self.tool_refusals[0]}), so nothing here was run or checked._"
            )
        if self.cut_at_limit and not self.looped:
            room = self.sent.get("max_tokens")
            if self.cap and room and room < self.cap:
                # Fitted below our cap: it was the model's context that ran out
                self.notice = (
                    f"\n\n_Stopped: the conversation left only {room:,} tokens of "
                    "the model's context for this answer._"
                )
            elif "max_tokens" in self.sent and room is None:
                # max_tokens was dropped after a context refusal: the server
                # stopped at its own context limit, not our cap.
                self.notice = "\n\n_Stopped: the model reached its context limit._"
            elif self.cap:
                self.notice = (
                    f"\n\n_Stopped at our {self.cap}-token limit ({self.cap_name})._"
                )
            else:
                self.notice = "\n\n_Stopped: the model reached its length limit._"

        if self.looped:
            # Hang up. Where a disconnect reaches the server it aborts the
            # generation; elsewhere it runs on to max_tokens, never forever.
            close = getattr(self.chunks, "close", None)
            if close:
                close()
            where, phrase = self.looped
            self.notice = (
                f"\n\n_Stopped: {model_name} kept repeating "
                f"“{phrase[:80]}” in its {where}. Ask again, or rephrase._"
            )
            print(
                f"[WARN] {model_name} looped in its {where} in {self.room_name}: "
                f"{phrase!r}"
            )
        if not self.notice and self.is_stopped() and not self.buffer.strip():
            # Stop pressed while it was still thinking: without this, its
            # reply was a name over nothing, as if it had answered blank.
            self.notice = "\n\n_Stopped before it answered._"
        if self.notice or self.footnote:
            tail = self.footnote + self.notice
            self.buffer += tail
            socketio.emit(
                "message_chunk",
                {
                    "id": self.msg_id,
                    "content": tail,
                    "username": self.username,
                    "model_name": model_name,
                    "is_first_chunk": self.first_chunk,
                    # A stopped reply keeps its thinking open: it shows why.
                    "keep_thinking_open": bool(self.notice),
                },
                room=self.room_name,
            )

    def share_linked_files(self):
        # A link to a file in this chat's sandbox ("[deck](/tmp/deck.pptx)")
        # is a dead link for the person: share each one & point the link at it,
        # or say there is no such file (fox, 2026-11-01). An /attachments/
        # link no file of this chat has reads as words the same way.
        relinked, shared, missing = self.buffer, [], []
        with app.app_context():
            if self.tool_schemas and "sandbox_share_file" in self.offered:
                relinked, shared, missing = tool_sandbox.export_linked_files(
                    self.tool_context, self.buffer
                )
            dead = dead_attachment_links(relinked, self.room_id)
        if dead:
            relinked = re.sub(
                r"!?\[([^\]\n]*)\]\((/attachments/[^)\s]+)\)",
                lambda m: (
                    f"{m.group(1) or m.group(2)} (no such file in this chat)"
                    if m.group(2) in dead
                    else m.group(0)
                ),
                relinked,
            )
            missing = missing + dead
        if not (shared or missing):
            return
        self.buffer = relinked
        for item in shared:
            self.notify_tool(
                {
                    "tool": "sandbox_share_file",
                    "label": item["path"],
                    "where": "sandbox",
                    "status": "done",
                    # The app shared it, not the model: shown as such,
                    # so a model skipping sandbox_share_file is seen.
                    "auto": True,
                    "sources": [{"url": item["url"], "title": item["filename"]}],
                }
            )
        socketio.emit(
            "message_links",
            {
                "id": self.msg_id,
                "links": {item["path"]: item["url"] for item in shared},
                "missing": missing,
            },
            room=self.room_name,
        )

    def finish(self):
        """Save the whole reply, tell the room it is complete & offer
        follow-ups."""
        msg_id, room_name, buffer = self.msg_id, self.room_name, self.buffer
        stored = False
        # Save the entire completion to the database
        with app.app_context():
            new_message = (
                db.session.query(Message).filter(Message.id == msg_id).one_or_none()
            )
            if (
                new_message is not None
                and new_message.deleted_at is None
                and new_message.superseded_by_id is None
            ):
                new_message.content = buffer
                new_message.thinking = "".join(self.thinking_parts) or None
                new_message.tool_trail = (
                    json.dumps(self.tool_trail) if self.tool_trail else None
                )
                new_message.resume_state = None
                new_message.count_tokens(fresh=True)
                db.session.add(new_message)
                if isinstance(self.room_id, int):
                    room = db.session.get(Room, self.room_id)
                    if room is not None:
                        room.updated_at = int(time.time())
                        db.session.add(room)
                db.session.commit()
                chain.append(
                    self.room_id,
                    room_name,
                    "assistant",
                    messageId=msg_id,
                    model=self.model_name,
                    contentSha256=chain.sha256_text(buffer),
                    thinkingSha256=chain.sha256_text(new_message.thinking),
                    toolsOffered=list(getattr(self, "offered", None) or []),
                    toolEvents=list(self.tool_events),
                )
                chain.checkpoint(self.room_id)
                stored = True

        # The end of a reply is authoritative: its whole text & thinking go
        # with the signal, so a page that missed a chunk (a dropped socket,
        # a tab asleep) never keeps a short reply marked complete.
        live_replies.pop(msg_id, None)
        was_cancelled = bool(cancellation_requests.pop(msg_id, None))
        if not stored:
            socketio.emit("delete_processing_message", msg_id, room=room_name)
            return
        socketio.emit(
            "message_chunk",
            {
                "id": msg_id,
                "content": "",
                "is_complete": True,
                "final": buffer,
                "thinking": "".join(self.thinking_parts) or None,
                "model_name": self.model_name,
                "created_at": self.created_at,
            },
            room=room_name,
        )

        socketio.emit("delete_processing_message", msg_id, room=room_name)
        if isinstance(self.room_id, int):
            with app.app_context():
                room = db.session.get(Room, self.room_id)
                if room is not None:
                    emit_room_stats(room)
        # A reply with no OpenAI client (chat_claude) has nobody to ask.
        asks = self.openai_client is not None and not self.bare
        if asks and followups_enabled() and buffer.strip() and not self.notice:
            if room_name not in stop_requests and not was_cancelled:
                gevent.spawn(
                    suggest_followups,
                    self.openai_client,
                    self.model_name,
                    room_name,
                    msg_id,
                    self.chat_history[-1]["content"] if self.chat_history else "",
                    buffer,
                )


def chat_gpt(
    username,
    room_name,
    model_name="gpt-4o-mini",
    enable_thinking=True,
    tool_context=None,
    resume=None,
):
    """Stream a model's reply into the room, running the tools it calls.
    resume (Message.resume_state & its message_id, from
    resume_interrupted_replies) carries on a reply our server restarted in
    the middle of: same message, its words so far, its conversation, at
    the tool call it was waiting on."""
    asked_as = model_name
    openai_client, model_name = get_openai_client_and_model(model_name)
    is_bare = bare_model(model_name) or bool(tool_context and tool_context.bare)
    seen_ids = set()
    room_id, chat_history = reply_history(
        room_name, model_name, resume, bare=is_bare, seen_ids=seen_ids
    )
    if room_id is None:
        return None
    started = start_reply_message(model_name, room_id, resume)
    if started is None:
        return None
    reply = ReplyStream(
        username,
        room_name,
        model_name,
        room_id,
        started,
        resume,
        enable_thinking,
        openai_client,
        chat_history,
    )
    reply.asked_as.add(asked_as)
    reply.prepare(tool_context, resume)
    live_replies[reply.msg_id] = reply
    _drain_pending_to_reply(reply, seen_ids)
    finished = False
    try:
        finished = stream_reply(reply, resume)
    finally:
        # However it ended (finish & fail drop it themselves, an exception
        # must too), it streams no more & takes no more messages.
        if live_replies.get(reply.msg_id) is reply:
            del live_replies[reply.msg_id]
        cancellation_requests.pop(reply.msg_id, None)
        follow_steering(reply, enable_thinking)
    if finished:
        # Beside us, never inside: titling asks a model, & while we wait on
        # it this reply still counts as streaming (Stop stayed 1-2 s too long
        # on a room's first reply).
        gevent.spawn(title_untitled_room, room_name)


def chat_claude(
    username,
    room_name,
    model_name="anthropic.claude-3-sonnet-20240229-v1:0",
    bare=False,
):
    """Stream an AWS Bedrock Claude model's reply into the room
    (bedrock.py asks & yields its words). chat_gpt's own history, Message
    & ReplyStream carry it, so the room hears & keeps it as any reply;
    it calls no tools, thinks nowhere we see & is tracked in live_replies
    with steerable=False so mid-stream joins see live content and concurrent
    edits are refused."""
    if model_name and model_name not in SYSTEM_USERS:
        SYSTEM_USERS.append(model_name)
    seen_ids = set()
    room_id, chat_history = reply_history(
        room_name, model_name, bare=True, seen_ids=seen_ids
    )
    if room_id is None:
        return None
    is_bare = bool(bare) or bare_model(model_name)
    if not is_bare and isinstance(room_id, int):
        try:
            with app.app_context():
                room = db.session.get(Room, room_id)
                brief = room_brief_message(room.instructions if room else None)
        except Exception:  # noqa: BLE001
            brief = None
        if brief is not None:
            chat_history.insert(0, brief)
    started = start_reply_message(model_name, room_id)
    if started is None:
        return None
    reply = ReplyStream(
        username,
        room_name,
        model_name,
        room_id,
        started,
        None,
        False,
        None,
        chat_history,
    )
    reply.bare = is_bare
    reply.steerable = False
    live_replies[reply.msg_id] = reply
    _drain_pending_to_reply(reply, seen_ids)

    def stopped():
        return reply.is_stopped()

    finished = False
    try:
        try:
            for words in bedrock.stream(
                model_name, chat_history, app.config.get("PROFILE_NAME"), stopped
            ):
                reply.emit_content(words)
        except Exception as e:
            reply.fail(f"AWS Bedrock: {_safe_provider_error(e, 'chat_claude')}")
            # exit early to avoid clobbering the error message.
            return None
        reply.finish()
        finished = True
    finally:
        if live_replies.get(reply.msg_id) is reply:
            del live_replies[reply.msg_id]
        cancellation_requests.pop(reply.msg_id, None)
    if finished:
        # Beside us, never inside: see chat_gpt.
        gevent.spawn(title_untitled_room, room_name)


def stream_reply(reply, resume):
    """chat_gpt's reply, from its first ask to its end. True once it
    finished; False when its first ask failed (the reply is its error)."""
    openai_client, model_name = reply.openai_client, reply.model_name
    try:
        # An endpoint that fails before streaming hands over to another
        # endpoint serving this same model. A resumed reply has nothing to
        # ask yet: it picks up at the tool call it was waiting on.
        reply.chunks = (
            None
            if resume
            else open_with_failover(
                openai_client,
                model_name,
                reply.open_stream,
                on_client=reply._use_client,
            )
        )
    except Exception as e:
        reply.fail(e)
        # exit early to avoid clobbering the error message.
        return False

    if reply.tool_schemas and not resume:
        # The reply's first line names the tools it may call, so a reply
        # that calls none shows whether it had them to call.
        reply.notify_tool({"tool": "offered", "names": reply.offered, "status": "done"})

    reply.first_answer(resume)
    reply.run_tool_rounds(resume)
    reply.correct_dead_links()
    reply.add_closing_notices()
    reply.share_linked_files()
    reply.finish()
    return True


# What a reply linking files that are not there is told (correct_dead_links).
DEAD_LINKS_NOTE = (
    "(Your reply links files that do not exist: {links}. Make & share each "
    "one, or say it is not available. Do not repeat the rest of your reply.)"
)


DELEGATE_SUMMARY_PROMPT = (
    "You watch a coding agent work in a sandbox. From its earlier summary & "
    "the new lines of its log, say in one or two plain sentences what it "
    "has done & what it is doing now. Name concrete results (tests passed, "
    "files written, errors). No preamble, no markdown, no speculation."
)


# The ask after one whose tool call never came through (ReplyStream.lost_call)
LOST_CALL = "(Your tool call did not come through. Make it again, or answer.)"

OVERSEER_PROMPT = (
    "You handed a coding task to an agent & are checking on it. Answer in "
    "one line: CONTINUE, or STEER: <a sentence or two it should act on>, "
    "or STOP: <why it cannot finish>. Steer only when it is off track; "
    "stop only when it is stuck for good."
)


def oversee_delegate(openai_client, model_name, digest):
    """The overseer's one-line review of a delegate (tools/oversight.py):
    the task, how long it has run & since it last moved, its vitals & its
    newest activity."""
    digest = digest if isinstance(digest, dict) else {}
    raw_vitals = digest.get("vitals")
    vitals = raw_vitals if isinstance(raw_vitals, dict) else {}
    raw_plan = vitals.get("plan")
    plan = raw_plan if isinstance(raw_plan, dict) else {}
    raw_files = vitals.get("files")
    files = raw_files if isinstance(raw_files, dict) else {}
    facts = [
        f"Running {digest.get('elapsed')}; last progress {digest.get('since_progress')} ago.",
        f"Plan: {plan.get('done', '?')}/{plan.get('total', '?')} done"
        + (f", now: {plan.get('current')}" if plan.get("current") else ""),
        f"Turn {vitals.get('turn', '?')}; files changed: {files.get('count', 0)}.",
    ]
    response = create_completion_skip_thinking(
        openai_client,
        model=model_name,
        messages=[
            {"role": "system", "content": OVERSEER_PROMPT},
            {
                "role": "user",
                "content": f"Task:\n{str(digest.get('task'))[:4000]}\n\n"
                + "\n".join(facts)
                + f"\n\nIts newest activity:\n{str(digest.get('log_tail'))[-4000:]}",
            },
        ],
        temperature=0.2,
        max_tokens=160,
        timeout=25,
    )
    return strip_reasoning(response.choices[0].message.content or "").strip()


DELEGATE_CLOSING_PROMPT = (
    "A coding agent you watched in a sandbox has ended. From your last "
    "summary, the end of its log & its final answer, say in one or two "
    "plain sentences what it achieved & how it ended. Name concrete "
    "results (tests passed, files written, errors). No preamble, no "
    "markdown, past tense."
)


def summarize_delegate(openai_client, model_name, previous, fresh, final=False):
    """A sentence or two on how a delegate is going (tools/loop.py asks
    about every 15s while its log grows). Best effort: None on failure."""
    try:
        response = create_completion_skip_thinking(
            openai_client,
            model=model_name,
            messages=[
                {
                    "role": "system",
                    "content": (
                        DELEGATE_CLOSING_PROMPT if final else DELEGATE_SUMMARY_PROMPT
                    ),
                },
                {
                    "role": "user",
                    "content": f"Earlier summary:\n{str(previous)[:1000] or '(none)'}"
                    f"\n\nNew log lines:\n{str(fresh)[-6000:]}",
                },
            ],
            temperature=0.3,
            max_tokens=220,
            timeout=20,
        )
        said = strip_reasoning(response.choices[0].message.content or "").strip()
    except Exception as e:  # noqa: BLE001 — the log still shows
        print(f"[WARN] delegate summary failed: {e}")
        return None
    return said or None


def suggest_followups(openai_client, model_name, room_name, msg_id, question, answer):
    """Ask the model that answered for next questions & send them to the
    room as chips under its reply. Best effort: any failure shows none."""
    if isinstance(question, list):  # a vision turn: its text parts
        question = " ".join(
            part.get("text", "") for part in question if isinstance(part, dict)
        )
    try:
        response = create_completion_skip_thinking(
            openai_client,
            model=model_name,
            messages=[
                {"role": "system", "content": FOLLOWUP_PROMPT},
                {
                    "role": "user",
                    "content": f"Question:\n{str(question)[:4000]}\n\n"
                    f"Answer:\n{strip_reasoning(answer)[:6000]}",
                },
            ],
            temperature=0.7,
            max_tokens=120,
        )
        suggestions = parse_followups(
            strip_reasoning(response.choices[0].message.content)
        )
    except Exception as e:
        print(f"[WARN] Follow-up suggestions failed: {e}")
        return
    if suggestions:
        socketio.emit(
            "followup_suggestions",
            {"message_id": msg_id, "suggestions": suggestions},
            room=room_name,
        )


# Characters of each message a title reads: enough for the gist.
TITLE_MESSAGE_CHARS = 500


def gpt_generate_room_title(messages):
    """
    Generate a title for the room based on a list of messages.

    Returns None when no model is reachable — callers keep the old title.
    """
    openai_client, model_name = get_openai_client_and_model()
    if openai_client is None:
        print("[WARN] No model available for room title generation")
        return None

    # One system instruction first, then the conversation as one user turn:
    # chat templates such as Qwen's refuse a system message anywhere but
    # first ("System message must be at the beginning"), and a transcript
    # never asks the model to continue anyone's turn.
    transcript = "\n\n".join(
        f"{msg.username}: {(msg.content or '')[:TITLE_MESSAGE_CHARS]}"
        for msg in reversed(messages)
        if msg.content and not msg.is_base64_image()
    )
    if not transcript:
        return None
    chat_history = [
        {
            "role": "system",
            "content": "Reply with only a short title (at most 8 words) for "
            "the conversation you are given. No quotes, no punctuation at "
            "the end.",
        },
        {"role": "user", "content": transcript},
    ]

    # Interaction with LLM to generate summary
    # For example, using OpenAI's GPT model
    try:
        response = create_completion_skip_thinking(
            openai_client,
            messages=chat_history,
            model=model_name,  # or any appropriate model
            max_tokens=20,
            n=1,
        )
    except Exception as e:
        print(f"[WARN] Room title generation failed: {e}")
        return None

    raw = response.choices[0].message.content if response.choices else None
    if not raw:
        return None
    title = strip_reasoning(raw)
    return title.replace('"', "").strip() or None


# Most recent messages a first title reads; a new chat has only a few.
TITLE_CONTEXT_MESSAGES = 20
# An untitled room is titled on join once it holds a message & a reply.
TITLE_MIN_MESSAGES = 2
# Rooms currently being auto-titled & rooms whose last auto-title failed
# (cooldown prevents repeated reconnects from hammering a failing model).
_titling_rooms = set()
_titling_failed_at = Recent(1000)
TITLE_RETRY_COOLDOWN_S = 60


def _should_auto_title(room_name):
    if room_name in _titling_rooms:
        return False
    failed_at = _titling_failed_at.get(room_name)
    if failed_at is not None and time.time() - failed_at < TITLE_RETRY_COOLDOWN_S:
        return False
    return True


def backfill_titles():
    """Title every untitled room holding a conversation, so Your chats &
    Public chats show titles, not slugs (`python app.py --backfill-titles`).
    Returns (titled, tried)."""
    with app.app_context():
        names = [
            room.name
            for room in Room.query.filter(Room.title.is_(None)).all()
            if Message.visible(room.id).count() >= TITLE_MIN_MESSAGES
        ]
    titled = 0
    for name in names:
        title_untitled_room(name)
        with app.app_context():
            room = Room.query.filter_by(name=name).first()
            if room and room.title:
                titled += 1
                print(f"[INFO] {name} -> {room.title}")
    return titled, len(names)


def title_untitled_room(room_name):
    """Name a room after its first model reply, as chat apps do, so our
    sidebars show a title instead of a room's slug from the start. A room
    that already has a title keeps it (/title new replaces one on demand).
    """
    if not _should_auto_title(room_name):
        return
    _titling_rooms.add(room_name)
    try:
        with app.app_context():
            room = Room.query.filter_by(name=room_name).first()
            if room is None or room.title:
                return
            recent = (
                Message.visible(room.id)
                .order_by(Message.id.desc())
                .limit(TITLE_CONTEXT_MESSAGES)
                .all()
            )
            try:
                title = " ".join((gpt_generate_room_title(recent) or "").split())[:100]
            except Exception as e:
                # Best effort: a reply with no content (a model that only
                # reasoned) or no choices never breaks the reply it follows.
                print(f"[WARN] Room title generation failed: {e}")
                _titling_failed_at[room_name] = time.time()
                return
            if not title:
                _titling_failed_at[room_name] = time.time()
                return
            _titling_failed_at.pop(room_name, None)
            # The model call yields to other greenlets: another join or reply may
            # have titled this room meanwhile, or someone ran /title new. Save
            # only while the room is still untitled, in one conditional UPDATE.
            saved = Room.query.filter(
                Room.id == room.id, db.or_(Room.title.is_(None), Room.title == "")
            ).update({"title": title}, synchronize_session=False)
            db.session.commit()
            if not saved:
                return
            db.session.refresh(room)
            socketio.emit("update_room_title", {"title": title}, room=room.name)
            emit_room_list_update(
                room, {"id": room.id, "name": room.name, "title": title}
            )
    finally:
        _titling_rooms.discard(room_name)


def retitle_room(room):
    """A fresh title from a room's conversation, saved & sent to its page &
    every sidebar showing it; None when no model answered."""
    room_id = room.id
    recent = (
        Message.visible(room_id)
        .order_by(Message.id.desc())
        .limit(TITLE_CONTEXT_MESSAGES)
        .all()
    )
    try:
        title = " ".join((gpt_generate_room_title(recent) or "").split())[:100]
    except Exception as e:
        print(f"[WARN] Room title generation failed: {e}")
        return None
    if not title:
        return None
    room = db.session.get(Room, room_id)
    if room is None:
        return None
    set_room_title(room, title)
    return title


def set_room_title(room, title):
    """Save a room's title & tell its page & every sidebar showing it."""
    room.title = title
    db.session.add(room)
    db.session.commit()
    socketio.emit("update_room_title", {"title": title}, room=room.name)
    emit_room_list_update(room, {"id": room.id, "name": room.name, "title": title})


def generate_new_title(room_name, username):
    with app.app_context():
        room = Room.query.filter_by(name=room_name).first()
        if room is None:
            return
        new_title = retitle_room(room)
        if not new_title:
            # No model reachable or room gone — keep the existing title.
            return
        room = Room.query.filter_by(name=room_name).first()
        if room is None:
            return

        # Optionally, send a confirmation message to the room
        confirmation_message = f"New title created: {new_title}"
        new_message = Message(
            username=username, content=confirmation_message, room_id=room.id
        )
        db.session.add(new_message)
        db.session.commit()
        chain.append(
            room.id,
            room.name,
            "user",
            messageId=new_message.id,
            username=username,
            contentSha256=chain.sha256_text(confirmation_message),
        )
        socketio.emit(
            "chat_message",
            {
                "id": new_message.id,
                "username": username,
                "content": confirmation_message,
            },
            room=room_name,
        )


def generate_image(room_name, message, username, model):
    """An image for `message` from the image model picked, asked of the
    endpoint that lists it, kept in our blob store as an attachment of the
    room & posted as the model's reply: its markdown with the prompt as the
    model revised it (when it says), like any file in a chat (served under
    the room's rule)."""
    import html

    image, error, revised_prompt = None, "it sent no image", ""
    response = None
    try:
        endpoints = endpoints_for_model(model)
        found = healthy_endpoint_for_model(model)
        first_client = (
            found[0]
            if found
            else (endpoints[0][0] if endpoints else get_client_for_model(model))
        )
        if first_client is None:
            error = f"image model {model} is not configured"
        else:
            response = open_with_failover(
                first_client,
                model,
                lambda client: client.images.generate(**image_request(model, message)),
            )
            first = response.data[0]
            if getattr(first, "b64_json", None):
                image = base64.b64decode(first.b64_json)
            revised_prompt = getattr(first, "revised_prompt", None) or ""
    except Exception as e:
        error = _safe_provider_error(e, f"{model} generate_image")

    with app.app_context():
        room = Room.query.filter_by(name=room_name).first()
        if room is None:
            return
        if image is None:
            content = f"Error generating image with {model}: {html.escape(str(error))}"
        else:
            mime = "image/" + (getattr(response, "output_format", None) or "png")
            attachment = save_attachment(
                room.id, image, "image." + mime.split("/")[1], mime, username
            )
            content = attachment_markdown(attachment, message[:200])
            if revised_prompt:
                content += "\n\n" + html.escape(revised_prompt)
        new_message = Message(username=model, content=content, room_id=room.id)
        db.session.add(new_message)
        room.updated_at = int(time.time())
        db.session.add(room)
        db.session.commit()
        chain.append(
            room.id,
            room.name,
            "assistant",
            messageId=new_message.id,
            model=model,
            contentSha256=chain.sha256_text(content),
        )
        # Its "Processing..." placeholder goes (the oldest one in the room).
        socketio.emit("delete_processing_message", new_message.id, room=room_name)
        socketio.emit(
            "chat_message",
            {
                "id": new_message.id,
                "username": model,
                "content": content,
                "from_model": True,
            },
            room=room_name,
        )


def startup_summary():
    """What this server offers beside its models, one line a part, for the
    log on start: tools, chat settings & the site. Counts & names only:
    never a key, an email or a database password."""
    from repetition_guard import repeat_limit
    from sqlalchemy.engine import make_url

    policy = tools.policy
    on = lambda flag: "on" if flag else "off"  # noqa: E731
    egress = len(policy.egress_users())
    parts = []
    if policy.web_search_enabled():
        parts.append(
            f"web_search (our server for {egress} egress user"
            f"{'' if egress == 1 else 's'}, everyone else's own browser)"
        )
    if policy.web_crawl_enabled():
        parts.append("web_fetch (egress users)")
    if policy.unsandbox_configured():
        guests = policy.run_code_enabled(signed_in=False)
        parts.append(f"run_code ({'everyone' if guests else 'signed in only'})")
    if policy.sandbox_enabled():
        parts.append(
            f"sandbox ({policy.sandbox_image() or 'unsandbox default image'}, "
            f"frozen idle {policy.sandbox_idle()}s, kept "
            f"{policy.sandbox_retention_days() or 'forever'}d) + sandbox_share_file"
        )
        if policy.delegate_enabled():
            parts.append(
                f"delegate (summaries {on(policy.delegate_summaries_enabled())})"
            )
        else:
            parts.append("delegate off (needs OPENCOMPLETION_PUBLIC_URL)")
    elif not policy.unsandbox_configured():
        parts.append("no unsandbox tools (UNSANDBOX keys unset)")
    lines = [
        "Loaded tools: "
        + (", ".join(parts) if parts else "none")
        + f"; up to {policy.max_rounds()} rounds a reply"
    ]

    sampling = chat_sampling("model")
    lines.append(
        f"Loaded chat settings: temperature {sampling.get('temperature')}, "
        f"top_p {sampling.get('top_p')}, "
        f"top_k {(sampling.get('extra_body') or {}).get('top_k', 'off')}, "
        f"max_tokens {sampling.get('max_tokens', 'no cap')}, "
        f"thinking budget {thinking_budget() or 'off'}, "
        f"repeat limit {repeat_limit() or 'off'}, "
        f"follow-ups {on(followups_enabled())}, "
        f"uploads {max_upload_bytes() // (1024 * 1024)} MB"
    )

    database = make_url(app.config["SQLALCHEMY_DATABASE_URI"])
    try:
        with app.app_context():
            revision = db.session.execute(
                db.text("SELECT version_num FROM alembic_version")
            ).scalar()
    except Exception:  # noqa: BLE001 — a fresh database has no stamp yet
        revision = None
    lines.append(
        f"Loaded site: {os.environ.get('OPENCOMPLETION_BRAND') or 'OpenCompletion'}"
        f", public url {policy.public_url() or 'unset'}"
        f", database {database.render_as_string(hide_password=True)}"
        f" at migration {revision or 'unstamped'}"
    )
    return lines


def backfill_blobs():
    """Move every base64 image kept inside a message (DALL-E replies &
    vision images from before blob_store) into our blob store, the message
    linking it instead (`python app.py --backfill-blobs`). Returns
    (images moved, messages changed)."""
    moved = changed = 0
    with app.app_context():
        found = Message.query.filter(
            Message.deleted_at.is_(None),
            Message.content.contains(";base64,"),
        ).all()
        for msg in found:
            room = db.session.get(Room, msg.room_id)
            had_chain = bool(room is not None and chain.events(chain.chain_of(room)))
            content, count = inline_images_to_attachments(
                msg.content, msg.room_id, msg.username or "system"
            )
            if count:
                msg.content = content
                db.session.commit()
                if had_chain:
                    room = db.session.get(Room, msg.room_id)
                    if room is not None:
                        chain.append(
                            room.id,
                            room.name,
                            "edit",
                            messageId=msg.id,
                            username=msg.username,
                            contentSha256=chain.sha256_text(content),
                            by="system",
                        )
                moved += count
                changed += 1
                print(f"[INFO] message {msg.id}: {count} image(s) -> blob store")
    return moved, changed


def cancel_generation(room_name):
    """Stop active replies streaming in `room_name` via `stop_requests`
    (matching the Stop button), without resurrecting deleted rooms or
    leaking non-live message IDs into `cancellation_requests`."""
    with app.app_context():
        room = Room.query.filter_by(name=room_name).first()
        if room is None:
            return
    _clear_pending_replies(room_name, keep_after_stop=True)
    count = streaming_replies.get(room_name, 0)
    live_in_room = [
        msg_id for msg_id, r in list(live_replies.items()) if r.room_name == room_name
    ]
    if count or live_in_room:
        if count:
            stop_requests.add(room_name)
        for msg_id in live_in_room:
            cancellation_requests[msg_id] = True
        socketio.emit(
            "chat_message",
            {
                "id": notice_id(),
                "username": "System",
                "content": "_Stopping active replies in this room._",
            },
            room=room_name,
        )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Run the SocketIO application with optional configurations."
    )
    parser.add_argument(
        "--profile",
        help="AWS profile name, for Bedrock's Claude models (bedrock.py)",
        default=None,
    )
    # Still accepted, so old start commands keep working.
    parser.add_argument(
        "--local-activities",
        action="store_true",
        help="No longer needed: activities always load from research/; "
        "accepted & ignored",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5001,
        help="Port number to run the SocketIO server on (default: 5001)",
    )
    parser.add_argument(
        "--backfill-titles",
        action="store_true",
        help="Title every untitled room that holds a conversation, then exit",
    )
    parser.add_argument(
        "--backfill-blobs",
        action="store_true",
        help="Move base64 images inside messages into our blob store, then exit",
    )
    parser.add_argument(
        "--chain-check",
        action="store_true",
        help="Verify every room's hash chain (deleted rooms' too), then exit",
    )
    parser.add_argument(
        "--harvest",
        nargs="?",
        const=os.path.join("instance", "harvest"),
        metavar="DIR",
        help="Write our tool calls' repair evidence as lane files, report, exit",
    )
    args = parser.parse_args()

    # A deploy is a restart: our database follows our code before anything
    # reads it (db_migrate.py). A migration that fails stops us here.
    import db_migrate

    print(db_migrate.bring_up_to_date(app))

    if args.chain_check:
        with app.app_context():
            reports = [chain.verify(key) for key in chain.chains()]
        for r in reports:
            print(
                f"{'ok ' if r['ok'] else 'BAD'} {r['chain']} ({r['room']}): "
                f"{r['entries']} events, {r['state']}"
                + ("" if r["room_alive"] else ", room deleted")
                + (
                    f", breaks {r['breaks']} first at {r['first_break']} ({r['first_break_reason']})"
                    if r["breaks"]
                    else ""
                )
                + (f", seq gaps {r['seq_gaps'][:5]}" if r["seq_gaps"] else "")
                + (
                    f", bad checkpoints {r['bad_checkpoints'][:5]}"
                    if r["bad_checkpoints"]
                    else ""
                )
                + (
                    f", changed messages {r['content_mismatches'][:10]}"
                    if r["content_mismatches"]
                    else ""
                )
            )
        bad = sum(not r["ok"] for r in reports)
        print(f"{len(reports)} chain(s), {bad} with a problem.")
        raise SystemExit(1 if bad else 0)

    if args.harvest:
        import harvest

        from models import RoomEvent

        with app.app_context():
            messages = (
                db.session.query(
                    Message.id, Message.room_id, Message.username, Message.tool_trail
                )
                .filter(Message.tool_trail.isnot(None))
                .yield_per(500)
            )
            events = (
                db.session.query(
                    RoomEvent.chain,
                    RoomEvent.room_id,
                    RoomEvent.message_id,
                    RoomEvent.type,
                    RoomEvent.line,
                )
                .filter(RoomEvent.type.in_(["tool", "assistant"]))
                .order_by(RoomEvent.id)
                .yield_per(500)
            )
            live = {chain.chain_of(room) for room in Room.query}
            summary = harvest.harvest(messages, events, live, args.harvest)
        print("\n".join(harvest.report(summary)))
        raise SystemExit(0)

    if args.backfill_blobs:
        moved, changed = backfill_blobs()
        print(f"Moved {moved} image(s) out of {changed} message(s).")
        raise SystemExit(0)

    if args.backfill_titles:
        titled, tried = backfill_titles()
        print(f"Titled {titled} of {tried} untitled rooms.")
        raise SystemExit(0 if titled == tried else 1)

    # Beside "Loaded models" above: what speech & the classifier offer.
    import classifier
    from routes import speech

    speech.log_startup()
    classifier_line = classifier.describe()
    if classifier_line:
        classifier_bases = classifier.instances()
        for label, listed in classifier.list_models().items():
            base = classifier_bases[label]["base"]
            if isinstance(listed, list):
                listed = f"{len(listed)} models"
            print(f"[DEBUG] {base} listed classifier models: {listed}")
        print("Loaded", classifier_line)
    else:
        print("Loaded classifier: none configured")
    for line in startup_summary():
        print(line)
    # Replies a restart cut off while a delegate ran pick up where they were.
    gevent.spawn_later(2, resume_interrupted_replies)
    app.config["PROFILE_NAME"] = args.profile

    # Run the SocketIO server with the specified port
    # Disable reloader to avoid gevent fork compatibility issues
    socketio.run(app, host="0.0.0.0", port=args.port, use_reloader=False)
