"""Keyless web search across five vendors' public free tiers.

Standalone, stdlib-only, transferable. Drop this file into any project
(our multiplatform agent, a crawler, a bot) and call ``search()`` — no
API keys, no accounts, no third-party libraries, no MCP client layer.

How it works
------------
Five search vendors operate public anonymous free tiers (the same
endpoints hermes-agent's keyless tier and the opencode CLI default to):

- Exa       https://mcp.exa.ai/mcp            JSON-RPC POST, SSE reply
- Parallel  https://search.parallel.ai/mcp    JSON-RPC POST, JSON reply
- Tavily    https://api.tavily.com/search     keyless header mode
- Firecrawl https://api.firecrawl.dev/v2/search   public cloud, no auth
- Keenable  https://api.keenable.ai/v1/search/public   app-title header

Exa and Parallel expose theirs as "MCP" endpoints, but a tools/call is
just an HTTPS POST with a JSON-RPC 2.0 body — this module speaks that
shape directly with urllib. No MCP protocol layer, no SDK, no client
state, no session handshake.

Requests round-robin across the vendor ring (cursor seeded per process
so a fleet spreads evenly; advances per request so one process rotates
too). A rate-limit-shaped failure fails over to the next ring vendor
until one serves or the ring is exhausted; any other failure stops the
walk (a malformed query fails everywhere). ``served_by`` in the result
names the vendor that actually answered.

Privacy: no user identifiers are ever sent. Parallel's free tier wants
a ``session_id`` for rate limiting; we send a random per-process UUID
(rotates every restart, never persisted). The only identity header is
an app name (module constant ``APP_NAME``) on vendors that require one.

Robots: these are search APIs, not page crawls — the vendors do the
crawling server-side under their own policies. None of the five hosts
publishes a robots.txt (verified 2026-08-20).
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import urllib.parse
import uuid

from tools import mcp_wire as _wire

logger = logging.getLogger(__name__)

# Identifies this app to vendors that want an app name (Keenable requires
# one; others get it as User-Agent). Change when transplanting this module
# into another project.
APP_NAME = 'opencompletion'

EXA_MCP_URL = 'https://mcp.exa.ai/mcp'
PARALLEL_MCP_URL = 'https://search.parallel.ai/mcp'
TAVILY_API_URL = 'https://api.tavily.com'
FIRECRAWL_API_URL = 'https://api.firecrawl.dev'
KEENABLE_API_URL = 'https://api.keenable.ai'

DEFAULT_TIMEOUT = 30
MAX_LIMIT = 50

# Rate-limit correlation id for Parallel's free tier — random per process,
# never persisted, derived from nothing.
_SESSION_ID = uuid.uuid4().hex


class KeylessSearchError(RuntimeError):
    """A keyless search call failed (transport, throttle, or vendor error)."""

    def __init__(self, message, http_status=None):
        super().__init__(message)
        self.http_status = http_status


_RATE_LIMIT_MARKERS = ('rate limit', 'rate-limit', 'ratelimit',
                       'too many requests', 'quota exceeded',
                       'slow down')
_HTTP_429_RE = re.compile(r'\b429\b')


def _is_rate_limitish(exc_or_message):
    """Heuristic: does an error look like free-tier throttling?"""
    if getattr(exc_or_message, 'http_status', None) == 429:
        return True
    lowered = str(exc_or_message or '').lower()
    return (any(marker in lowered for marker in _RATE_LIMIT_MARKERS)
            or bool(_HTTP_429_RE.search(lowered)))


def _should_failover(exc):
    """Return True for throttles, transport outages, and non-400 HTTP errors."""
    if _is_rate_limitish(exc):
        return True
    status = getattr(exc, 'http_status', None)
    return status is None or status != 400


def _clean_limit(limit, default=5):
    """Validate and clamp *limit* into 1..MAX_LIMIT."""
    if isinstance(limit, bool) or limit is None:
        return default
    try:
        val = float(limit)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return min(max(1, int(val)), MAX_LIMIT)


def _clean_timeout(timeout, default=DEFAULT_TIMEOUT):
    """Validate *timeout* as a positive finite float."""
    if isinstance(timeout, bool) or timeout is None:
        return float(default)
    try:
        val = float(timeout)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(val) or val <= 0:
        return float(default)
    return val


def _safe_http_url(url):
    """Return *url* stripped if it is an http(s) URL with a host, else ''."""
    if not isinstance(url, str):
        return ''
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return ''
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() in ('http', 'https') and parsed.netloc:
        return cleaned
    return ''


def _loads_json_dict(text):
    """Parse *text* as a JSON object; raise KeylessSearchError otherwise."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise KeylessSearchError(f'malformed vendor JSON: {exc}') from exc
    if not isinstance(data, dict):
        raise KeylessSearchError('malformed vendor JSON: expected object')
    return data


def _normalize_results(items, limit, desc_fn):
    if not isinstance(items, list):
        return []
    results = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = _safe_http_url(item.get('url'))
        if not url:
            continue
        title = item.get('title')
        results.append({
            'url': url,
            'title': '' if title is None else str(title),
            'description': desc_fn(item),
            'position': len(results) + 1,
        })
        if len(results) >= limit:
            break
    return results


# ── Transport ─────────────────────────────────────────────────────


def _http_json(url, payload=None, headers=None, timeout=DEFAULT_TIMEOUT):
    """POST *payload* as JSON (or GET when None) and return the body text.

    Raises KeylessSearchError on transport failures and non-2xx statuses,
    carrying the status code + body head so throttle detection can see
    a 429. The transport itself is mcp_wire.http_post_json — one urllib
    primitive.
    """
    try:
        _status, _headers, body = _wire.http_post_json(
            url, payload, headers=headers, timeout=timeout,
            user_agent=APP_NAME)
    except _wire.JsonRpcError as exc:
        raise KeylessSearchError(str(exc), http_status=exc.http_status) from exc
    return body


def _parse_jsonrpc_body(body):
    """Extract the text of a tools/call response.

    Handles plain-JSON bodies and SSE (``data: {...}`` lines) — Exa
    answers as an event stream, Parallel as direct JSON. Raises
    KeylessSearchError for JSON-RPC errors and isError tool results
    (e.g. a free-tier rate-limit message). The parsing lives in
    mcp_wire; this wrapper only owns the exception type the ring
    routes on.
    """
    try:
        text, is_error = _wire.tool_text(_wire.jsonrpc_result(body))
    except _wire.JsonRpcError as exc:
        raise KeylessSearchError(str(exc)) from exc
    if is_error:
        raise KeylessSearchError(text or 'tool call failed')
    if not text:
        raise KeylessSearchError('unrecognized response shape')
    return text


def _jsonrpc_call(url, tool, arguments, timeout=DEFAULT_TIMEOUT):
    """POST a JSON-RPC 2.0 tools/call and return its text payload."""
    payload = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
               'params': {'name': tool, 'arguments': arguments}}
    return _parse_jsonrpc_body(_http_json(url, payload, timeout=timeout))


# ── Vendors — each returns [{url, title, description, position}] ──


def _parallel_desc(item):
    excerpts = item.get('excerpts')
    if isinstance(excerpts, list):
        return ' '.join(str(x) for x in excerpts if x is not None)
    return '' if excerpts is None else str(excerpts)


def _str_or_empty(value):
    return '' if value is None else str(value)


def exa_search(query, limit=5, timeout=DEFAULT_TIMEOUT):
    """Exa keyless search. Reply is formatted text blocks split by ---."""
    limit = _clean_limit(limit)
    text = _jsonrpc_call(EXA_MCP_URL, 'web_search_exa',
                         {'query': query, 'numResults': limit},
                         timeout=timeout)
    results = []
    for block in text.split('\n---\n'):
        title = ''
        url = ''
        highlight_lines = []
        in_highlights = False
        for line in block.splitlines():
            stripped = line.strip()
            if stripped.startswith('Title:'):
                title = stripped[len('Title:'):].strip()
                in_highlights = False
            elif stripped.startswith('URL:'):
                url = stripped[len('URL:'):].strip()
                in_highlights = False
            elif stripped.startswith('Highlights:'):
                in_highlights = True
            elif stripped.startswith(('Published:', 'Author:')):
                in_highlights = False
            elif in_highlights and stripped:
                highlight_lines.append(stripped)
        safe_url = _safe_http_url(url)
        if safe_url:
            results.append({'url': safe_url, 'title': title,
                            'description': ' '.join(highlight_lines),
                            'position': len(results) + 1})
        if len(results) >= limit:
            break
    return results


def parallel_search(query, limit=5, timeout=DEFAULT_TIMEOUT):
    """Parallel keyless search. Reply text payload is itself JSON."""
    limit = _clean_limit(limit)
    text = _jsonrpc_call(PARALLEL_MCP_URL, 'web_search',
                         {'objective': query, 'search_queries': [query],
                          'session_id': _SESSION_ID},
                         timeout=timeout)
    data = _loads_json_dict(text)
    return _normalize_results(data.get('results'), limit, _parallel_desc)


def tavily_search(query, limit=5, timeout=DEFAULT_TIMEOUT):
    """Tavily keyless search — normal API + X-Tavily-Access-Mode header."""
    limit = _clean_limit(limit)
    body = _http_json(f'{TAVILY_API_URL}/search',
                      {'query': query, 'max_results': limit},
                      headers={'X-Client-Name': APP_NAME,
                               'X-Tavily-Access-Mode': 'keyless'},
                      timeout=timeout)
    data = _loads_json_dict(body)
    return _normalize_results(
        data.get('results'), limit, lambda r: _str_or_empty(r.get('content')))


def firecrawl_search(query, limit=5, timeout=DEFAULT_TIMEOUT):
    """Firecrawl public cloud search — no auth header at all."""
    limit = _clean_limit(limit)
    body = _http_json(f'{FIRECRAWL_API_URL}/v2/search',
                      {'query': query, 'limit': limit},
                      timeout=timeout)
    data = _loads_json_dict(body)
    envelope = data.get('data')
    web = envelope.get('web') if isinstance(envelope, dict) else None
    return _normalize_results(
        web, limit, lambda r: _str_or_empty(r.get('description')))


def keenable_search(query, limit=5, timeout=DEFAULT_TIMEOUT):
    """Keenable public search — requires the app-title header."""
    limit = _clean_limit(limit)
    body = _http_json(f'{KEENABLE_API_URL}/v1/search/public',
                      {'query': query, 'max_results': limit},
                      headers={'X-Keenable-Title': APP_NAME},
                      timeout=timeout)
    data = _loads_json_dict(body)
    return _normalize_results(
        data.get('results'), limit,
        lambda r: _str_or_empty(r.get('snippet') or r.get('description')))


# ── Round-robin ring + rate-limit failover ────────────────────────

RING = ('exa', 'parallel', 'tavily', 'firecrawl', 'keenable')

_SEARCHERS = {'exa': exa_search, 'parallel': parallel_search,
              'tavily': tavily_search, 'firecrawl': firecrawl_search,
              'keenable': keenable_search}

# Per-process cursor, seeded by the random session id so a fleet of
# processes spreads evenly across all five free tiers; advances once per
# unpinned request so a single process also rotates.
_ring_lock = threading.Lock()
_ring_cursor = int(_SESSION_ID, 16) % len(RING)


def _ring_order(vendor=None):
    """Vendor walk order. Pinned vendor starts the walk (rotation off);
    unpinned requests start at the cursor and advance it."""
    global _ring_cursor
    if vendor in RING:
        start = RING.index(vendor)
    else:
        with _ring_lock:
            start = _ring_cursor
            _ring_cursor = (_ring_cursor + 1) % len(RING)
    return [RING[(start + i) % len(RING)] for i in range(len(RING))]


def _vendor_timeout(clean_timeout, deadline, attempt):
    if attempt == 0:
        return clean_timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    return min(clean_timeout, remaining)


def _log_failover(name, order, index, throttled):
    nxt = order[index + 1] if index + 1 < len(order) else None
    if nxt:
        logger.info('keyless %s %s; failing over to %s',
                    name, 'throttled' if throttled else 'failed', nxt)


def _exhausted_error(last_error, order, all_throttled):
    label = 'throttled' if all_throttled else 'failed'
    return f'{last_error} (all keyless vendors {label}: {", ".join(order)})'


def search(query, limit=5, vendor=None, timeout=DEFAULT_TIMEOUT):
    """Keyless web search with ring failover.

    Returns ``{'success': True, 'served_by': <vendor>, 'results': [...]}``
    where each result is ``{url, title, description, position}``, or
    ``{'success': False, 'error': <str>}``. Never raises.

    ``vendor`` pins the walk's entry point (one of ``RING``); otherwise
    the round-robin cursor picks it. Throttles and vendor transport/HTTP
    outages advance to the next ring vendor up to the overall deadline;
    HTTP 400 (bad query) stops the walk.
    """
    if not query or not str(query).strip():
        return {'success': False, 'error': 'query required'}
    clean_limit = _clean_limit(limit)
    clean_timeout = _clean_timeout(timeout)
    deadline = time.monotonic() + max(clean_timeout, float(DEFAULT_TIMEOUT))
    order = _ring_order(vendor)
    last_error = ''
    all_throttled = True
    for i, name in enumerate(order):
        vendor_timeout = _vendor_timeout(clean_timeout, deadline, i)
        if vendor_timeout is None:
            break
        try:
            results = _SEARCHERS[name](
                str(query), limit=clean_limit, timeout=vendor_timeout)
            return {'success': True, 'served_by': name, 'results': results}
        except (KeylessSearchError, _wire.JsonRpcError, OSError) as exc:
            last_error = str(exc)
            throttled = _is_rate_limitish(exc)
            all_throttled = all_throttled and throttled
            if not _should_failover(exc):
                return {'success': False, 'served_by': name,
                        'error': f'{name}: {last_error}'}
            _log_failover(name, order, i, throttled)
        except Exception as exc:  # noqa: BLE001 — vendor payload drift
            return {'success': False, 'served_by': name,
                    'error': f'{name}: unexpected payload: {exc}'}
    return {'success': False,
            'error': _exhausted_error(last_error, order, all_throttled)}


if __name__ == '__main__':
    import sys
    q = ' '.join(sys.argv[1:]) or 'permacomputer manifesto'
    print(json.dumps(search(q), indent=2))
