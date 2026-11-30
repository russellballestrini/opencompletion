# This is free software for the public good of a permacomputer hosted at
# permacomputer.com, an always-on computer by the people, for the people.
# One which is durable, easy to repair, & distributed like tap water
# for machine learning intelligence.
"""JSON-RPC 2.0 over HTTPS POST, with the SSE reply shape — nothing more.

"MCP over Streamable HTTP" is an HTTPS POST carrying a JSON-RPC body,
answered as plain JSON or as an SSE event stream whose ``data:`` lines
carry the same JSON. This module speaks that wire shape with urllib
and stops there: no protocol layer, no SDK, no session state, no
discovery, no OAuth. Its caller is ``keyless_search.py`` (Exa and
Parallel answer ``tools/call`` this way, no auth). Lifted out of
keyless_search on 2026-09-12 so the SSE parser exists once.

Stdlib-only and transferable: drop it next to any script that needs
to POST a ``tools/call``.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TIMEOUT = 30
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
_MAX_ERROR_BODY_BYTES = 4096
_SSE_LINE_RE = re.compile(r'\r\n|\r|\n')


class JsonRpcError(RuntimeError):
    """Transport failure, non-2xx status, JSON-RPC ``error`` member, or
    an unrecognizable body. ``http_status`` is set for the HTTP case so
    a caller can tell a 429 from a 401 without parsing the message."""

    def __init__(self, message, http_status=None):
        super().__init__(message)
        self.http_status = http_status


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so POST bodies and headers cannot be
    replayed to a different origin or internal address."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise JsonRpcError(f'unexpected HTTP redirect ({code})',
                           http_status=code)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = (
        http_error_302)


_DEFAULT_URLOPEN = urllib.request.urlopen
_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _validate_http_url(url):
    parsed = urllib.parse.urlsplit(str(url or ''))
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
        raise JsonRpcError(f'unsupported URL scheme or host: {url!r}')


def _open_request(request, timeout):
    if urllib.request.urlopen is not _DEFAULT_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)


def _read_bounded(stream, max_bytes):
    try:
        raw = stream.read(max_bytes + 1)
    except TypeError:
        raw = stream.read()
    if len(raw) > max_bytes:
        raise JsonRpcError(f'response body exceeded {max_bytes} bytes')
    return raw


def http_post_json(url, payload, headers=None, timeout=DEFAULT_TIMEOUT,
                   user_agent='unclose'):
    """POST *payload* as JSON (GET when None). Returns
    ``(status, response_headers, body_text)``.

    Raises JsonRpcError on transport failure, redirects, oversized bodies,
    and non-2xx statuses, carrying the status code and the body head.
    Request headers are never echoed into the error — a bearer token must
    not travel into a tool result or a log line.
    """
    _validate_http_url(url)
    merged = {'User-Agent': user_agent,
              'Accept': 'application/json, text/event-stream'}
    merged.update(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        merged['Content-Type'] = 'application/json'
    request = urllib.request.Request(url, data=data, headers=merged)
    try:
        with _open_request(request, timeout) as response:
            raw = _read_bounded(response, MAX_RESPONSE_BYTES)
            body = raw.decode('utf-8', errors='replace')
            # Tolerant of minimal fakes: the fields a test double omits
            # read as a plain 200 with no headers.
            status = getattr(response, 'status', None) or 200
            hdrs = getattr(response, 'headers', None)
            return status, dict(hdrs.items()) if hdrs else {}, body
    except JsonRpcError:
        raise
    except urllib.error.HTTPError as exc:
        body = ''
        try:
            body = exc.read(_MAX_ERROR_BODY_BYTES).decode(
                'utf-8', errors='replace')[:300]
        except Exception:
            pass
        raise JsonRpcError(f'HTTP {exc.code}: {body}',
                           http_status=exc.code) from exc
    except Exception as exc:
        raise JsonRpcError(f'request failed: {exc}') from exc


def _sse_payloads(body):
    """Yield candidate ``data`` payloads of the SSE events in *body*.

    Each ``data:`` line is yielded on its own first — the shape every
    stream observed so far uses, one JSON object per line, and the one
    a proxy that drops blank lines between events still preserves.
    Consecutive ``data:`` lines of one blank-line-delimited event are
    then yielded joined with a newline, which is what the SSE spec
    means by a multi-line payload. A caller that parses JSON skips
    whichever reading is not one.
    """
    chunk = []
    for line in _SSE_LINE_RE.split(body) + ['']:
        if line.startswith('data:'):
            payload = line[5:]
            if payload.startswith(' '):
                payload = payload[1:]
            chunk.append(payload)
            yield payload
        elif not line.strip() and chunk:
            if len(chunk) > 1:
                yield '\n'.join(chunk)
            chunk = []


def jsonrpc_messages(body):
    """Every JSON-RPC object in a reply body — a plain JSON document, a
    JSON batch, or the ``data:`` events of an SSE stream. Non-JSON
    payloads are skipped (a stream may carry keepalive comments)."""
    stripped = body.strip()
    if not stripped:
        return []
    if stripped[0] in '{[':
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            # ValueError covers JSONDecodeError AND the plain ValueError
            # of an integer past the interpreter's digit limit; a body
            # nested past the recursion limit is unparseable too. Both
            # left this function as something other than JsonRpcError
            # until 2026-11-10 (found porting to src/mcp_wire.c).
            parsed = None
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [m for m in parsed if isinstance(m, dict)]
    out = []
    for payload in _sse_payloads(body):
        try:
            parsed = json.loads(payload)
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, dict):
            out.append(parsed)
    return out


def _id_matches(msg_id, request_id):
    if type(request_id) is bool:
        return type(msg_id) is bool and msg_id == request_id
    return type(msg_id) is not bool and msg_id == request_id


def jsonrpc_result(body, request_id=None):
    """The ``result`` of the response to *request_id* (or the first
    response carrying one when *request_id* is None). A stream may
    interleave notifications before the response; those are skipped.

    Raises JsonRpcError for a JSON-RPC ``error`` member or a body with
    no response in it.
    """
    for msg in jsonrpc_messages(body):
        if 'result' not in msg and 'error' not in msg:
            continue  # notification / request from the server
        if request_id is not None and not _id_matches(msg.get('id'), request_id):
            continue
        if 'error' in msg and msg['error'] is not None:
            err = msg['error']
            if isinstance(err, dict):
                raise JsonRpcError(str(err.get('message') or err))
            raise JsonRpcError(str(err))
        if 'result' in msg and msg['result'] is not None:
            return msg['result']
        return {}
    raise JsonRpcError('unrecognized response shape')


def tool_text(result):
    """``(text, is_error)`` from a ``tools/call`` result: every text
    content item joined, and the server's ``isError`` flag. An error
    result's text is the server explaining what was wrong with the
    call — a caller feeding a model wants that verbatim."""
    if not isinstance(result, dict):
        return '', False
    content = result.get('content')
    texts = ([str(c['text']) for c in content
              if isinstance(c, dict) and c.get('text')]
             if isinstance(content, list) else [])
    text = '\n'.join(texts)
    if not text and 'structuredContent' in result:
        text = json.dumps(result['structuredContent'], ensure_ascii=False)
    return text, bool(result.get('isError'))


def tools_call(url, tool, arguments, headers=None, timeout=DEFAULT_TIMEOUT,
               request_id=1, user_agent='unclose'):
    """One ``tools/call`` round-trip: ``(text, is_error)``."""
    payload = {'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
               'params': {'name': tool, 'arguments': arguments}}
    _status, _headers, body = http_post_json(
        url, payload, headers=headers, timeout=timeout, user_agent=user_agent)
    return tool_text(jsonrpc_result(body, request_id))
