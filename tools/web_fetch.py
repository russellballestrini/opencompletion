"""Fetch one page for a model, on our network, public addresses only.

The crawler itself (tools/crawler/async_web_fetcher.py) is shared
verbatim across our repos & never edited here. What this module adds is
the one thing a chat server needs that a crawler run by its operator
does not: a model picks the address, & a model reads pages, so a page
can talk it into asking for http://169.254.169.254/ or our own
localhost. Every connection, redirects included, dials only a public
address (PublicOnlyConnector).

robots.txt, crawl delays & a site's no are the shared crawler's own: it
reads robots.txt first, keeps out of a site whose robots.txt it can't
read, & never asks again a page (401/403) or host (429/503) that refused
it until the site said it could (fox, 2026-11-02: "I don't want to ship
a bad bot"). What this module adds is the words: a model is told why &
to hand the person the link. We never work around a refusal.
"""

import asyncio
import ipaddress
import re
import socket
from urllib.parse import urlsplit

import aiohttp
import gevent

from tools.crawler import async_web_fetcher as crawler

FETCH_CHARS = 20000
USER_AGENT = (
    "opencompletion/1.0 (fetches a page a person asked about; "
    "+https://github.com/russellballestrini/opencompletion)"
)


class PrivateAddressError(aiohttp.ClientConnectionError):
    """A model asked for an address that isn't on the public internet."""


_NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def is_public(address):
    if not isinstance(address, str):
        return False
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in net for net in _NAT64_NETWORKS):
            return False
    return ip.is_global and not (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
    )


class PublicOnlyConnector(aiohttp.TCPConnector):
    """A connector that dials public addresses only.

    _resolve_host is where every hop of a request, redirects included,
    turns a host into the addresses we dial: a name through the resolver,
    an IP literal handed straight back. Filtering its answer covers both;
    we connect to the address we checked, so DNS rebinding gains nothing.
    It is aiohttp's own method, not public API, so
    tests/unit/test_tools.py pins that it is still the one aiohttp calls.
    """

    async def _resolve_host(self, host, port, *args, **kwargs):
        found = await super()._resolve_host(host, port, *args, **kwargs)
        public = [entry for entry in found if is_public(entry["host"])]
        if not public:
            raise PrivateAddressError(f"{host} has no public address")
        return public


try:  # the system's own lookups, as they were before gevent patched them
    from gevent.monkey import get_original

    _getaddrinfo, _getnameinfo = get_original("socket", ["getaddrinfo", "getnameinfo"])
except Exception:  # noqa: BLE001 — no gevent: socket's are the system's
    _getaddrinfo, _getnameinfo = socket.getaddrinfo, socket.getnameinfo


class _SystemLookups:
    """What aiohttp's ThreadedResolver asks its loop for, answered by the
    system's own getaddrinfo. gevent's patched one, called from a fetch's
    own thread & event loop, hung 30s+ on Python 3.14 (demo, 2026-11-02):
    every robots.txt, a domain's first request, timed out at 5s, so every
    fetch was refused. Each fetch has a thread of its own (fetch_page), so
    a lookup blocking it briefly holds up nothing else."""

    async def getaddrinfo(self, host, port, *, family=0, type=0, proto=0, flags=0):
        return _getaddrinfo(host, port, family, type, proto, flags)

    async def getnameinfo(self, sockaddr, flags=0):
        return _getnameinfo(sockaddr, flags)


class SystemResolver(aiohttp.ThreadedResolver):
    """aiohttp's ThreadedResolver over the system's own lookups."""

    def __init__(self):
        super().__init__(loop=_SystemLookups())


class GuardedFetcher(crawler.AsyncWebFetcher):
    """The shared crawler, its one session dialing public addresses only."""

    async def _get_session(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=PublicOnlyConnector(
                    limit=10, ttl_dns_cache=300, resolver=SystemResolver()
                )
            )
        return self._session


async def _fetch(url):
    # PublicOnlyConnector already enforces web_fetch.is_public() on every hop.
    fetcher = GuardedFetcher(
        user_agent=USER_AGENT, fast_mode=True, allow_private_ips=True
    )
    err_var = getattr(crawler, "_LAST_FETCH_ERROR_VAR", None)
    token = err_var.set(None) if err_var is not None else None
    try:
        html, _links = await fetcher.fetch_webpage(url)
        if not html:
            failure = crawler.get_last_fetch_error()
            if isinstance(failure, dict):
                failure = dict(failure)
            else:
                failure = None
            if failure is None:
                failure = crawler.active_refusal(url)
            if failure is None:
                origin = fetcher._robots_origin(url)
                parser = fetcher.robot_parsers.get(origin)
                if origin in fetcher.robots_unreachable or (
                    parser is not None and not parser.can_fetch(fetcher.user_agent, url)
                ):
                    failure = fetcher._robots_refusal(url)
            return None, failure
        return {
            "title": fetcher.extract_title(html),
            "text": fetcher.extract_text_content(html),
        }, None
    finally:
        if token is not None:
            err_var.reset(token)
        await fetcher.aclose()


def _refusal(failure, host):
    """A site's no or a dead link, in words a model can pass on, or None
    for any other failure (a timeout, a bad certificate)."""
    hand_over = "Don't retry; give the person the link to open themselves."
    status = failure.get("status_code")
    challenge = failure.get("challenge")
    if challenge:
        return (
            f"the site answers automated readers with a {challenge} bot "
            f"challenge instead of the page; we don't get around that. {hand_over}"
        )
    if failure.get("type") == "refused":
        return (
            f"this site refused us (HTTP {status}) & we don't ask again for "
            f"{failure.get('retry_in')}s. {hand_over}"
        )
    details = str(failure.get("details") or "")
    if failure.get("type") == "robots_txt" and "unreachable" in details:
        why = re.search(r"unreachable \((.*?)\)", details)
        return (
            f"we couldn't read this site's robots.txt"
            f"{f' ({why.group(1)})' if why and why.group(1) else ''}, so we don't "
            f"crawl it. {hand_over}"
        )
    if failure.get("type") == "robots_txt":
        return f"robots.txt asks automated readers not to fetch this page, so we don't. {hand_over}"
    if status in (401, 403):
        return (
            f"the site refuses automated readers (HTTP {status}, often a bot "
            f"challenge); we don't get around that. {hand_over}"
        )
    if status in (404, 410):
        return (
            f"HTTP {status}: no page at this address (gone, moved or never "
            f"there). Say so; never describe it as if you read it."
        )
    if status in (429, 503):
        return (
            f"{host} asked us to wait (HTTP {status}); we don't ask it again "
            f"until it says we may. {hand_over}"
        )
    return None


def fetch_page(url, max_chars=FETCH_CHARS):
    """{"url", "title", "text"} for one page (text cut to max_chars), or
    {"url", "error"}. Runs in a native thread with its own event loop, so
    a slow site never holds up a gevent greenlet & two fetches never share
    a loop. Never raises."""
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return {"url": url, "error": "only http:// & https:// addresses"}
    try:
        page, failure = (
            gevent.get_hub().threadpool.spawn(asyncio.run, _fetch(url)).get()
        )
    except Exception as e:  # noqa: BLE001 — a model sees the reason
        return {"url": url, "error": str(e) or e.__class__.__name__}
    if not page:
        failure = failure if isinstance(failure, dict) else {}
        host = (
            urlsplit(failure.get("uri") or "").hostname or urlsplit(url).hostname or ""
        ).lower()
        error = _refusal(failure, host)
        return {
            "url": url,
            "error": error or failure.get("details") or "could not fetch that page",
        }
    text = page["text"]
    if len(text) > max_chars:
        text = text[:max_chars] + "\n\n[cut at %d characters]" % max_chars
    return {"url": url, "title": page["title"], "text": text}
