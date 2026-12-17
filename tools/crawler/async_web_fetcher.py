from collections import Counter
#!/usr/bin/env python3
"""
Async Web Fetcher for Discord Bot
Ethical web scraping with robots.txt compliance, async/await compatible

Supports multiple crawl modes:
- text: Extract text content (default, current behavior)
- images: Collect images only
- videos: Collect videos only
- media: Collect all media (images + videos + audio)
- all: Uber crawl - text + all media, full domain slurp
"""

import io
import contextvars
import hashlib
import ipaddress
import logging
import asyncio
import re
import socket
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from html import escape as html_escape
from typing import Optional, Dict, List, Tuple, Set, Any
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser
from email.utils import parsedate_to_datetime
import threading
import time

# This file is SHARED VERBATIM across four repos: arborist,
# agents.ai.unturf.com, crawler.unturf.com and neopig. Byte-identical is
# the point — a defect fixed in one copy used to stay live in the other
# three. `make ship-delta` (in crawler.unturf.com) measures that drift
# and must read 0. arborist holds the reference copy: change it there and
# propagate; never edit a single copy in place.
#
# Heavy crawler dependencies are optional. Each repo declares them under
# its own extra, so install the crawler extra of whichever package this
# copy lives in. Nothing here touches the network at import time, but the
# imports below are real dependencies and this module must not be
# imported unless the caller wants them.
try:
    import aiohttp
    import aiohttp.abc
    import aiohttp.resolver
    import lxml.html
    from bs4 import BeautifulSoup
    from miniuri import Uri  # noqa: F401
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "crawler module requires extras: aiohttp, lxml, "
        "beautifulsoup4, miniuri"
    ) from e


class CrawlMode(Enum):
    """Crawl modes for different content types."""
    TEXT = "text"       # Extract text content (default)
    IMAGES = "images"   # Collect images only
    VIDEOS = "videos"   # Collect videos only
    MEDIA = "media"     # All media (images + videos + audio)
    ALL = "all"         # Uber crawl: text + all media


# File extensions by media type
IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp', '.ico', '.tiff', '.tif', '.avif'}
VIDEO_EXTENSIONS = {'.mp4', '.webm', '.mov', '.avi', '.mkv', '.m4v', '.ogv', '.flv', '.wmv'}
AUDIO_EXTENSIONS = {'.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac', '.wma'}

# Code file extensions
CODE_EXTENSIONS = {
    '.py', '.js', '.ts', '.jsx', '.tsx', '.mjs', '.cjs',  # Python, JavaScript, TypeScript
    '.rs', '.go', '.rb', '.php', '.pl', '.pm',  # Rust, Go, Ruby, PHP, Perl
    '.java', '.kt', '.kts', '.scala', '.groovy',  # JVM languages
    '.c', '.h', '.cpp', '.hpp', '.cc', '.cxx', '.hxx',  # C/C++
    '.cs', '.fs', '.fsx',  # .NET
    '.swift', '.m', '.mm',  # Apple
    '.lua', '.r', '.R', '.jl',  # Lua, R, Julia
    '.sh', '.bash', '.zsh', '.fish', '.ps1',  # Shell
    '.sql', '.graphql', '.gql',  # Query languages
    '.yaml', '.yml', '.toml', '.json', '.xml',  # Config
    '.md', '.rst', '.txt',  # Docs
    '.zig', '.nim', '.d', '.v',  # Modern systems langs
    '.ex', '.exs', '.erl', '.hrl',  # Erlang/Elixir
    '.clj', '.cljs', '.cljc', '.edn',  # Clojure
    '.hs', '.lhs',  # Haskell
    '.ml', '.mli', '.re', '.rei',  # OCaml/ReasonML
    '.lisp', '.cl', '.el', '.scm', '.rkt',  # Lisps
    '.f90', '.f95', '.f03', '.for',  # Fortran
    '.asm', '.s',  # Assembly
    '.cob', '.cbl',  # COBOL
    '.pro',  # Prolog
    '.tcl',  # Tcl
    '.dart',  # Dart
    '.raku', '.p6',  # Raku
    '.cr',  # Crystal
    '.vue', '.svelte',  # Frontend frameworks
    '.tf', '.hcl',  # Terraform
    '.dockerfile', '.makefile',  # Build files
}

# Font file extensions
FONT_EXTENSIONS = {'.woff', '.woff2', '.ttf', '.otf', '.eot', '.sfnt'}

# Style file extensions
STYLE_EXTENSIONS = {'.css', '.scss', '.sass', '.less', '.styl'}

# MIME types by media type
IMAGE_MIME_PREFIXES = ('image/',)
VIDEO_MIME_PREFIXES = ('video/',)
AUDIO_MIME_PREFIXES = ('audio/',)
CODE_MIME_TYPES = {
    'text/x-python', 'application/x-python', 'text/x-python-script',
    'text/javascript', 'application/javascript', 'application/x-javascript',
    'text/typescript', 'application/typescript',
    'text/x-rust', 'text/x-go', 'text/x-ruby', 'application/x-ruby',
    'text/x-java-source', 'text/x-kotlin', 'text/x-scala',
    'text/x-c', 'text/x-c++', 'text/x-csrc', 'text/x-c++src',
    'text/x-csharp', 'text/x-fsharp',
    'text/x-swift', 'text/x-objective-c',
    'text/x-lua', 'text/x-r', 'text/x-julia',
    'text/x-shellscript', 'application/x-sh', 'text/x-bash',
    'application/sql', 'application/graphql',
    'application/json', 'application/xml', 'text/xml',
    'text/yaml', 'application/x-yaml', 'text/x-yaml',
    'text/markdown', 'text/x-markdown',
    'text/plain',  # Often used for code
}
FONT_MIME_TYPES = {
    'font/woff', 'font/woff2', 'font/ttf', 'font/otf', 'font/sfnt',
    'application/font-woff', 'application/font-woff2',
    'application/x-font-ttf', 'application/x-font-otf',
    'application/vnd.ms-fontobject',
}
STYLE_MIME_TYPES = {'text/css', 'text/x-scss', 'text/x-sass', 'text/x-less'}


@dataclass
class MediaItem:
    """Represents a discovered media item."""
    uri: str
    source_page: str
    media_type: str  # 'image', 'video', 'audio'
    mime_type: Optional[str] = None
    md5_hash: Optional[str] = None
    file_size: Optional[int] = None
    alt_text: Optional[str] = None
    title: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    discovered_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class MediaMetadata:
    """
    Accumulates metadata from all sources without clobbering.

    "Never clobber, always append" - collects ALL metadata from:
    - img.alt, img.title
    - a.title, a.text (link text)
    - figcaption
    - nearby headings
    - page title/h1

    Produces a combined searchable_text for full-text search.
    """

    def __init__(self):
        self.titles: List[str] = []
        self.alt_texts: List[str] = []
        self.descriptions: List[str] = []
        self.captions: List[str] = []
        self.headings: List[str] = []
        self.link_texts: List[str] = []
        self.link_titles: List[str] = []

    def _add_unique(self, lst: List[str], value: str, max_len: int = 500) -> None:
        """Add value to list if non-empty and not duplicate."""
        if value and value.strip():
            clean = value.strip()[:max_len]
            if clean not in lst:
                lst.append(clean)

    def add_img_alt(self, alt: str) -> None:
        """Add img alt attribute."""
        self._add_unique(self.alt_texts, alt)

    def add_img_title(self, title: str) -> None:
        """Add img title attribute."""
        self._add_unique(self.titles, title)

    def add_link_title(self, title: str) -> None:
        """Add <a title="..."> attribute."""
        self._add_unique(self.link_titles, title)

    def add_link_text(self, text: str) -> None:
        """Add <a> inner text."""
        self._add_unique(self.link_texts, text)

    def add_figcaption(self, caption: str) -> None:
        """Add figcaption text."""
        self._add_unique(self.captions, caption)

    def add_heading(self, heading: str) -> None:
        """Add nearby heading (h1-h6)."""
        self._add_unique(self.headings, heading)

    def add_description(self, desc: str) -> None:
        """Add description (og:description, meta description, etc.)."""
        self._add_unique(self.descriptions, desc)

    def add_page_title(self, title: str) -> None:
        """Add page title."""
        self._add_unique(self.titles, title)

    def get_best_title(self) -> Optional[str]:
        """Get best title for display (first non-empty)."""
        for lst in [self.titles, self.alt_texts, self.link_titles,
                    self.captions, self.link_texts, self.headings]:
            if lst:
                return lst[0]
        return None

    def get_best_alt(self) -> Optional[str]:
        """Get best alt text for accessibility."""
        if self.alt_texts:
            return self.alt_texts[0]
        return self.get_best_title()

    def to_searchable_text(self) -> str:
        """
        Combine ALL collected metadata into searchable text.

        This enables finding images by ANY associated text:
        - "find images of cats" matches img alt="cute cat"
        - "find images from blog post about python" matches page content
        """
        all_parts = []
        # Dedupe while preserving order
        seen = set()
        for lst in [self.titles, self.alt_texts, self.descriptions,
                    self.captions, self.headings, self.link_texts, self.link_titles]:
            for item in lst:
                if item and item not in seen:
                    all_parts.append(item)
                    seen.add(item)
        return ' | '.join(all_parts)

    def to_dict(self) -> Dict[str, Any]:
        """Export all collected metadata as dict."""
        return {
            'titles': self.titles,
            'alt_texts': self.alt_texts,
            'descriptions': self.descriptions,
            'captions': self.captions,
            'headings': self.headings,
            'link_texts': self.link_texts,
            'link_titles': self.link_titles,
            'searchable_text': self.to_searchable_text(),
            'best_title': self.get_best_title(),
            'best_alt': self.get_best_alt(),
        }


# PDF text extraction
try:
    from pypdf import PdfReader
    PDF_SUPPORT = True
except ImportError:
    PDF_SUPPORT = False

logger = logging.getLogger(__name__)

# Default crawl delay & safety caps
DEFAULT_CRAWL_DELAY = 2.0
MAX_CRAWL_DELAY = 30.0
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# Bounded response body caps
MAX_ROBOTS_BYTES = 500 * 1024          # 500 KiB (RFC 9309 §2.5)
MAX_HTML_BYTES = 10 * 1024 * 1024      # 10 MiB for HTML, feeds, detail pages
MAX_PDF_BYTES = 25 * 1024 * 1024       # 25 MiB for PDFs
_CHUNK_SIZE = 65536

# PDF extraction bounds
MAX_PDF_PAGES = 200
MAX_PDF_CHARS = 500_000

# Obvious binary non-document MIME types rejected before reading body in fetch_webpage
_BINARY_NON_DOCUMENT_MIMES = frozenset({
    "application/octet-stream",
    "application/zip",
    "application/x-zip-compressed",
    "application/x-tar",
    "application/gzip",
    "application/x-gzip",
    "application/x-bzip2",
    "application/x-xz",
    "application/x-7z-compressed",
    "application/x-rar-compressed",
    "application/vnd.rar",
    "application/x-iso9660-image",
    "application/x-msdownload",
    "application/x-dosexec",
    "application/x-executable",
    "application/x-mach-binary",
    "application/x-elf",
    "application/x-sharedlib",
    "application/wasm",
    "application/java-archive",
    "application/vnd.android.package-archive",
    "application/x-apple-diskimage",
    "application/x-debian-package",
    "application/x-rpm",
})

# SSRF / public-IP validation
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")


def is_public_ip(address: Any) -> bool:
    """Return True iff *address* is a publicly routable unicast IP."""
    try:
        ip = ipaddress.ip_address(address)
    except (ValueError, TypeError):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL:
            return False
    return bool(
        ip.is_global
        and not (
            ip.is_multicast
            or ip.is_reserved
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_unspecified
        )
    )


def _is_literal_ip(host: str) -> Optional[str]:
    """If *host* is a literal IP (IPv4/IPv6/legacy numeric IPv4), return canonical IP string."""
    if not host:
        return None
    h = host.strip("[]")
    try:
        return str(ipaddress.ip_address(h))
    except ValueError:
        pass
    if ":" not in h:
        try:
            packed = socket.inet_aton(h)
            return str(ipaddress.IPv4Address(packed))
        except OSError:
            pass
    return None


class _PublicOnlyResolver(aiohttp.abc.AbstractResolver):
    """DNS resolver wrapper that rejects any non-public resolved IP (SSRF protection)."""

    def __init__(self, inner: Optional[aiohttp.abc.AbstractResolver] = None) -> None:
        if inner is None:
            resolver_cls = getattr(aiohttp, "DefaultResolver", aiohttp.resolver.DefaultResolver)
            inner = resolver_cls()
        self._inner = inner

    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_INET
    ) -> List[Dict[str, Any]]:
        results = await self._inner.resolve(host, port, family)
        for entry in results:
            ip_str = entry.get("host", "")
            if not is_public_ip(ip_str):
                raise aiohttp.ClientError(
                    f"Blocked connection to non-public IP address: {ip_str} ({host})"
                )
        return results

    async def close(self) -> None:
        await self._inner.close()


def _format_host(hostname: str) -> str:
    """Lowercase hostname and re-bracket IPv6 literals for authority reconstruction."""
    host = hostname.lower()
    if ":" in host and not (host.startswith("[") and host.endswith("]")):
        return f"[{host}]"
    return host


def _safe_port(parts) -> Optional[int]:
    """Extract port from urlsplit result safely, returning None on invalid port."""
    try:
        return parts.port
    except ValueError:
        return None


def _is_http_uri(uri: Any) -> bool:
    """Return True iff *uri* is a syntactically valid http(s) URI with non-empty host and valid port."""
    if not isinstance(uri, str) or not uri:
        return False
    if any(c in uri for c in ("\r", "\n", "\x00")):
        return False
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        return False
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False
    if not parts.hostname:
        return False
    if port is not None and port == 0:
        return False
    return True


def _is_public_uri(uri: Any, allow_private_ips: bool = False) -> bool:
    """Validate http(s) scheme/host/port and reject non-public literal IPs unless allowed."""
    if not _is_http_uri(uri):
        return False
    if allow_private_ips:
        return True
    host = (urlsplit(uri).hostname or "").lower()
    literal = _is_literal_ip(host)
    if literal is not None and not is_public_ip(literal):
        return False
    return True


def _safe_urljoin(base: str, rel: str) -> Optional[str]:
    """Resolve *rel* against *base*, returning None on malformed URIs."""
    if not base or not rel:
        return None
    try:
        return urljoin(base, rel)
    except ValueError:
        return None


def _origin_of(uri: str) -> Optional[str]:
    """Return canonical ``scheme://host[:port]`` for an http(s) URI, or None if invalid."""
    if not _is_http_uri(uri):
        return None
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    host = _format_host(parts.hostname)
    port = _safe_port(parts)
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _get_header(headers: Any, name: str, default: Optional[str] = None) -> Optional[str]:
    """Case-insensitive header lookup supporting both CIMultiDict and plain dicts."""
    if not headers:
        return default
    val = headers.get(name)
    if val is not None:
        return val
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return default


def _parse_content_length(value: Optional[str]) -> Optional[int]:
    """Parse Content-Length header safely; return None if absent, invalid, or negative."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        n = int(s)
    except ValueError:
        return None
    return n if n >= 0 else None


async def _read_bounded(response: Any, max_bytes: int) -> Optional[bytes]:
    """Stream response body up to *max_bytes* bytes, returning None if exceeded."""
    declared = _parse_content_length(
        _get_header(getattr(response, "headers", None), "Content-Length")
    )
    if declared is not None and declared > max_bytes:
        return None

    content = getattr(response, "content", None)
    iter_chunked = getattr(content, "iter_chunked", None)
    if callable(iter_chunked):
        buf = bytearray()
        async for chunk in iter_chunked(_CHUNK_SIZE):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > max_bytes:
                return None
        return bytes(buf)

    data = await response.read()
    if len(data) > max_bytes:
        return None
    return data


def _decode_bytes(raw: bytes, response: Any = None) -> str:
    """Decode response bytes safely with errors='replace', never raising UnicodeDecodeError."""
    charset = None
    if response is not None:
        try:
            charset = getattr(response, "charset", None)
        except Exception:
            charset = None
        if not charset:
            ct = _get_header(getattr(response, "headers", None), "Content-Type") or ""
            m = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", ct, re.IGNORECASE)
            if m:
                charset = m.group(1)
    if charset:
        try:
            return raw.decode(charset, errors="replace")
        except (LookupError, UnicodeDecodeError):
            pass
    return raw.decode("utf-8", errors="replace")


# Global + task-isolated last error storage (for error reporting without log parsing)
# Format: {'type': 'robots_txt'|'refused'|'http_error'|'bot_challenge'|'timeout'|'dns'|'ssl'|'unknown', 'details': str, 'uri': str}
_UNSET = object()
_LAST_FETCH_ERROR_VAR: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "async_web_fetcher_last_fetch_error", default=_UNSET
)
LAST_FETCH_ERROR: Optional[Dict] = None


def _set_last_fetch_error(error: Optional[Dict]) -> None:
    """Record the last fetch error in both the task-local ContextVar and module global."""
    global LAST_FETCH_ERROR
    _LAST_FETCH_ERROR_VAR.set(error)
    LAST_FETCH_ERROR = error


def get_last_fetch_error() -> Optional[Dict]:
    """Get the last fetch error, if any."""
    val = _LAST_FETCH_ERROR_VAR.get()
    if val is _UNSET:
        return LAST_FETCH_ERROR
    return val


# A site's no, remembered for the whole process (every AsyncWebFetcher,
# every thread), so a polite bot never asks again before the site said it
# could: 401/403 hold that uri for REFUSAL_HOLD_S; 429/503 hold the whole
# host until its Retry-After (seconds or an HTTP date), else
# REFUSAL_HOLD_S, never past REFUSAL_MAX_S. A held fetch never reaches the
# site & fails as type 'refused'. We never work around a refusal.
REFUSAL_HOLD_S = 600
REFUSAL_MAX_S = 3600
REFUSALS_MAX_ENTRIES = 4096
_REFUSALS: Dict[str, Tuple[float, int, str]] = {}
_REFUSALS_LOCK = threading.Lock()


def _host_of(uri: str) -> str:
    if not uri:
        return ""
    try:
        return (urlsplit(uri).hostname or "").lower()
    except ValueError:
        return ""


def _refusal_uri_key(uri: str) -> str:
    """Canonical URI key for refusal tracking (lowercase scheme/host, no default port or fragment)."""
    if not uri:
        return ""
    cleaned = strip_uri_fragment(uri)
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return cleaned
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return cleaned
    host = _format_host(parts.hostname)
    port = _safe_port(parts)
    netloc = host
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{netloc}:{port}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, ""))


def _retry_after_s(value: Optional[str], now: float) -> Optional[float]:
    """Seconds a Retry-After asks for (delta-seconds or an HTTP date), or
    None when absent or unreadable."""
    if not value:
        return None
    value = str(value).strip()
    if value.isascii() and value.isdigit():
        try:
            return float(value)
        except ValueError:
            return None
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() - now
    except (TypeError, ValueError, OverflowError):
        return None


def remember_refusal(uri: str, status: int, retry_after: Optional[str] = None,
                     now: Optional[float] = None, challenge: str = "") -> None:
    """Hold a uri (401/403) or its host (429/503, or a bot challenge) after
    the site said no."""
    now = time.time() if now is None else now
    if challenge:
        host = _host_of(uri)
        if not host:
            return
        key, hold = "host:" + host, REFUSAL_HOLD_S
    elif status in (401, 403):
        uri_key = _refusal_uri_key(uri)
        if not uri_key:
            return
        key, hold = "uri:" + uri_key, REFUSAL_HOLD_S
    elif status in (429, 503):
        host = _host_of(uri)
        if not host:
            return
        asked = _retry_after_s(retry_after, now)
        key = "host:" + host
        hold = REFUSAL_HOLD_S if asked is None else asked
    else:
        return
    hold = min(max(hold, 1.0), REFUSAL_MAX_S)
    with _REFUSALS_LOCK:
        if len(_REFUSALS) >= REFUSALS_MAX_ENTRIES:
            expired = [k for k, (u, _, _) in _REFUSALS.items() if now >= u]
            for k in expired:
                _REFUSALS.pop(k, None)
            while len(_REFUSALS) >= REFUSALS_MAX_ENTRIES:
                _REFUSALS.pop(next(iter(_REFUSALS)), None)
        _REFUSALS[key] = (now + hold, status, challenge)


def active_refusal(uri: str, now: Optional[float] = None) -> Optional[Dict]:
    """The fetch error for a uri still held by a site's no, or None."""
    now = time.time() if now is None else now
    keys: List[str] = []
    uri_key = _refusal_uri_key(uri)
    if uri_key:
        keys.append("uri:" + uri_key)
    host = _host_of(uri)
    if host:
        keys.append("host:" + host)
    with _REFUSALS_LOCK:
        for key in keys:
            until, status, challenge = _REFUSALS.get(key, (0.0, 0, ""))
            if now < until:
                wait = int(until - now) + 1
                said = f'{challenge} bot challenge' if challenge else f'HTTP {status}'
                refusal = {
                    'type': 'refused',
                    'details': f'{said} from this site; not asked again for {wait}s',
                    'uri': uri,
                    'status_code': status,
                    'retry_in': wait,
                }
                if challenge:
                    refusal['challenge'] = challenge
                return refusal
            _REFUSALS.pop(key, None)
    return None


# A 200 whose body is a "prove you are a browser" page instead of the
# page: Anubis, Cloudflare's interstitial and their kin answer a bot with
# a JavaScript puzzle and status 200, so the status check above passes it
# and a caller reads the puzzle's text as the site's content (a model
# "verified" card texts against Anubis's "Making sure you're not a bot!",
# 2026-11-20). Each marker is markup a challenge emits and a page merely
# QUOTING one cannot: an attribute with its literal quotes or a whole
# <title> element, which an article's code sample would carry escaped.
# Challenge pages are small, so a large body is never read as one.
BOT_CHALLENGE_MAX_BYTES = 262144
BOT_CHALLENGES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("Anubis", re.compile(r"""id\s*=\s*["']anubis_challenge["']""", re.IGNORECASE)),
    ("Cloudflare", re.compile(
        r"""<script\b[^>]*>[^<]*window\._cf_chl_opt\b|<title\b[^>]*>\s*Just a moment\.\.\.\s*</title>""",
        re.IGNORECASE,
    )),
    ("DDoS-Guard", re.compile(r"""<title\b[^>]*>\s*DDoS-Guard\s*</title>""", re.IGNORECASE)),
    ("Vercel", re.compile(r"""<title\b[^>]*>\s*Vercel Security Checkpoint\s*</title>""", re.IGNORECASE)),
    ("Sucuri", re.compile(r"""<title\b[^>]*>\s*Sucuri WebSite Firewall""", re.IGNORECASE)),
    ("DataDome", re.compile(
        r"""<(?:script|iframe)\b[^>]*\bsrc\s*=\s*["'](?:https?:)?//(?:geo|ct)\.captcha-delivery\.com/""",
        re.IGNORECASE,
    )),
    ("PerimeterX", re.compile(r"""id\s*=\s*["']px-captcha["']""", re.IGNORECASE)),
)


def bot_challenge(html: Optional[str]) -> str:
    """The vendor whose bot challenge this page is, or '' for a real page."""
    if not html or len(html) > BOT_CHALLENGE_MAX_BYTES:
        return ""
    for vendor, marker in BOT_CHALLENGES:
        if marker.search(html):
            return vendor
    return ""


def clear_refusals() -> None:
    """Forget every refusal (tests, or an operator who knows better)."""
    with _REFUSALS_LOCK:
        _REFUSALS.clear()


def strip_uri_fragment(uri_str: str) -> str:
    """
    Strip the fragment (#anchor) from a URI.

    Args:
        uri_str: URI that may contain a fragment

    Returns:
        URI without fragment
    """
    if not uri_str:
        return uri_str
    try:
        parts = urlsplit(uri_str)
    except ValueError:
        return uri_str.split("#", 1)[0]
    if not parts.scheme and not parts.netloc:
        return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    scheme = parts.scheme.lower()
    if parts.hostname:
        host = _format_host(parts.hostname)
        port = _safe_port(parts)
        netloc = host
        if port is not None:
            netloc = f"{netloc}:{port}"
        if parts.username is not None:
            userinfo = parts.username
            if parts.password is not None:
                userinfo = f"{userinfo}:{parts.password}"
            netloc = f"{userinfo}@{netloc}"
    else:
        netloc = parts.netloc
    return urlunsplit((scheme, netloc, parts.path, parts.query, ""))


def _normalize_crawl_uri(uri_str: str) -> str:
    """Canonicalize an http(s) URI for visited/link-registry dedup:
    strip fragment, lowercase scheme/host, drop default port, normalize empty path to '/'.
    """
    if not uri_str:
        return uri_str
    cleaned = strip_uri_fragment(uri_str)
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return cleaned
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return cleaned
    host = _format_host(parts.hostname)
    port = _safe_port(parts)
    netloc = host
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{netloc}:{port}"
    if parts.username is not None:
        userinfo = parts.username
        if parts.password is not None:
            userinfo = f"{userinfo}:{parts.password}"
        netloc = f"{userinfo}@{netloc}"
    path = parts.path or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def normalize_link(link) -> Tuple[str, str]:
    """
    Extract URI and anchor text from a link, stripping fragments.

    Args:
        link: Either a dict with 'uri' and optional 'anchor_text', or a string URI

    Returns:
        Tuple of (normalized_uri, anchor_text)
    """
    if isinstance(link, dict):
        uri = strip_uri_fragment(link.get('uri', ''))
        anchor_text = link.get('anchor_text', '')
    else:
        uri = strip_uri_fragment(link)
        anchor_text = ''
    return uri, anchor_text


# Alias for backwards compatibility
strip_uri_fragment = strip_uri_fragment


# HTML Living Standard §4.2.5.3: the wire keyword is `url=`, not `uri=`.
_META_REFRESH_URI_RE = re.compile(
    r"""^\s*\d+(?:\.\d+)?\s*[;,]\s*url\s*=\s*(?:'([^']+)'|"([^"]+)"|([^'"\s>]+))""",
    re.IGNORECASE,
)


def _extract_meta_refresh_uri(base_uri, http_equiv, content):
    """Return absolute URI from a ``<meta http-equiv="refresh" content="…">``
    tag, or None. Case-insensitive on both http-equiv and the ``url=`` key.
    Handles quoted and bare URIs. Used to recover redirect targets that
    the server delivers as HTML (200 OK) instead of an HTTP 301/302 —
    e.g. Caddy `root` static-page setups (unturf.com root page).
    """
    if not http_equiv or http_equiv.strip().lower() != "refresh":
        return None
    if not content:
        return None
    m = _META_REFRESH_URI_RE.match(content)
    if not m:
        return None
    raw_target = (m.group(1) or m.group(2) or m.group(3) or "").strip()
    if not raw_target:
        return None
    joined = _safe_urljoin(base_uri, raw_target)
    if not joined or not _is_http_uri(joined):
        return None
    return strip_uri_fragment(joined)


def extract_page_links(html, base_uri, extract_anchor_text=False):
    """Extract followable same-page links from HTML for BFS crawling.

    Parses with ``lxml.html`` (a C parser that releases the GIL during
    the parse), so calling this under ``asyncio.to_thread`` across a wide
    fetch wave actually parallelises — unlike BeautifulSoup's pure-Python
    ``html.parser``, which holds the GIL and serialises every "concurrent"
    parse. Falls back to BeautifulSoup if lxml chokes on the markup.

    Honors the same skip rules as before: ``javascript:`` / ``#`` hrefs
    and ``rel="nofollow"`` are dropped; only http(s) links survive;
    fragments are stripped. Also emits ``<meta http-equiv="refresh">``
    target URIs — servers that deliver redirects as HTML (200 OK with
    meta-refresh instead of 301/302) are otherwise invisible to BFS
    (httpx follow_redirects only handles Location headers). Meta-refresh
    targets sort first so the BFS enqueues them before ordinary anchors.

    Returns a list of URI strings, or — when ``extract_anchor_text`` —
    a list of ``{"uri", "anchor_text"}`` dicts (meta-refresh entries
    carry ``anchor_text=""``).
    """
    try:
        doc = lxml.html.fromstring(html)
    except Exception:
        return _extract_page_links_bs4(html, base_uri, extract_anchor_text)

    result = []
    for meta in doc.iter("meta"):
        target = _extract_meta_refresh_uri(
            base_uri, meta.get("http-equiv"), meta.get("content"),
        )
        if target is None:
            continue
        if extract_anchor_text:
            result.append({"uri": target, "anchor_text": ""})
        else:
            result.append(target)

    for a_tag in doc.iter("a"):
        href = a_tag.get("href")
        if not href:
            continue
        href_stripped = href.strip()
        if not href_stripped or href_stripped.lower().startswith(("javascript:", "#")):
            continue
        rel = {r.lower() for r in (a_tag.get("rel") or "").split()}
        if "nofollow" in rel:
            continue
        joined = _safe_urljoin(base_uri, href_stripped)
        if not joined or not _is_http_uri(joined):
            continue
        absolute_uri = strip_uri_fragment(joined)
        if extract_anchor_text:
            anchor = " ".join((a_tag.text_content() or "").split())
            result.append({"uri": absolute_uri, "anchor_text": anchor})
        else:
            result.append(absolute_uri)
    return result


def _extract_page_links_bs4(html, base_uri, extract_anchor_text=False):
    """BeautifulSoup fallback for :func:`extract_page_links` — same rules,
    pure-Python parser. Used only when lxml fails to parse the markup."""
    result = []
    soup = BeautifulSoup(html, "html.parser")
    for meta in soup.find_all("meta"):
        target = _extract_meta_refresh_uri(
            base_uri, meta.get("http-equiv"), meta.get("content"),
        )
        if target is None:
            continue
        if extract_anchor_text:
            result.append({"uri": target, "anchor_text": ""})
        else:
            result.append(target)
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"]
        if not href:
            continue
        href_stripped = href.strip()
        if not href_stripped or href_stripped.lower().startswith(("javascript:", "#")):
            continue
        rel = a_tag.get("rel", [])
        if isinstance(rel, str):
            rel = rel.split()
        if "nofollow" in {r.lower() for r in rel}:
            continue
        joined = _safe_urljoin(base_uri, href_stripped)
        if not joined or not _is_http_uri(joined):
            continue
        absolute_uri = strip_uri_fragment(joined)
        if extract_anchor_text:
            anchor_text = " ".join(a_tag.get_text(" ").split())
            result.append({"uri": absolute_uri, "anchor_text": anchor_text})
        else:
            result.append(absolute_uri)
    return result


def extract_text_from_pdf(pdf_bytes: bytes) -> Optional[str]:
    """
    Extract text from PDF binary data.

    Args:
        pdf_bytes: Raw PDF file bytes

    Returns:
        Extracted text or None if extraction fails
    """
    if not PDF_SUPPORT:
        logger.warning("PDF support not available (pypdf not installed)")
        return None

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        if getattr(reader, "is_encrypted", False):
            try:
                decrypted = reader.decrypt("")
            except Exception:
                return None
            if not decrypted:
                return None
        text_parts: List[str] = []
        total_chars = 0
        for idx, page in enumerate(reader.pages):
            if idx >= MAX_PDF_PAGES:
                break
            page_text = page.extract_text()
            if page_text:
                remaining = MAX_PDF_CHARS - total_chars
                if remaining <= 0:
                    break
                if len(page_text) > remaining:
                    page_text = page_text[:remaining]
                text_parts.append(page_text)
                total_chars += len(page_text)
                if total_chars >= MAX_PDF_CHARS:
                    break
        if text_parts:
            return "\n\n".join(text_parts)
        return None
    except Exception as e:
        logger.error(f"Failed to extract text from PDF: {e}")
        return None


def clear_last_fetch_error():
    """Clear the last fetch error."""
    global LAST_FETCH_ERROR
    _LAST_FETCH_ERROR_VAR.set(_UNSET)
    LAST_FETCH_ERROR = None


async def fetch_robots_txt(
    uri: str,
    user_agent: str = "uncloseai.com/1.42",
    allow_private_ips: bool = False,
) -> Optional[str]:
    """
    Fetch raw robots.txt content for analysis and error reporting.

    Args:
        uri: Any URI on the domain (robots.txt will be fetched from root)
        user_agent: User agent string
        allow_private_ips: Allow private/loopback IP targets (default False)

    Returns:
        Raw robots.txt content or None if not available
    """
    if not _is_public_uri(uri, allow_private_ips):
        return None
    origin = _origin_of(uri)
    if not origin:
        return None
    current_uri = f"{origin}/robots.txt"

    resolver = None
    connector = None
    try:
        if not allow_private_ips:
            resolver = _PublicOnlyResolver()
            connector = aiohttp.TCPConnector(resolver=resolver)
            session = aiohttp.ClientSession(connector=connector)
            if getattr(session, "connector", None) is not connector:
                await connector.close()
                await resolver.close()
                connector = None
                resolver = None
        else:
            session = aiohttp.ClientSession()

        async with session:
            for _ in range(MAX_REDIRECTS + 1):
                if not _is_public_uri(current_uri, allow_private_ips):
                    return None
                async with session.get(
                    current_uri,
                    headers={"User-Agent": user_agent},
                    timeout=aiohttp.ClientTimeout(total=5),
                    allow_redirects=False,
                ) as response:
                    if response.status in _REDIRECT_STATUSES:
                        location = _get_header(response.headers, "Location")
                        if not location:
                            return None
                        next_uri = _safe_urljoin(current_uri, location)
                        if not next_uri or not _is_public_uri(next_uri, allow_private_ips):
                            return None
                        current_uri = next_uri
                        continue
                    if response.status == 200:
                        raw = await _read_bounded(response, MAX_ROBOTS_BYTES)
                        if raw is None:
                            return None
                        return _decode_bytes(raw, response)
                    return None
    except Exception as e:
        logger.warning(f"Could not fetch robots.txt for error analysis: {e}")
    finally:
        if resolver is not None:
            try:
                await resolver.close()
            except Exception:
                pass

    return None


def analyze_robots_txt_blocking(robots_txt: str, blocked_uri: str, user_agent: str = "uncloseai.com/1.42") -> str:
    """
    Analyze robots.txt to explain why a URI is blocked.

    Args:
        robots_txt: Raw robots.txt content
        blocked_uri: The URI that was blocked
        user_agent: User agent to check against

    Returns:
        Human-readable explanation of the blocking rule
    """
    try:
        path = urlsplit(blocked_uri).path or "/"
    except ValueError:
        path = "/"

    # Parse robots.txt manually for detailed analysis
    lines = robots_txt.strip().split('\n')
    current_agent = None
    blocking_rule = None
    all_rules = []

    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):
            continue

        if ':' in line:
            key, value = line.split(':', 1)
            key = key.strip().lower()
            value = value.strip()

            if key == 'user-agent':
                current_agent = value
            elif key == 'disallow' and current_agent:
                # Check if this rule applies to us
                agent_matches = (
                    current_agent == '*' or
                    user_agent.lower().startswith(current_agent.lower()) or
                    current_agent.lower() in user_agent.lower()
                )
                if agent_matches:
                    all_rules.append(f"Disallow: {value}")
                    # Check if this rule blocks our path
                    if value and path.startswith(value):
                        blocking_rule = f"Disallow: {value}"

    if blocking_rule:
        result = f"**Blocked by rule:** `{blocking_rule}`\n"
        result += f"**Path requested:** `{path}`\n"
        result += f"**User-Agent:** `{user_agent}`\n\n"

        # Show relevant rules
        if all_rules:
            result += "**Applicable rules:**\n"
            for rule in all_rules[:10]:  # Limit to first 10
                result += f"  • `{rule}`\n"

        return result
    elif all_rules:
        return "Blocked by robots.txt (exact rule unclear). Rules found:\n" + "\n".join(f"  • `{r}`" for r in all_rules[:10])
    else:
        return "Blocked by robots.txt (no matching disallow rule found - may be a catch-all)"


def get_media_type_from_extension(uri: str) -> Optional[str]:
    """
    Determine media type from URI extension.

    Returns:
        'image', 'video', 'audio', 'code', 'font', 'style', or None
    """
    if not uri:
        return None
    try:
        path = (urlsplit(uri).path or "").lower()
    except ValueError:
        return None
    if not path:
        return None

    # Check for extension match
    for ext in IMAGE_EXTENSIONS:
        if path.endswith(ext):
            return 'image'
    for ext in VIDEO_EXTENSIONS:
        if path.endswith(ext):
            return 'video'
    for ext in AUDIO_EXTENSIONS:
        if path.endswith(ext):
            return 'audio'
    for ext in CODE_EXTENSIONS:
        if path.endswith(ext):
            return 'code'
    for ext in FONT_EXTENSIONS:
        if path.endswith(ext):
            return 'font'
    for ext in STYLE_EXTENSIONS:
        if path.endswith(ext):
            return 'style'
    return None


def get_media_type_from_mime(mime_type: str) -> Optional[str]:
    """
    Determine media type from MIME type.

    Returns:
        'image', 'video', 'audio', 'code', 'font', 'style', or None
    """
    if not mime_type:
        return None

    mime_lower = mime_type.lower()
    # Check prefixes first
    if mime_lower.startswith(IMAGE_MIME_PREFIXES):
        return 'image'
    if mime_lower.startswith(VIDEO_MIME_PREFIXES):
        return 'video'
    if mime_lower.startswith(AUDIO_MIME_PREFIXES):
        return 'audio'
    # Check exact matches for code/font/style
    if mime_lower in CODE_MIME_TYPES:
        return 'code'
    if mime_lower in FONT_MIME_TYPES:
        return 'font'
    if mime_lower in STYLE_MIME_TYPES:
        return 'style'
    return None


@dataclass
class _PageMetadata:
    """Page-level facts attached to every media item found on that page.

    This is what makes a blog image findable by the words of the post it
    illustrates, rather than only by its own alt text.
    """
    title: str = ''
    h1: str = ''
    description: str = ''
    keywords: str = ''
    content: str = ''


def _page_metadata(soup) -> _PageMetadata:
    """Read the page-level metadata once, for reuse by every item."""
    page = _PageMetadata()

    title_tag = soup.find('title')
    if title_tag:
        page.title = title_tag.get_text(strip=True)

    h1_tag = soup.find('h1')
    page.h1 = h1_tag.get_text(strip=True) if h1_tag else ''

    for meta in soup.find_all('meta'):
        name = (meta.get('name') or meta.get('property') or '').lower()
        content = meta.get('content', '')
        if name in ('description', 'og:description'):
            page.description = content[:500]
        elif name == 'keywords':
            page.keywords = content[:500]

    body = soup.find('body')
    if body:
        # Chrome is stripped from a COPY. Decomposing nav/header out of
        # the live tree would silently drop every header logo and nav
        # icon from the extraction that runs against it afterwards.
        body_soup = BeautifulSoup(str(body), 'html.parser')
        for tag in body_soup.find_all(['script', 'style', 'nav',
                                       'footer', 'header', 'aside']):
            tag.decompose()
        page.content = body_soup.get_text(separator=' ', strip=True)[:10000]

    return page


_HEADING_TAGS = ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']


def _element_context(element, page: _PageMetadata) -> Dict[str, Any]:
    """Metadata from the elements surrounding one media element."""
    context = {
        'page_title': page.title,
        'page_h1': page.h1,
        'figure_caption': None,
        'nearby_heading': None,
        'link_text': None,
        'link_title': None,      # <a title="..."> attribute
    }

    figure = element.find_parent('figure')
    if figure:
        figcaption = figure.find('figcaption')
        if figcaption:
            context['figure_caption'] = figcaption.get_text(strip=True)[:200]

    link = element.find_parent('a')
    if link:
        link_text = link.get_text(strip=True)
        # Link text identical to the alt is the same information twice.
        if link_text and link_text != element.get('alt', ''):
            context['link_text'] = link_text[:200]
        link_title = link.get('title', '').strip()
        if link_title:
            context['link_title'] = link_title[:200]

    # The nearest preceding heading of ANY level, by document proximity.
    # Looping over tag NAMES in the outer loop instead searched h1 first
    # and only fell through to h2 when the page had no h1 anywhere — so
    # on any page with an h1 this returned that h1, which is already
    # carried separately as page_h1, and the section heading the field
    # exists to capture was lost.
    for prev in element.find_all_previous(_HEADING_TAGS, limit=3):
        heading_text = prev.get_text(strip=True)
        if heading_text:
            context['nearby_heading'] = heading_text[:200]
            break

    return context


class _MediaCollector:
    """Deduping accumulator for the media found on one page."""

    def __init__(self, base_uri: str, page: _PageMetadata):
        self.base_uri = base_uri
        self.page = page
        self.items: List[Dict[str, Any]] = []
        self.seen_uris: Set[str] = set()

    def add(self, uri: str, media_type: str, alt_text: str = None,
            title: str = None, width: int = None, height: int = None,
            element=None, detail_page_uri: str = None) -> None:
        """Record one media item, unless it is already held."""
        if not uri:
            return
        uri = uri.strip()
        if not uri or uri in self.seen_uris:
            return
        if uri.lower().startswith('data:'):
            # Inline bytes are already in hand: nothing to fetch, and
            # the string itself can run to megabytes.
            return

        # Dedup on the RESOLVED address: the same file linked relatively
        # in one place and absolutely in another is one file.
        absolute_uri = _safe_urljoin(self.base_uri, uri)
        if not absolute_uri or not _is_http_uri(absolute_uri):
            return
        if absolute_uri in self.seen_uris:
            return
        self.seen_uris.add(absolute_uri)

        if element:
            context = _element_context(element, self.page)
        else:
            context = {'page_title': self.page.title, 'page_h1': self.page.h1}

        metadata = self._accumulate(context, alt_text, title)

        self.items.append({
            'uri': absolute_uri,
            'media_type': media_type,
            'alt_text': metadata.get_best_alt(),
            'title': metadata.get_best_title(),
            'width': width,
            'height': height,
            'source_page': self.base_uri,
            'page_title': self.page.title,
            'page_description': self.page.description,
            'page_keywords': self.page.keywords,
            'page_content': self.page.content,
            'figure_caption': context.get('figure_caption'),
            'nearby_heading': context.get('nearby_heading'),
            'link_text': context.get('link_text'),
            'link_title': context.get('link_title'),
            'detail_page_uri': self._detail_page_for(element, detail_page_uri),
            'searchable_text': metadata.to_searchable_text(),
            'metadata': metadata.to_dict(),
        })

    def _accumulate(self, context: Dict[str, Any], alt_text: str,
                    title: str) -> MediaMetadata:
        """Never clobber, always append — every string near the item."""
        metadata = MediaMetadata()

        if alt_text:
            metadata.add_img_alt(alt_text)
        if title:
            metadata.add_img_title(title)

        if context.get('figure_caption'):
            metadata.add_figcaption(context['figure_caption'])
        if context.get('link_text'):
            metadata.add_link_text(context['link_text'])
        if context.get('link_title'):
            metadata.add_link_title(context['link_title'])
        if context.get('nearby_heading'):
            metadata.add_heading(context['nearby_heading'])
        if context.get('page_title'):
            metadata.add_page_title(context['page_title'])
        if context.get('page_h1'):
            metadata.add_heading(context['page_h1'])

        if self.page.description:
            metadata.add_description(self.page.description)

        return metadata

    def _detail_page_for(self, element, detail_page_uri: str) -> Optional[str]:
        """The page holding the full-res image, for a gallery thumbnail.

        Gallery shape: a thumbnail wrapped in a link to a page that holds
        the full-size image, which resolve_canonical_image then follows.
        """
        if detail_page_uri:
            resolved = _safe_urljoin(self.base_uri, detail_page_uri)
            return resolved if (resolved and _is_http_uri(resolved)) else None
        if not element:
            return None

        parent_link = element.find_parent('a', href=True)
        if not parent_link:
            return None

        href = (parent_link.get('href') or '').strip()
        if not href:
            return None

        resolved = _safe_urljoin(self.base_uri, href)
        if not resolved or not _is_http_uri(resolved):
            return None
        # A link straight to an image IS the full-res: no page to visit.
        if get_media_type_from_extension(resolved):
            return None

        # Following an offsite link would walk the crawl off the domain
        # it was pointed at.
        if _host_of(self.base_uri) != _host_of(resolved):
            return None
        return resolved


def _pixels(value) -> Optional[int]:
    """A dimension attribute as a pixel count.

    None when it isn't one: "100%" and "auto" are CSS, and storing them
    as pixel counts poisons any size filtering downstream.
    """
    if not value:
        return None
    s = str(value).strip()
    return int(s) if s.isascii() and s.isdigit() else None


def _srcset_uris(srcset: str) -> List[str]:
    """The addresses in a srcset, without their size descriptors.

    Follows HTML Living Standard §4.8.4.3.7 so URLs containing commas
    (e.g. CDN transform parameters or data: URIs) are not shattered.
    """
    if not srcset:
        return []
    uris: List[str] = []
    i = 0
    n = len(srcset)
    while i < n:
        while i < n and (srcset[i].isspace() or srcset[i] == ','):
            i += 1
        if i >= n:
            break
        start = i
        while i < n and not srcset[i].isspace():
            i += 1
        url_token = srcset[start:i]
        if url_token.endswith(','):
            candidate = url_token.rstrip(',')
            if candidate:
                uris.append(candidate)
            continue
        if url_token:
            uris.append(url_token)
        in_parens = False
        while i < n:
            ch = srcset[i]
            if ch == '(':
                in_parens = True
            elif ch == ')':
                in_parens = False
            elif ch == ',' and not in_parens:
                i += 1
                break
            i += 1
    return uris


# Lazy-loading attributes. On a lazy page there is no real src until
# script runs, so these are the only address a crawler ever sees.
_LAZY_ATTRS = ('data-src', 'data-lazy-src', 'data-original', 'data-srcset')


def _collect_img_tags(soup, add) -> None:
    """<img>: src, every srcset candidate, and the lazy attributes."""
    for img in soup.find_all('img'):
        alt = img.get('alt', '')
        title = img.get('title', '')

        src = img.get('src')
        if src:
            add(src, 'image', alt, title,
                _pixels(img.get('width')), _pixels(img.get('height')),
                element=img)

        # A responsive image is several files; taking only the src
        # misses the resolutions that matter.
        for candidate in _srcset_uris(img.get('srcset', '')):
            add(candidate, 'image', alt, title, element=img)

        for attr in _LAZY_ATTRS:
            lazy = img.get(attr)
            if not lazy:
                continue
            if attr.endswith('srcset'):
                for candidate in _srcset_uris(lazy):
                    add(candidate, 'image', alt, title, element=img)
            else:
                add(lazy, 'image', alt, title, element=img)


def _collect_picture_sources(soup, add) -> None:
    """<picture><source srcset="...">."""
    for picture in soup.find_all('picture'):
        for source in picture.find_all('source'):
            for candidate in _srcset_uris(source.get('srcset', '')):
                add(candidate, 'image')


def _collect_video_tags(soup, add, collect_images: bool,
                        collect_videos: bool = True) -> None:
    """<video>: src, poster still, and nested <source> elements."""
    for video in soup.find_all('video'):
        title = video.get('title', '')

        if collect_videos:
            src = video.get('src')
            if src:
                add(src, 'video', title=title, element=video)

        # The poster is a still frame — an image asset, not a video.
        poster = video.get('poster')
        if poster and collect_images:
            add(poster, 'image', title=f"Video poster: {title}", element=video)

        if collect_videos:
            for source in video.find_all('source'):
                src = source.get('src')
                if src:
                    add(src, 'video', title=title)


def _collect_audio_tags(soup, add) -> None:
    """<audio>: src and nested <source> elements."""
    for audio in soup.find_all('audio'):
        title = audio.get('title', '')

        src = audio.get('src')
        if src:
            add(src, 'audio', title=title)

        for source in audio.find_all('source'):
            src = source.get('src')
            if src:
                add(src, 'audio', title=title)


# Always collected, whatever the mode: these are what a page NEEDS to
# render, not media a mode filter is about.
_ALWAYS_COLLECTED = ('code', 'font', 'style')


def _collect_media_links(soup, add, wanted, base_uri: str = "") -> None:
    """<a href> pointing at a media / code / font / style file."""
    for a in soup.find_all('a', href=True):
        href = (a['href'] or '').strip()
        if not href:
            continue
        resolved = _safe_urljoin(base_uri, href) if base_uri else href
        if not resolved:
            continue
        media_type = get_media_type_from_extension(resolved)
        if media_type in wanted or media_type in _ALWAYS_COLLECTED:
            add(resolved, media_type, alt_text=a.get_text(strip=True)[:100])


def _collect_link_rel(soup, add, base_uri: str = "") -> None:
    """<link>: stylesheets and preloaded fonts/styles."""
    for link in soup.find_all('link', href=True):
        href = (link.get('href') or '').strip()
        if not href:
            continue
        rel = link.get('rel', [])
        if isinstance(rel, str):
            rel = rel.split()
        rel_lower = {r.lower() for r in rel}
        as_attr = (link.get('as') or '').strip().lower()

        if 'stylesheet' in rel_lower:
            add(href, 'style', alt_text='stylesheet')
        elif 'preload' in rel_lower and as_attr == 'font':
            add(href, 'font', alt_text='preload font')
        elif 'preload' in rel_lower and as_attr == 'style':
            add(href, 'style', alt_text='preload style')
        else:
            resolved = _safe_urljoin(base_uri, href) if base_uri else href
            if not resolved:
                continue
            media_type = get_media_type_from_extension(resolved)
            if media_type in ('font', 'style'):
                add(resolved, media_type, alt_text=f'link {media_type}')


def _collect_scripts(soup, add) -> None:
    """<script src="...">."""
    for script in soup.find_all('script', src=True):
        src = script.get('src')
        if src:
            add(src, 'code', alt_text='script')


# `url(` is CSS syntax, not one of our identifiers — the url->uri
# convention stops at the wire. Spelled `uri(` these patterns matched no
# real stylesheet and the extraction was silently dead.
# Two-step linear scan avoids quadratic backtracking on unclosed blocks
# and captures every `url(...)` inside a multi-source @font-face rule.
_FONT_FACE_BLOCK_PATTERN = re.compile(
    r'@font-face\s*\{([^{}]*)\}',
    re.IGNORECASE,
)
_CSS_URL_PATTERN = re.compile(
    r'url\(\s*["\']?([^"\')\s]+)["\']?\s*\)',
    re.IGNORECASE,
)
_BACKGROUND_PATTERN = re.compile(
    r'background(?:-image)?\s*:\s*url\(\s*["\']?([^"\')\s]+)["\']?\s*\)',
    re.IGNORECASE,
)


def _collect_font_faces(soup, add) -> None:
    """@font-face src declarations in <style> blocks."""
    for style_tag in soup.find_all('style'):
        css = style_tag.string or style_tag.get_text()
        if css:
            for block in _FONT_FACE_BLOCK_PATTERN.findall(css):
                for match in _CSS_URL_PATTERN.findall(block):
                    add(match, 'font', alt_text='font-face')


def _collect_css_backgrounds(soup, add) -> None:
    """CSS background images, inline and in <style> blocks."""
    for elem in soup.find_all(style=True):
        for match in _BACKGROUND_PATTERN.findall(elem.get('style', '')):
            add(match, 'image')

    for style_tag in soup.find_all('style'):
        css = style_tag.string or style_tag.get_text()
        if css:
            for match in _BACKGROUND_PATTERN.findall(css):
                add(match, 'image')


# Open Graph / Twitter card property names are spec'd elsewhere; ours to
# read, not ours to rename.
_OG_IMAGE_PROPERTIES = ('og:image', 'og:image:url',
                        'twitter:image', 'twitter:image:src')
_OG_VIDEO_PROPERTIES = ('og:video', 'og:video:url', 'twitter:player')
_SCALAR_META_KEYS = ('og:title', 'og:image:alt', 'media:filename',
                     'media:url', 'media:type')


def _scalar_meta(soup) -> Dict[str, str]:
    """The single-valued meta tags, last occurrence winning."""
    found = {}
    for meta in soup.find_all('meta'):
        key = (meta.get('property', '') or meta.get('name', '')).lower()
        if key in _SCALAR_META_KEYS:
            found[key] = meta.get('content', '')
    return found


def _collect_meta_media(soup, add, collect_images: bool,
                        collect_videos: bool, collect_audio: bool) -> None:
    """Open Graph / Twitter card assets, plus the custom media:url pair."""
    meta = _scalar_meta(soup)
    og_title = meta.get('og:title')
    og_image_alt = meta.get('og:image:alt')
    media_filename = meta.get('media:filename')

    def _content(tag):
        prop = (tag.get('property', '') or tag.get('name', '')).lower()
        return prop, tag.get('content', '')

    if collect_images:
        for tag in soup.find_all('meta'):
            prop, content = _content(tag)
            if content and prop in _OG_IMAGE_PROPERTIES:
                add(content, 'image',
                    alt_text=og_image_alt or og_title or media_filename,
                    title=og_title or media_filename
                    or 'Open Graph/Twitter image')

    if collect_videos:
        for tag in soup.find_all('meta'):
            prop, content = _content(tag)
            if content and prop in _OG_VIDEO_PROPERTIES:
                add(content, 'video',
                    title=og_title or media_filename
                    or 'Open Graph/Twitter video')

    media_uri = meta.get('media:url')
    if not media_uri:
        return

    detected_type = meta.get('media:type') or 'image'    # default to image
    enabled = {'image': collect_images, 'video': collect_videos,
               'audio': collect_audio}
    if enabled.get(detected_type):
        add(media_uri, detected_type, alt_text=og_title,
            title=og_title or media_filename)


def extract_media_from_html(html: str, base_uri: str,
                            mode: CrawlMode = CrawlMode.MEDIA) -> List[Dict[str, Any]]:
    """
    Extract media URIs from HTML content.

    Extracts from:
    - <img src="..."> and <img srcset="...">
    - <picture><source srcset="..."></picture>
    - <video src="..."> and <video poster="...">
    - <source src="..."> (within video/audio)
    - <audio src="...">
    - CSS background-image: url(...)
    - <a href="..."> pointing to media files
    - data-src, data-lazy-src (lazy loading)
    - Open Graph and Twitter card meta tags

    Each source is one _collect_* function taking the soup and the
    collector's ``add``; the order they run in is the order items come
    back in.

    Args:
        html: HTML content
        base_uri: Base URI for resolving relative URIs
        mode: CrawlMode to filter what types to extract

    Returns:
        List of dicts with 'uri', 'media_type', 'alt_text', 'title', etc.
    """
    collect_images = mode in (CrawlMode.IMAGES, CrawlMode.MEDIA, CrawlMode.ALL)
    collect_videos = mode in (CrawlMode.VIDEOS, CrawlMode.MEDIA, CrawlMode.ALL)
    collect_audio = mode in (CrawlMode.MEDIA, CrawlMode.ALL)

    soup = BeautifulSoup(html, "html.parser")
    collector = _MediaCollector(base_uri, _page_metadata(soup))
    add = collector.add

    if collect_images:
        _collect_img_tags(soup, add)
        _collect_picture_sources(soup, add)
    if collect_videos or collect_images:
        _collect_video_tags(soup, add, collect_images, collect_videos)
    if collect_audio:
        _collect_audio_tags(soup, add)

    wanted = frozenset(kind for kind, on in (('image', collect_images),
                                             ('video', collect_videos),
                                             ('audio', collect_audio)) if on)
    _collect_media_links(soup, add, wanted, base_uri)
    _collect_link_rel(soup, add, base_uri)
    _collect_scripts(soup, add)
    _collect_font_faces(soup, add)
    if collect_images:
        _collect_css_backgrounds(soup, add)
    _collect_meta_media(soup, add, collect_images, collect_videos,
                        collect_audio)

    logger.debug(f"Extracted {len(collector.items)} media items from {base_uri}")
    return collector.items


# ============================================================================
# Hydra Mode: Feed/Sitemap Discovery and Parsing
# ============================================================================

@dataclass
class FeedItem:
    """Represents an item discovered from RSS/Atom/Sitemap."""
    uri: str
    title: Optional[str] = None
    published: Optional[str] = None  # ISO date string
    updated: Optional[str] = None
    priority: float = 0.5  # Sitemap priority (0.0-1.0)


def discover_feeds(html: str, base_uri: str) -> List[str]:
    """
    Discover RSS/Atom feed and sitemap URIs from HTML.

    Looks for:
    - <link rel="alternate" type="application/rss+xml">
    - <link rel="alternate" type="application/atom+xml">
    - <link rel="sitemap" href="...">
    - Common sitemap locations: /sitemap.xml, /sitemap_index.xml
    """
    feeds: List[str] = []
    soup = BeautifulSoup(html, 'html.parser')

    # RSS/Atom feeds and sitemaps from <link> tags (case-insensitive rel/type)
    for link in soup.find_all('link', href=True):
        rel = link.get('rel') or []
        if isinstance(rel, str):
            rel = rel.split()
        rel_lower = {r.lower() for r in rel}
        link_type = (link.get('type') or '').lower()
        href = (link.get('href') or '').strip()
        if not href:
            continue
        resolved = _safe_urljoin(base_uri, href)
        if not resolved or not _is_http_uri(resolved):
            continue
        if 'alternate' in rel_lower and ('rss' in link_type or 'atom' in link_type):
            if resolved not in feeds:
                feeds.append(resolved)
        elif 'sitemap' in rel_lower:
            if resolved not in feeds:
                feeds.append(resolved)

    # Common sitemap locations
    base = _origin_of(base_uri)
    if base:
        common_sitemaps = [
            '/sitemap.xml',
            '/sitemap_index.xml',
            '/sitemap-index.xml',
            '/sitemaps.xml',
        ]
        for path in common_sitemaps:
            sitemap_uri = base + path
            if sitemap_uri not in feeds:
                feeds.append(sitemap_uri)

    return feeds


def parse_rss(xml_content: str, base_uri: str) -> List[FeedItem]:
    """Parse RSS feed and extract items."""
    items = []
    try:
        soup = BeautifulSoup(xml_content, 'xml')
        for item in soup.find_all('item'):
            link = item.find('link')
            title = item.find('title')
            pub_date = item.find('pubDate')

            if link:
                uri = link.get_text().strip() if link.get_text() else (link.get('href') or '').strip()
                if uri:
                    resolved = _safe_urljoin(base_uri, uri)
                    if resolved and _is_http_uri(resolved):
                        items.append(FeedItem(
                            uri=resolved,
                            title=title.get_text().strip() if title else None,
                            published=pub_date.get_text().strip() if pub_date else None,
                        ))
    except Exception as e:
        logger.debug(f"RSS parse error: {e}")
    return items


def parse_atom(xml_content: str, base_uri: str) -> List[FeedItem]:
    """Parse Atom feed and extract entries."""
    items = []
    try:
        soup = BeautifulSoup(xml_content, 'xml')
        for entry in soup.find_all('entry'):
            # Atom uses <link href="..."> or <link>uri</link>; prefer rel="alternate"
            # (RFC 4287 §4.2.7.2: omitted rel defaults to "alternate").
            links = entry.find_all('link')
            chosen = None
            for lk in links:
                rel = (lk.get('rel') or 'alternate').strip().lower()
                if rel == 'alternate':
                    chosen = lk
                    break
            if chosen is None and links:
                chosen = links[0]

            title = entry.find('title')
            published = entry.find('published')
            updated = entry.find('updated')

            uri = None
            if chosen:
                uri = (chosen.get('href') or chosen.get_text() or '').strip()

            if uri:
                resolved = _safe_urljoin(base_uri, uri)
                if resolved and _is_http_uri(resolved):
                    items.append(FeedItem(
                        uri=resolved,
                        title=title.get_text().strip() if title else None,
                        published=published.get_text().strip() if published else None,
                        updated=updated.get_text().strip() if updated else None,
                    ))
    except Exception as e:
        logger.debug(f"Atom parse error: {e}")
    return items


def parse_sitemap(xml_content: str, base_uri: str) -> Tuple[List[FeedItem], List[str]]:
    """
    Parse sitemap and extract URIs.

    Returns:
        Tuple of (items, sub_sitemaps) - items are page URIs, sub_sitemaps are nested sitemap URIs
    """
    items = []
    sub_sitemaps = []
    try:
        soup = BeautifulSoup(xml_content, 'xml')

        # Check for sitemap index (contains other sitemaps)
        for sitemap in soup.find_all('sitemap'):
            loc = sitemap.find('loc')
            if loc:
                raw_loc = loc.get_text().strip()
                if not raw_loc:
                    continue
                resolved = _safe_urljoin(base_uri, raw_loc)
                if resolved and _is_http_uri(resolved):
                    sub_sitemaps.append(resolved)

        # Regular sitemap URIs.
        #
        # The ELEMENT is <url> — sitemaps.org schema, defined
        # elsewhere. The url->uri convention covers our own identifiers,
        # not wire vocabulary: spelled 'uri' this matched nothing, every
        # valid sitemap parsed to zero page entries and only the
        # <sitemap> index branch worked.
        for uri_tag in soup.find_all('url'):
            loc = uri_tag.find('loc')
            lastmod = uri_tag.find('lastmod')
            priority = uri_tag.find('priority')

            if loc:
                uri = loc.get_text().strip()
                if not uri:
                    continue
                resolved = _safe_urljoin(base_uri, uri)
                if not resolved or not _is_http_uri(resolved):
                    continue
                prio_val = 0.5
                if priority:
                    try:
                        prio_val = float(priority.get_text().strip())
                    except ValueError:
                        prio_val = 0.5
                items.append(FeedItem(
                    uri=resolved,
                    updated=lastmod.get_text().strip() if lastmod else None,
                    priority=prio_val,
                ))
    except Exception as e:
        logger.debug(f"Sitemap parse error: {e}")
    return items, sub_sitemaps


def parse_feed(content: str, uri: str) -> Tuple[List[FeedItem], List[str]]:
    """
    Auto-detect feed type and parse.

    Returns:
        Tuple of (items, sub_feeds) - sub_feeds for sitemap indexes
    """
    if not content:
        return [], []
    head = content[:65536].lower()

    if re.search(r'<(?:\w+:)?(?:urlset|sitemapindex)(?:[\s>/]|$)', head):
        return parse_sitemap(content, uri)
    elif re.search(r'<(?:\w+:)?(?:rss|channel)(?:[\s>/]|$)', head):
        return parse_rss(content, uri), []
    elif re.search(r'<(?:\w+:)?feed(?:[\s>/]|$)', head):
        return parse_atom(content, uri), []
    else:
        logger.debug(f"Unknown feed format: {uri}")
        return [], []


def _detail_page_title(soup) -> Optional[str]:
    """The detail page's own name, by descending specificity.

    Each rung falls through on an EMPTY value, not just a missing tag —
    a present-but-blank og:title is exactly as useless as no og:title.
    """
    title = None

    og_title = soup.find('meta', property='og:title')
    if og_title:
        title = og_title.get('content', '').strip()

    # A one- or two-character alt is layout (a spacer, a bullet), not a name.
    if not title:
        for img in soup.find_all('img', alt=True):
            alt = img.get('alt', '').strip()
            if alt and len(alt) > 2:
                title = alt
                break

    if not title:
        h1_tag = soup.find('h1')
        if h1_tag:
            title = h1_tag.get_text(strip=True)

    if not title:
        title_tag = soup.find('title')
        if title_tag:
            title = title_tag.get_text(strip=True)

    return title


def _detail_page_description(soup) -> Optional[str]:
    """og:description, falling back to the plain description meta."""
    description = None

    og_desc = soup.find('meta', property='og:description')
    if og_desc:
        description = og_desc.get('content', '')

    if not description:
        meta_desc = soup.find('meta', attrs={'name': 'description'})
        if meta_desc:
            description = meta_desc.get('content', '')

    return description


def _detail_page_text(soup, limit: int = 10000) -> Optional[str]:
    """Body text with site chrome removed, for full-text search.

    Nav / header / footer text is identical on every page of a site, so
    leaving it in makes every detail page look alike to an index.

    DESTRUCTIVE: decomposes those elements out of ``soup``. Callers must
    read any metadata they need BEFORE calling this.
    """
    body = soup.find('body')
    if not body:
        return None

    for tag in body.find_all(['script', 'style', 'nav',
                              'footer', 'header', 'aside']):
        tag.decompose()

    return body.get_text(separator=' ', strip=True)[:limit]


def _canonical_by_parent_path(soup, detail_page_uri, thumbnail_uri):
    """REST shape: /media/ID/details displaying /media/ID.

    The detail page is a view OF a resource, so the resource itself is
    the full-res image.
    """
    origin = _origin_of(detail_page_uri)
    if not origin:
        return None
    try:
        detail_path = urlsplit(detail_page_uri).path or ""
    except ValueError:
        return None
    path_segments = detail_path.rstrip('/').split('/')
    if len(path_segments) <= 1:
        return None

    parent_path = '/'.join(path_segments[:-1])
    parent_uri = f"{origin}{parent_path}"

    for img in soup.find_all('img', src=True):
        full_src = _safe_urljoin(detail_page_uri, img.get('src', ''))
        if not full_src:
            continue
        if full_src == parent_uri or full_src.rstrip('/') == parent_uri:
            if full_src != thumbnail_uri:
                return full_src
    return None


def _canonical_by_versioned_link(soup, detail_page_uri, thumbnail_uri=None):
    """An <a> carrying query params wrapped around an <img>.

    Query params signal a cache-busted or timestamped full-size variant.
    A same-host address with params but no image extension is taken too:
    that is the shape of a render/download endpoint.
    """
    detail_host = _host_of(detail_page_uri)

    for a_tag in soup.find_all('a', href=True):
        full_href = _safe_urljoin(detail_page_uri, a_tag.get('href', ''))
        if not full_href or '?' not in full_href:
            continue
        if not a_tag.find('img'):
            continue

        if get_media_type_from_extension(full_href) == 'image':
            return full_href

        href_host = _host_of(full_href)
        if href_host == detail_host or not href_host:
            return full_href
    return None


def _canonical_by_download_link(soup, detail_page_uri, thumbnail_uri=None):
    """<a download> — semantic HTML saying "this is the file"."""
    for a_tag in soup.find_all('a', href=True, download=True):
        href = a_tag.get('href', '')
        if not href:
            continue
        full_href = _safe_urljoin(detail_page_uri, href)
        if full_href and get_media_type_from_extension(full_href) == 'image':
            return full_href
    return None


def _canonical_by_shared_path(soup, detail_page_uri, thumbnail_uri):
    """Same host, sharing at least two path segments with the page.

    Weakest of the structural rules, so it runs last of the four: shared
    path structure suggests the same underlying resource, but only
    suggests it.
    """
    try:
        detail_parsed = urlsplit(detail_page_uri)
    except ValueError:
        return None
    detail_host = (detail_parsed.hostname or "").lower()
    if not detail_host:
        return None
    detail_parts = (detail_parsed.path or "").rstrip('/').split('/')

    for img in soup.find_all('img', src=True):
        full_src = _safe_urljoin(detail_page_uri, img.get('src', ''))
        if not full_src or full_src == thumbnail_uri:
            continue

        try:
            img_parsed = urlsplit(full_src)
        except ValueError:
            continue
        if (img_parsed.hostname or "").lower() != detail_host:
            continue

        img_parts = (img_parsed.path or "").rstrip('/').split('/')
        common = sum(1 for d, i in zip(detail_parts, img_parts) if d == i)
        if common >= 2:
            return full_src
    return None


# Structural rules for finding a full-res image, strongest first. Purely
# structural by design — no site-specific strings, so a new gallery needs
# no new code. First rule to return an address wins; og:image is the
# fallback below them all.
_CANONICAL_RULES = (
    _canonical_by_parent_path,
    _canonical_by_versioned_link,
    _canonical_by_download_link,
    _canonical_by_shared_path,
)


def parse_detail_page(html: str, detail_page_uri: str, thumbnail_uri: str,
                      embedding_title: Optional[str] = None) -> Dict[str, Any]:
    """Extract the canonical image and metadata from a detail page.

    Pure: no network, no I/O. It lived as a closure inside
    ``resolve_canonical_image`` purely to capture the four arguments now
    passed explicitly, which put the whole of it — every title rung and
    every canonical rule — behind a socket.

    Title: prefers ``embedding_title`` (from the listing page where the
    image was found, which describes the image) over the detail page's
    own title (which often just names the site).
    """
    soup = BeautifulSoup(html, "html.parser")

    detail_title = _detail_page_title(soup)
    og_image = soup.find('meta', property='og:image')

    result = {
        'detail_page_uri': detail_page_uri,
        'canonical_uri': None,
        'embedding_title': embedding_title,          # from listing page
        'detail_title': detail_title,                # from detail page
        'detail_content': None,                      # body text
        'title': embedding_title or detail_title,    # best available
        'description': _detail_page_description(soup),
        'og_image': og_image.get('content', '') if og_image else None,
    }

    # Body extraction decomposes chrome out of the tree, so it runs after
    # the metadata reads above and before the canonical rules below —
    # the original order, kept deliberately. An <img> inside a <header>
    # stops being a candidate once this has run.
    result['detail_content'] = _detail_page_text(soup)

    canonical_uri = None
    for rule in _CANONICAL_RULES:
        canonical_uri = rule(soup, detail_page_uri, thumbnail_uri)
        if canonical_uri:
            break

    # og:image is the last resort: it is the least specific claim on the
    # page, since a site-wide banner also lives there. Resolved against
    # the page like every rule above — og:image is spec'd absolute but is
    # relative on plenty of real sites, and the caller FETCHES what comes
    # back. Resolve before the thumbnail comparison too, so a relative
    # spelling of the thumbnail cannot slip past it.
    if not canonical_uri and result['og_image']:
        og_uri = _safe_urljoin(detail_page_uri, result['og_image'])
        if og_uri and _is_http_uri(og_uri) and og_uri != thumbnail_uri:
            canonical_uri = og_uri

    result['canonical_uri'] = canonical_uri
    return result


# A crawl budget of -1 means "no ceiling". Expressed as a large finite
# number so the loop bounds stay ordinary comparisons.
UNLIMITED = 999999

# Addresses that came from a feed or sitemap are known-good content, so
# they enter the link registry pre-scored and get crawled first.
HYDRA_PRIORITY = 100

# What a cross-domain link must score to be worth leaving the domain the
# crawl was pointed at. Deliberately hard to reach.
CROSS_DOMAIN_SCORE_FLOOR = 30

# Modes that collect assets as well as (or instead of) text.
MEDIA_MODES = (CrawlMode.IMAGES, CrawlMode.VIDEOS,
               CrawlMode.MEDIA, CrawlMode.ALL)

_FEED_SUFFIXES = ('.xml', '.rss', '.atom', 'feed', 'feeds')
_FEED_PATH_MARKERS = ('/feed', '/rss', 'atom.xml')


def looks_like_feed(uri: str, html: str) -> bool:
    """Whether a fetch returned a feed where a page was expected.

    Checked by address AND by content, because neither alone is enough:
    plenty of feeds are served from ordinary-looking addresses, and an
    address ending in .rss is a feed whatever it returns. Running text
    extraction over a feed produces noise, and the crawl then follows
    whatever the noise looks like.
    """
    if uri.endswith(_FEED_SUFFIXES):
        return True
    if any(marker in uri for marker in _FEED_PATH_MARKERS):
        return True

    head = html[:500]
    return html.strip().startswith('<?xml') or '<rss' in head or '<feed' in head


def _log_top_candidates(candidates: List[Dict], depth: int) -> None:
    """Log the strongest candidates of each domain class for one wave."""
    same = [c for c in candidates
            if c['is_same_domain'] and c['combined_score'] > 0][:10]
    cross = [c for c in candidates
             if not c['is_same_domain'] and c['combined_score'] > 0][:5]

    if same:
        logger.info(f"Top {len(same)} depth-{depth} same-domain candidates:")
        for i, link in enumerate(same, 1):
            logger.info(f"  {i}. [{link['combined_score']:.1f}] {link['uri']} (keyword={link['link_score']:.1f}, seen={link['seen_count']}x)")

    if cross:
        logger.info(f"Top {len(cross)} depth-{depth} cross-domain candidates (crawled only above {CROSS_DOMAIN_SCORE_FLOOR}):")
        for i, link in enumerate(cross, 1):
            logger.info(f"  {i}. [{link['combined_score']:.1f}] {link['uri']} ({link['domain']}, keyword={link['link_score']:.1f})")


# Robots & page cache bounds
ROBOTS_TTL_S = 86400.0
ROBOTS_UNREACHABLE_TTL_S = 120.0
ROBOTS_MAX_ORIGINS = 1024
PAGE_CACHE_TTL_S = 300.0
PAGE_CACHE_MAX_ENTRIES = 256


class AsyncWebFetcher:
    """
    Async web fetcher that respects robots.txt and crawl delays.
    Designed for use with Discord bot's async event loop.
    """

    def __init__(
        self,
        user_agent: str = "uncloseai.com/1.42 (ethical web crawler; +https://uncloseai.com)",
        default_crawl_delay: float = DEFAULT_CRAWL_DELAY,
        fast_mode: bool = False,
        allow_private_ips: bool = False,
    ):
        self.user_agent = user_agent
        self.default_crawl_delay = default_crawl_delay
        self.fast_mode = fast_mode
        self.allow_private_ips = allow_private_ips

        # Timeouts: 5s in fast mode, 60s normally
        self.media_timeout = 5 if fast_mode else 60
        self.page_timeout = 5 if fast_mode else 15

        # Parallel workers for page fetching: 3x CPU in fast mode, 1 otherwise
        import multiprocessing
        self.max_page_workers = multiprocessing.cpu_count() * 3 if fast_mode else 1

        # Caches for robots.txt and crawl delays per domain
        self.robot_parsers: Dict[str, Optional[RobotFileParser]] = {}
        # origin -> why its robots.txt couldn't be read (a full disallow)
        self.robots_unreachable: Dict[str, str] = {}
        self._robots_expires_at: Dict[str, float] = {}
        self._robots_inflight: Dict[Tuple[int, str], asyncio.Future] = {}
        self.domain_crawl_delays: Dict[str, float] = {}
        self.domain_last_fetched: Dict[str, float] = {}
        self._domain_next_allowed: Dict[str, float] = {}

        # One shared ClientSession for the fetcher's lifetime, built
        # lazily inside the event loop on first fetch (see _get_session).
        # Reused across every page so a fast wide crawl keeps connections
        # alive instead of paying TCP+TLS per request — the dominant cost
        # once crawl-delay is 0. Released by aclose().
        self._session: Optional["aiohttp.ClientSession"] = None
        self._session_loop: Optional[asyncio.AbstractEventLoop] = None
        self._resolver: Optional[aiohttp.abc.AbstractResolver] = None

        # Page cache: {uri: (html, links, timestamp)}
        self.cache_ttl: float = PAGE_CACHE_TTL_S
        self.page_cache_max_size: int = PAGE_CACHE_MAX_ENTRIES
        self.page_cache: Dict[str, Tuple[str, List, float]] = {}
        self._page_cache_meta: Dict[str, Tuple[bool, bool, bool]] = {}
        self._redirect_targets: Dict[str, str] = {}

        # Last discovered feeds (populated by fetch_feeds)
        self._last_discovered_feeds: List[str] = []

        # Domain skip list: domains with too many consecutive timeouts
        self.skip_domains: Set[str] = set()
        self.domain_timeout_counts: Dict[str, int] = {}
        self.MAX_CONSECUTIVE_TIMEOUTS = 5

        logger.info(f"AsyncWebFetcher initialized with user-agent: {self.user_agent}")

    async def __aenter__(self) -> "AsyncWebFetcher":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def _get_session(self) -> "aiohttp.ClientSession":
        """Lazily build one shared ClientSession for the fetcher's life.

        A shared session (with a keepalive TCP connector sized to the
        page-worker width) lets a wide fast crawl reuse connections
        across pages instead of opening TCP+TLS per request — measured
        ~3x on a wide wave. Must be built inside a running event loop;
        release it with :meth:`aclose` when the crawl finishes.

        If the session was built on an earlier (now closed or different)
        event loop, drop and rebuild it on the current loop. Sessions
        injected directly onto ``self._session`` (``_session_loop is None``)
        are preserved as-is.
        """
        running_loop = asyncio.get_running_loop()
        if (
            self._session is not None
            and self._session_loop is not None
            and (self._session_loop is not running_loop or self._session_loop.is_closed())
        ):
            self._session = None
            self._resolver = None
            self._session_loop = None

        if self._session is None or self._session.closed:
            resolver = None if self.allow_private_ips else _PublicOnlyResolver()
            connector = aiohttp.TCPConnector(
                limit=max(self.max_page_workers * 2, 10),
                limit_per_host=max(self.max_page_workers, 1),
                ttl_dns_cache=300,
                keepalive_timeout=30,
                enable_cleanup_closed=True,
                resolver=resolver,
            )
            session = aiohttp.ClientSession(connector=connector)
            if getattr(session, "connector", None) is not connector:
                await connector.close()
                if resolver is not None:
                    await resolver.close()
                resolver = None
            self._session = session
            self._resolver = resolver
            self._session_loop = running_loop
        return self._session

    async def aclose(self) -> None:
        """Close the shared session and its pooled connections.

        Safe to call repeatedly and a no-op if no session was built. The
        crawl driver calls this in a ``finally`` so a fast crawl doesn't
        leak sockets (or emit aiohttp's "Unclosed client session"
        warning) on the way out.
        """
        session = self._session
        resolver = self._resolver
        session_loop = self._session_loop
        self._session = None
        self._resolver = None
        self._session_loop = None
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        same_loop = session_loop is None or session_loop is running_loop
        if session is not None and not getattr(session, "closed", False) and same_loop:
            await session.close()
        if resolver is not None and same_loop:
            await resolver.close()

    def _get_domain(self, uri: str) -> str:
        """Extract lowercased hostname from URI, or empty string if absent/invalid."""
        if not uri:
            return ""
        try:
            return (urlsplit(uri).hostname or "").lower()
        except ValueError:
            return ""

    def _store_robots_cache(
        self,
        origin: str,
        parser: Optional[RobotFileParser],
        ttl: float,
        unreachable_why: Optional[str] = None,
    ) -> None:
        """Store a robots.txt decision with TTL and bounded origin count."""
        now_mono = time.monotonic()
        if len(self.robot_parsers) >= ROBOTS_MAX_ORIGINS and origin not in self.robot_parsers:
            expired = [k for k, exp in self._robots_expires_at.items() if now_mono >= exp]
            for k in expired:
                self.robot_parsers.pop(k, None)
                self.robots_unreachable.pop(k, None)
                self._robots_expires_at.pop(k, None)
            while len(self.robot_parsers) >= ROBOTS_MAX_ORIGINS:
                oldest = next(iter(self.robot_parsers))
                self.robot_parsers.pop(oldest, None)
                self.robots_unreachable.pop(oldest, None)
                self._robots_expires_at.pop(oldest, None)

        self.robot_parsers[origin] = parser
        self._robots_expires_at[origin] = now_mono + ttl
        if unreachable_why is not None:
            self.robots_unreachable[origin] = unreachable_why
        else:
            self.robots_unreachable.pop(origin, None)

    async def _fetch_robots_txt(self, domain: str, scheme: str = "https",
                                authority: Optional[str] = None) -> Optional[RobotFileParser]:
        """
        Fetch and parse robots.txt for a domain, at the page's own scheme,
        host & port (authority) as RFC 9309 scopes it.
        Returns RobotFileParser or None if not available (4xx: crawl
        freely). Unreachable (429/5xx or no answer) is a full disallow, as RFC
        9309 says: a site we can't ask is not crawled.
        """
        # One answer per origin (scheme://host:port), as RFC 9309 scopes
        # robots.txt; crawl delays stay per host (politeness, not scope).
        scheme_lower = (scheme or "https").lower()
        auth = authority or (_format_host(domain) if domain else "")
        origin = f"{scheme_lower}://{auth}"

        if origin in self.robot_parsers:
            expires = self._robots_expires_at.get(origin)
            if expires is None or time.monotonic() < expires:
                logger.debug(f"Using cached robots.txt for {origin}")
                return self.robot_parsers[origin]
            self.robot_parsers.pop(origin, None)
            self.robots_unreachable.pop(origin, None)
            self._robots_expires_at.pop(origin, None)

        loop = asyncio.get_running_loop()
        inflight_key = (id(loop), origin)
        existing = self._robots_inflight.get(inflight_key)
        if existing is not None and not existing.done():
            return await asyncio.shield(existing)

        fut = loop.create_future()
        self._robots_inflight[inflight_key] = fut
        try:
            result = await self._fetch_robots_txt_uncached(domain, origin)
            if not fut.done():
                fut.set_result(result)
            return result
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()
            raise
        finally:
            if self._robots_inflight.get(inflight_key) is fut:
                self._robots_inflight.pop(inflight_key, None)

    async def _fetch_robots_txt_uncached(
        self, domain: str, origin: str
    ) -> Optional[RobotFileParser]:
        """Perform the actual HTTP fetch (with bounded redirects) for robots.txt."""
        logger.info(f"Fetching robots.txt for {origin}")
        robots_uri = f"{origin}/robots.txt"
        if not _is_public_uri(robots_uri, self.allow_private_ips):
            return self._robots_unreachable(domain, origin, "invalid or non-public URI")

        parser = RobotFileParser()
        # ``set_url`` is a stdlib RobotFileParser method — the url→uri
        # rename mistakenly touched it. The instance method name comes
        # from Python's urllib.robotparser and can't be renamed.
        parser.set_url(robots_uri)

        current_uri = robots_uri
        try:
            session = await self._get_session()
            for hop in range(MAX_REDIRECTS + 1):
                if not _is_public_uri(current_uri, self.allow_private_ips):
                    return self._robots_unreachable(domain, origin, "redirect to invalid or non-public URI")
                hop_domain = self._get_domain(current_uri)
                if hop > 0 and hop_domain in self.skip_domains:
                    return self._robots_unreachable(domain, origin, f"redirect to skipped domain {hop_domain}")
                if hop > 0 and active_refusal(current_uri):
                    return self._robots_unreachable(domain, origin, "redirect target refused")

                async with session.get(
                    current_uri,
                    headers={"User-Agent": self.user_agent},
                    timeout=aiohttp.ClientTimeout(total=5),
                    allow_redirects=False,
                ) as response:
                    if response.status in _REDIRECT_STATUSES:
                        location = _get_header(response.headers, "Location")
                        if not location:
                            return self._robots_unreachable(domain, origin, f"HTTP {response.status} without Location")
                        if hop >= MAX_REDIRECTS:
                            return self._robots_unreachable(domain, origin, "too many redirects")
                        next_uri = _safe_urljoin(current_uri, location)
                        if not next_uri:
                            return self._robots_unreachable(domain, origin, "malformed redirect Location")
                        current_uri = next_uri
                        continue

                    final_uri = str(response.url) if getattr(response, "url", None) else current_uri

                    if response.status == 200:
                        raw = await _read_bounded(response, MAX_ROBOTS_BYTES)
                        if raw is None:
                            logger.warning(f"robots.txt for {origin} exceeds {MAX_ROBOTS_BYTES} bytes: not crawling it")
                            return self._robots_unreachable(domain, origin, "robots.txt exceeds 500 KiB limit")
                        text = _decode_bytes(raw, response)
                        challenge = bot_challenge(text)
                        if challenge:
                            logger.warning(f"{challenge} bot challenge on robots.txt for {origin}: not crawling it")
                            remember_refusal(final_uri, 200, challenge=challenge)
                            return self._robots_unreachable(domain, origin, f"{challenge} bot challenge")

                        parser.parse(text.splitlines())
                        self._store_robots_cache(origin, parser, ROBOTS_TTL_S)

                        # Extract crawl delay (ignored in fast mode, capped at MAX_CRAWL_DELAY)
                        if self.fast_mode:
                            self.domain_crawl_delays[domain] = 0.0
                        else:
                            delay = parser.crawl_delay(self.user_agent)
                            if delay is not None:
                                self.domain_crawl_delays[domain] = min(max(float(delay), 0.0), MAX_CRAWL_DELAY)
                            else:
                                self.domain_crawl_delays[domain] = self.default_crawl_delay

                        logger.info(f"Parsed robots.txt for {domain}, crawl delay: {self.domain_crawl_delays[domain]}s")
                        return parser

                    elif response.status == 429 or response.status >= 500:
                        if response.status in (429, 503):
                            remember_refusal(
                                final_uri,
                                response.status,
                                _get_header(response.headers, "Retry-After"),
                            )
                        logger.warning(f"robots.txt unreachable for {domain} (status {response.status}): not crawling it")
                        return self._robots_unreachable(domain, origin, f"HTTP {response.status}")

                    else:
                        if response.status == 403:
                            ct = (_get_header(response.headers, "Content-Type") or "").lower()
                            if not ct or "html" in ct or "text" in ct:
                                raw_403 = await _read_bounded(response, BOT_CHALLENGE_MAX_BYTES)
                                if raw_403:
                                    challenge = bot_challenge(_decode_bytes(raw_403, response))
                                    if challenge:
                                        remember_refusal(final_uri, 403, challenge=challenge)
                                        return self._robots_unreachable(domain, origin, f"{challenge} bot challenge")
                        logger.info(f"No robots.txt for {origin} (status {response.status})")
                        self._store_robots_cache(origin, None, ROBOTS_TTL_S)
                        self.domain_crawl_delays[domain] = self.default_crawl_delay
                        return None

            return self._robots_unreachable(domain, origin, "too many redirects")
        except Exception as e:
            logger.warning(f"Could not fetch robots.txt for {domain}: {e}: not crawling it")
            return self._robots_unreachable(domain, origin, str(e) or e.__class__.__name__)

    def _robots_unreachable(self, domain: str, origin: str, why: str) -> RobotFileParser:
        """A full disallow for an origin whose robots.txt we couldn't read."""
        parser = RobotFileParser()
        parser.disallow_all = True
        self._store_robots_cache(origin, parser, ROBOTS_UNREACHABLE_TTL_S, unreachable_why=why)
        self.domain_crawl_delays[domain] = self.default_crawl_delay
        return parser

    def _robots_refusal(self, uri: str) -> Dict:
        """The fetch error for a uri robots.txt keeps us from."""
        why = self.robots_unreachable.get(self._robots_origin(uri))
        details = (
            f'robots.txt unreachable ({why}): not crawled (RFC 9309)'
            if why else 'Blocked by robots.txt'
        )
        return {'type': 'robots_txt', 'details': details, 'uri': uri}

    def _robots_origin(self, uri: str) -> str:
        """scheme://host[:port] of a uri: what one robots.txt covers."""
        origin = _origin_of(uri)
        if origin:
            return origin
        try:
            parts = urlsplit(uri)
            host = parts.hostname or self._get_domain(uri)
            if not host:
                return ""
            formatted = _format_host(host)
            port = _safe_port(parts)
            scheme = (parts.scheme or "https").lower()
            if port is not None and not (
                (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
            ):
                return f"{scheme}://{formatted}:{port}"
            return f"{scheme}://{formatted}"
        except ValueError:
            return ""

    async def _can_fetch(self, uri: str) -> bool:
        """Check if URI can be fetched according to robots.txt"""
        origin = self._robots_origin(uri)
        domain = self._get_domain(uri)
        if not origin or not domain or "://" not in origin:
            return False
        scheme, authority = origin.split("://", 1)
        parser = await self._fetch_robots_txt(domain, scheme, authority)

        if parser is None:
            # No robots.txt means we can fetch
            return True

        can_fetch = parser.can_fetch(self.user_agent, uri)
        if not can_fetch:
            logger.warning(f"Blocked by robots.txt: {uri}")

        return can_fetch

    async def _enforce_crawl_delay(self, domain: str):
        """Enforce crawl delay for a domain.

        fast_mode's contract is "ignore crawl-delay" — so short-circuit
        here, NOT just on the robots-200 path. Uses monotonic time and
        reserves the next slot synchronously before sleeping so concurrent
        coros targeting the same domain are serialized politely and immune
        to wall-clock / NTP jumps.
        """
        if self.fast_mode:
            return
        raw_delay = self.domain_crawl_delays.get(domain, self.default_crawl_delay)
        delay = min(max(float(raw_delay), 0.0), MAX_CRAWL_DELAY)
        now_mono = time.monotonic()

        next_allowed = self._domain_next_allowed.get(domain)
        if next_allowed is None and domain in self.domain_last_fetched:
            wall_elapsed = time.time() - self.domain_last_fetched[domain]
            if 0.0 <= wall_elapsed < delay:
                next_allowed = now_mono + (delay - wall_elapsed)

        if next_allowed is None or next_allowed <= now_mono:
            sleep_time = 0.0
            self._domain_next_allowed[domain] = now_mono + delay
        else:
            sleep_time = next_allowed - now_mono
            self._domain_next_allowed[domain] = next_allowed + delay

        if sleep_time > 0:
            logger.info(f"Enforcing crawl delay for {domain}: sleeping {sleep_time:.2f}s")
            await asyncio.sleep(sleep_time)

        self.domain_last_fetched[domain] = time.time()

    async def _inspect_error_for_challenge(self, response: Any) -> str:
        """Inspect bounded 403/503 HTML/text response bodies for a bot challenge."""
        if response.status not in (403, 503):
            return ""
        ct = (_get_header(response.headers, "Content-Type") or "").lower()
        if ct and "html" not in ct and "text" not in ct:
            return ""
        try:
            raw = await _read_bounded(response, BOT_CHALLENGE_MAX_BYTES)
        except Exception:
            return ""
        if not raw:
            return ""
        return bot_challenge(_decode_bytes(raw, response))

    async def check_media_uri(
        self,
        uri: str,
        session: Optional[aiohttp.ClientSession] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Check if a URI points to media content using HEAD request.

        Useful for extensionless URIs where we can't determine media type from path.

        Args:
            uri: URI to check
            session: Optional aiohttp session to reuse

        Returns:
            Dict with 'media_type', 'mime_type', 'content_length' if media, None otherwise
        """
        if not _is_public_uri(uri, self.allow_private_ips):
            return None
        domain = self._get_domain(uri)
        if domain in self.skip_domains:
            return None
        if active_refusal(uri):
            return None

        try:
            if session is None:
                session = await self._get_session()

            current_uri = uri
            for hop in range(MAX_REDIRECTS + 1):
                if hop > 0:
                    if not _is_public_uri(current_uri, self.allow_private_ips):
                        return None
                    hop_domain = self._get_domain(current_uri)
                    if hop_domain in self.skip_domains or active_refusal(current_uri):
                        return None
                    await self._enforce_crawl_delay(hop_domain)

                async with session.head(
                    current_uri,
                    headers={"User-Agent": self.user_agent},
                    timeout=aiohttp.ClientTimeout(total=10),
                    allow_redirects=False,
                ) as response:
                    if response.status in _REDIRECT_STATUSES:
                        location = _get_header(response.headers, "Location")
                        if not location or hop >= MAX_REDIRECTS:
                            return None
                        next_uri = _safe_urljoin(current_uri, location)
                        if not next_uri:
                            return None
                        current_uri = next_uri
                        continue

                    final_uri = str(response.url) if getattr(response, "url", None) else current_uri
                    if response.status != 200:
                        remember_refusal(
                            final_uri,
                            response.status,
                            _get_header(response.headers, "Retry-After"),
                        )
                        return None

                    content_type = (_get_header(response.headers, "Content-Type") or "").lower()
                    mime_type = content_type.split(';')[0].strip()
                    media_type = get_media_type_from_mime(mime_type)

                    if media_type:
                        content_length = _parse_content_length(
                            _get_header(response.headers, "Content-Length")
                        )
                        return {
                            'media_type': media_type,
                            'mime_type': mime_type,
                            'content_length': content_length,
                            'uri': final_uri,
                        }
                    return None
            return None
        except Exception as e:
            logger.debug(f"HEAD check failed for {uri}: {e}")
            return None

    async def resolve_canonical_image(
        self,
        detail_page_uri: str,
        thumbnail_uri: str,
        embedding_title: Optional[str] = None,
        session: Optional[aiohttp.ClientSession] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch a detail page and extract the canonical (full-res) image URI.

        Universal Algorithm - no hardcoded strings, purely structural detection:

        1. REST pattern: If an <img> src matches detail_page_uri minus last path segment
        2. Wrapped links: <a> tags wrapping <img> where href has query params (versioned)
        3. Download links: <a download> pointing to media
        4. Path similarity: <img> src sharing path structure with detail page
        5. og:image fallback

        Title: Prefers embedding_title (from listing page where image was found).
               Falls back to detail page metadata only if embedding_title not provided.

        Args:
            detail_page_uri: URI of the detail page to fetch
            thumbnail_uri: Original thumbnail URI (to avoid returning same URI)
            embedding_title: Title from the page that linked here (preferred)
            session: Optional aiohttp session to reuse

        Returns:
            Dict with 'canonical_uri', 'title', 'description', 'og_image' or None
        """
        if not _is_public_uri(detail_page_uri, self.allow_private_ips):
            return None

        domain = self._get_domain(detail_page_uri)
        if domain in self.skip_domains:
            return None
        if active_refusal(detail_page_uri):
            return None

        try:
            # Check robots.txt
            if not await self._can_fetch(detail_page_uri):
                return None

            # Enforce crawl delay
            await self._enforce_crawl_delay(domain)

            if session is None:
                session = await self._get_session()

            current_uri = detail_page_uri
            for hop in range(MAX_REDIRECTS + 1):
                if hop > 0:
                    if not _is_public_uri(current_uri, self.allow_private_ips):
                        return None
                    hop_domain = self._get_domain(current_uri)
                    if hop_domain in self.skip_domains or active_refusal(current_uri):
                        return None
                    if not await self._can_fetch(current_uri):
                        return None
                    await self._enforce_crawl_delay(hop_domain)

                async with session.get(
                    current_uri,
                    headers={"User-Agent": self.user_agent},
                    timeout=aiohttp.ClientTimeout(total=self.page_timeout),
                    allow_redirects=False,
                ) as response:
                    if response.status in _REDIRECT_STATUSES:
                        location = _get_header(response.headers, "Location")
                        if not location or hop >= MAX_REDIRECTS:
                            return None
                        next_uri = _safe_urljoin(current_uri, location)
                        if not next_uri:
                            return None
                        current_uri = next_uri
                        continue

                    final_uri = str(response.url) if getattr(response, "url", None) else current_uri
                    if response.status != 200:
                        challenge = await self._inspect_error_for_challenge(response)
                        remember_refusal(
                            final_uri,
                            response.status,
                            _get_header(response.headers, "Retry-After"),
                            challenge=challenge,
                        )
                        return None

                    raw = await _read_bounded(response, MAX_HTML_BYTES)
                    if raw is None:
                        return None
                    html = _decode_bytes(raw, response)
                    challenge = bot_challenge(html)
                    if challenge:
                        remember_refusal(final_uri, response.status, challenge=challenge)
                        return None

                    # Parse detail page in thread to not block event loop
                    result = await asyncio.to_thread(
                        parse_detail_page, html, final_uri,
                        thumbnail_uri, embedding_title,
                    )
                    logger.info(f"Resolved canonical image from {final_uri}: {result['canonical_uri']}, title: {result['title'][:50] if result['title'] else 'None'}")
                    return result

            return None
        except Exception as e:
            logger.debug(f"Failed to resolve canonical image from {detail_page_uri}: {e}")
            return None

    def _record_timeout(self, domain: str):
        """Record a timeout for a domain. After MAX_CONSECUTIVE_TIMEOUTS, add to skip list."""
        self.domain_timeout_counts[domain] = self.domain_timeout_counts.get(domain, 0) + 1
        if self.domain_timeout_counts[domain] >= self.MAX_CONSECUTIVE_TIMEOUTS:
            if domain not in self.skip_domains:
                self.skip_domains.add(domain)
                logger.warning(f"Skipping domain {domain} after {self.MAX_CONSECUTIVE_TIMEOUTS} consecutive timeouts")

    def _record_success(self, domain: str):
        """Record a successful fetch, resetting timeout count."""
        self.domain_timeout_counts[domain] = 0

    async def fetch_media(
        self,
        uri: str,
        session: Optional[aiohttp.ClientSession] = None,
        max_size: int = 100 * 1024 * 1024  # 100MB default limit
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch media content and compute MD5 hash.

        Args:
            uri: URI of media to fetch
            session: Optional aiohttp session to reuse
            max_size: Maximum file size in bytes (default 100MB)

        Returns:
            Dict with 'data', 'md5_hash', 'mime_type', 'size', 'uri' or None on failure
        """
        _set_last_fetch_error(None)

        if not _is_public_uri(uri, self.allow_private_ips):
            _set_last_fetch_error({
                'type': 'invalid_uri',
                'details': f'Invalid or non-public URI: {uri}',
                'uri': uri,
            })
            return None

        # Check if domain is in skip list
        domain = self._get_domain(uri)
        if domain in self.skip_domains:
            _set_last_fetch_error({'type': 'skip_domain', 'details': f'Domain {domain} skipped (too many timeouts)', 'uri': uri})
            logger.debug(f"Skipping {uri}: domain {domain} in skip list")
            return None

        # A site that said no is not asked again until it said we could
        refusal = active_refusal(uri)
        if refusal:
            _set_last_fetch_error(refusal)
            return None

        # Check robots.txt
        if not await self._can_fetch(uri):
            _set_last_fetch_error(self._robots_refusal(uri))
            return None

        # Enforce crawl delay
        await self._enforce_crawl_delay(domain)

        current_uri = uri
        current_domain = domain
        try:
            if session is None:
                session = await self._get_session()

            for hop in range(MAX_REDIRECTS + 1):
                if hop > 0:
                    if not _is_public_uri(current_uri, self.allow_private_ips):
                        _set_last_fetch_error({
                            'type': 'invalid_uri',
                            'details': f'Redirect to invalid or non-public URI: {current_uri}',
                            'uri': current_uri,
                        })
                        return None
                    current_domain = self._get_domain(current_uri)
                    if current_domain in self.skip_domains:
                        _set_last_fetch_error({
                            'type': 'skip_domain',
                            'details': f'Domain {current_domain} skipped (too many timeouts)',
                            'uri': current_uri,
                        })
                        return None
                    hop_refusal = active_refusal(current_uri)
                    if hop_refusal:
                        _set_last_fetch_error(hop_refusal)
                        return None
                    if not await self._can_fetch(current_uri):
                        _set_last_fetch_error(self._robots_refusal(current_uri))
                        return None
                    await self._enforce_crawl_delay(current_domain)

                async with session.get(
                    current_uri,
                    headers={"User-Agent": self.user_agent},
                    timeout=aiohttp.ClientTimeout(total=self.media_timeout),
                    allow_redirects=False,
                ) as response:
                    if response.status in _REDIRECT_STATUSES:
                        location = _get_header(response.headers, "Location")
                        if not location:
                            _set_last_fetch_error({
                                'type': 'http_error',
                                'details': f'HTTP {response.status} without Location',
                                'uri': current_uri,
                                'status_code': response.status,
                            })
                            return None
                        if hop >= MAX_REDIRECTS:
                            _set_last_fetch_error({
                                'type': 'too_many_redirects',
                                'details': f'Exceeded {MAX_REDIRECTS} redirects',
                                'uri': current_uri,
                            })
                            return None
                        next_uri = _safe_urljoin(current_uri, location)
                        if not next_uri:
                            _set_last_fetch_error({
                                'type': 'invalid_uri',
                                'details': f'Malformed redirect Location: {location}',
                                'uri': current_uri,
                            })
                            return None
                        current_uri = next_uri
                        continue

                    final_uri = str(response.url) if getattr(response, "url", None) else current_uri
                    if response.status != 200:
                        _set_last_fetch_error({
                            'type': 'http_error',
                            'details': f'HTTP {response.status}',
                            'uri': final_uri,
                            'status_code': response.status,
                        })
                        remember_refusal(
                            final_uri,
                            response.status,
                            _get_header(response.headers, "Retry-After"),
                        )
                        return None

                    # Check content length before downloading
                    declared_len = _parse_content_length(
                        _get_header(response.headers, "Content-Length")
                    )
                    if declared_len is not None and declared_len > max_size:
                        _set_last_fetch_error({
                            'type': 'too_large',
                            'details': f'File too large: {declared_len} bytes',
                            'uri': final_uri,
                        })
                        logger.warning(f"Skipping {final_uri}: file too large ({declared_len} bytes)")
                        return None

                    content_type = (_get_header(response.headers, "Content-Type") or "").lower()
                    mime_type = content_type.split(';')[0].strip()

                    # Stream content with hard byte cap
                    data = await _read_bounded(response, max_size)
                    if data is None:
                        _set_last_fetch_error({
                            'type': 'too_large',
                            'details': f'File too large: exceeds {max_size} bytes',
                            'uri': final_uri,
                        })
                        return None

                    # Compute MD5 hash
                    md5_hash = hashlib.md5(data).hexdigest()

                    # Determine media type
                    media_type = get_media_type_from_mime(mime_type) or get_media_type_from_extension(final_uri)

                    # Success - reset timeout count
                    self._record_success(current_domain)

                    logger.info(f"Fetched media {final_uri}: {len(data)} bytes, MD5: {md5_hash}, type: {media_type}")

                    return {
                        'data': data,
                        'md5_hash': md5_hash,
                        'mime_type': mime_type,
                        'media_type': media_type,
                        'size': len(data),
                        'uri': final_uri,
                    }

            _set_last_fetch_error({
                'type': 'too_many_redirects',
                'details': f'Exceeded {MAX_REDIRECTS} redirects',
                'uri': current_uri,
            })
            return None

        except asyncio.TimeoutError:
            self._record_timeout(current_domain)
            _set_last_fetch_error({'type': 'timeout', 'details': f'Download timeout ({self.media_timeout}s)', 'uri': current_uri})
            logger.error(f"Timeout fetching media {current_uri} ({self.media_timeout}s)")
            return None
        except Exception as e:
            _set_last_fetch_error({'type': 'unknown', 'details': str(e), 'uri': current_uri})
            logger.error(f"Error fetching media {current_uri}: {e}")
            return None

    async def _adapt_cached_links(
        self,
        html: Optional[str],
        links: List,
        base_uri: str,
        extract_links: bool,
        extract_anchor_text: bool,
        is_pdf: bool = False,
    ) -> List:
        """Ensure cached links match the requested (extract_links, extract_anchor_text) shape."""
        if not extract_links:
            return links
        if is_pdf:
            return []
        if not links:
            if html:
                return await asyncio.to_thread(
                    extract_page_links, html, base_uri, extract_anchor_text
                )
            return []
        has_dicts = isinstance(links[0], dict)
        if extract_anchor_text and not has_dicts:
            if html:
                return await asyncio.to_thread(
                    extract_page_links, html, base_uri, True
                )
            return [{"uri": u, "anchor_text": ""} for u in links]
        if not extract_anchor_text and has_dicts:
            return [l["uri"] if isinstance(l, dict) else l for l in links]
        return links

    def _store_page_cache(
        self,
        uri: str,
        html: str,
        links: List,
        has_links: bool,
        has_anchor_text: bool,
        is_pdf: bool,
    ) -> None:
        """Store page in bounded TTL-enforced in-memory cache."""
        now = time.time()
        if len(self.page_cache) >= self.page_cache_max_size and uri not in self.page_cache:
            expired = [k for k, (_, _, ts) in self.page_cache.items() if now - ts > self.cache_ttl]
            for k in expired:
                self.page_cache.pop(k, None)
                self._page_cache_meta.pop(k, None)
            while len(self.page_cache) >= self.page_cache_max_size:
                oldest = next(iter(self.page_cache))
                self.page_cache.pop(oldest, None)
                self._page_cache_meta.pop(oldest, None)
        self.page_cache[uri] = (html, links, now)
        self._page_cache_meta[uri] = (has_links, has_anchor_text, is_pdf)

    def _record_redirect_target(self, requested_uri: str, final_uri: str) -> None:
        """Remember final_uri after redirects so fetch_with_depth can mark it visited."""
        if requested_uri == final_uri:
            return
        if len(self._redirect_targets) >= self.page_cache_max_size:
            self._redirect_targets.pop(next(iter(self._redirect_targets)), None)
        self._redirect_targets[requested_uri] = final_uri

    async def fetch_webpage(
        self,
        uri: str,
        extract_links: bool = False,
        extract_anchor_text: bool = False,
        cache_check_callback = None
    ) -> Tuple[Optional[str], List]:
        """
        Fetch a webpage, respecting robots.txt and crawl delays.
        Uses cache to avoid redundant fetches and delays.

        Args:
            uri: URI to fetch
            extract_links: Whether to extract links from the page
            extract_anchor_text: Whether to extract anchor text with links
            cache_check_callback: Optional async callback to check external cache (e.g., SQLite3)
                                  Should return (html, links) tuple if cached, None otherwise

        Returns:
            If extract_anchor_text=True: Tuple of (html_content, list of dicts with 'uri' and 'anchor_text')
            If extract_anchor_text=False: Tuple of (html_content, list of URIs)
            Returns (None, []) if fetch fails
        """
        _set_last_fetch_error(None)

        # Validate URI scheme, host, port, and public-IP policy
        if not _is_public_uri(uri, self.allow_private_ips):
            logger.error(f"Invalid or non-public URI: {uri}")
            _set_last_fetch_error({
                'type': 'invalid_uri',
                'details': f'Invalid or non-public URI: {uri}',
                'uri': uri,
            })
            return None, []

        # Check external cache first (e.g., SQLite3 via WebCacheManager)
        if cache_check_callback:
            try:
                cached_result = await cache_check_callback(uri)
                if cached_result:
                    html, links = cached_result
                    links = await self._adapt_cached_links(
                        html, links, uri, extract_links, extract_anchor_text
                    )
                    logger.info(f"💾 Using SQLite3 cached page: {uri} (skipping robots.txt + crawl delay)")
                    return html, links
            except Exception as e:
                logger.warning(f"Cache check callback failed for {uri}: {e}")

        # Check in-memory cache (fallback for when no external cache available)
        if uri in self.page_cache:
            html, cached_links, cached_time = self.page_cache[uri]
            if time.time() - cached_time <= self.cache_ttl:
                meta = self._page_cache_meta.get(uri, (bool(cached_links), False, False))
                is_pdf_cached = meta[2]
                adapted = await self._adapt_cached_links(
                    html, cached_links, uri, extract_links, extract_anchor_text,
                    is_pdf=is_pdf_cached,
                )
                logger.info(f"💾 Using in-memory cached page: {uri} (cached {time.time() - cached_time:.0f}s ago, skipping crawl delay)")
                return html, adapted
            self.page_cache.pop(uri, None)
            self._page_cache_meta.pop(uri, None)

        domain = self._get_domain(uri)
        if domain in self.skip_domains:
            _set_last_fetch_error({
                'type': 'skip_domain',
                'details': f'Domain {domain} skipped (too many timeouts)',
                'uri': uri,
            })
            return None, []

        # A site that said no is not asked again until it said we could
        refusal = active_refusal(uri)
        if refusal:
            _set_last_fetch_error(refusal)
            return None, []

        # Check robots.txt
        if not await self._can_fetch(uri):
            _set_last_fetch_error(self._robots_refusal(uri))
            return None, []

        # Enforce crawl delay (only for fresh fetches)
        await self._enforce_crawl_delay(domain)

        # Fetch the page with explicit redirect handling (allow_redirects=False)
        # so every redirect hop re-checks scheme, SSRF/public-IP, skip_domains,
        # active refusals, robots.txt, and crawl delay.
        current_uri = uri
        try:
            session = await self._get_session()
            for hop in range(MAX_REDIRECTS + 1):
                if hop > 0:
                    if not _is_public_uri(current_uri, self.allow_private_ips):
                        _set_last_fetch_error({
                            'type': 'invalid_uri',
                            'details': f'Redirect to invalid or non-public URI: {current_uri}',
                            'uri': current_uri,
                        })
                        return None, []
                    hop_domain = self._get_domain(current_uri)
                    if hop_domain in self.skip_domains:
                        _set_last_fetch_error({
                            'type': 'skip_domain',
                            'details': f'Domain {hop_domain} skipped (too many timeouts)',
                            'uri': current_uri,
                        })
                        return None, []
                    hop_refusal = active_refusal(current_uri)
                    if hop_refusal:
                        _set_last_fetch_error(hop_refusal)
                        return None, []
                    if not await self._can_fetch(current_uri):
                        _set_last_fetch_error(self._robots_refusal(current_uri))
                        return None, []
                    await self._enforce_crawl_delay(hop_domain)

                async with session.get(
                    current_uri,
                    headers={"User-Agent": self.user_agent},
                    timeout=aiohttp.ClientTimeout(total=self.page_timeout),
                    allow_redirects=False,
                ) as response:
                    if response.status in _REDIRECT_STATUSES:
                        location = _get_header(response.headers, "Location")
                        if not location:
                            _set_last_fetch_error({
                                'type': 'http_error',
                                'details': f'HTTP {response.status} without Location',
                                'uri': current_uri,
                                'status_code': response.status,
                            })
                            return None, []
                        if hop >= MAX_REDIRECTS:
                            _set_last_fetch_error({
                                'type': 'too_many_redirects',
                                'details': f'Exceeded {MAX_REDIRECTS} redirects',
                                'uri': current_uri,
                            })
                            return None, []
                        next_uri = _safe_urljoin(current_uri, location)
                        if not next_uri:
                            _set_last_fetch_error({
                                'type': 'invalid_uri',
                                'details': f'Malformed redirect Location: {location}',
                                'uri': current_uri,
                            })
                            return None, []
                        current_uri = next_uri
                        continue

                    final_uri = str(response.url) if getattr(response, "url", None) else current_uri

                    if response.status != 200:
                        challenge = await self._inspect_error_for_challenge(response)
                        if challenge:
                            _set_last_fetch_error({
                                'type': 'bot_challenge',
                                'details': (f'{challenge} bot challenge instead of the page: '
                                            'the site serves it only to a browser that runs '
                                            'its JavaScript'),
                                'uri': final_uri,
                                'status_code': response.status,
                                'challenge': challenge,
                            })
                            logger.warning(f"{challenge} bot challenge (HTTP {response.status}) at {final_uri}")
                            remember_refusal(
                                final_uri,
                                response.status,
                                _get_header(response.headers, "Retry-After"),
                                challenge=challenge,
                            )
                            return None, []

                        _set_last_fetch_error({
                            'type': 'http_error',
                            'details': f'HTTP {response.status}',
                            'uri': final_uri,
                            'status_code': response.status,
                        })
                        logger.warning(f"Failed to fetch {final_uri}: HTTP {response.status}")
                        remember_refusal(
                            final_uri,
                            response.status,
                            _get_header(response.headers, "Retry-After"),
                        )
                        return None, []

                    # Check content type for binary files (PDF, media, archives, executables)
                    content_type = (_get_header(response.headers, "Content-Type") or "").lower()
                    mime_type = content_type.split(';')[0].strip()

                    try:
                        final_path = urlsplit(final_uri).path or ""
                    except ValueError:
                        final_path = ""
                    is_pdf = (
                        mime_type == "application/pdf"
                        or "application/pdf" in content_type
                        or final_path.lower().endswith(".pdf")
                    )

                    # Skip images/video/audio/fonts and obvious binary non-documents
                    # before downloading the body (unless path ends with .pdf).
                    if not is_pdf and (
                        mime_type.startswith(('image/', 'video/', 'audio/', 'font/'))
                        or mime_type in _BINARY_NON_DOCUMENT_MIMES
                    ):
                        _set_last_fetch_error({
                            'type': 'binary_content',
                            'details': f'Content is {mime_type} - requires vision mode for images'
                            if mime_type.startswith(('image/', 'video/', 'audio/'))
                            else f'Content is {mime_type} - binary non-document',
                            'uri': final_uri,
                            'content_type': mime_type,
                        })
                        logger.info(f"Skipping {mime_type} content (not text-extractable): {final_uri}")
                        return None, []

                    if is_pdf:
                        # Handle PDF: stream up to MAX_PDF_BYTES and extract in worker thread
                        pdf_bytes = await _read_bounded(response, MAX_PDF_BYTES)
                        if pdf_bytes is None:
                            _set_last_fetch_error({
                                'type': 'too_large',
                                'details': f'PDF exceeds {MAX_PDF_BYTES} bytes',
                                'uri': final_uri,
                            })
                            return None, []
                        logger.info(f"Fetched PDF {final_uri} ({len(pdf_bytes)} bytes)")
                        pdf_text = await asyncio.wait_for(
                            asyncio.to_thread(extract_text_from_pdf, pdf_bytes),
                            timeout=self.page_timeout,
                        )
                        if pdf_text:
                            pdf_filename = final_path.rsplit('/', 1)[-1] or "PDF Document"
                            safe_title = html_escape(pdf_filename, quote=True)
                            safe_text = html_escape(pdf_text, quote=True)
                            html = f"<html><head><title>{safe_title}</title></head><body><pre>{safe_text}</pre></body></html>"
                            logger.info(f"Extracted {len(pdf_text)} chars of text from PDF")
                        else:
                            _set_last_fetch_error({
                                'type': 'pdf_extraction_failed',
                                'details': 'Could not extract text from PDF',
                                'uri': final_uri,
                            })
                            logger.warning(f"Failed to extract text from PDF: {final_uri}")
                            return None, []
                    else:
                        raw = await _read_bounded(response, MAX_HTML_BYTES)
                        if raw is None:
                            _set_last_fetch_error({
                                'type': 'too_large',
                                'details': f'Page exceeds {MAX_HTML_BYTES} bytes',
                                'uri': final_uri,
                            })
                            return None, []
                        html = _decode_bytes(raw, response)
                        challenge = bot_challenge(html)
                        if challenge:
                            _set_last_fetch_error({
                                'type': 'bot_challenge',
                                'details': (f'{challenge} bot challenge instead of the page: '
                                            'the site serves it only to a browser that runs '
                                            'its JavaScript'),
                                'uri': final_uri,
                                'challenge': challenge,
                            })
                            logger.warning(f"{challenge} bot challenge at {final_uri}")
                            remember_refusal(final_uri, response.status, challenge=challenge)
                            return None, []

                    logger.info(f"Successfully fetched {final_uri} ({len(html)} bytes)")

                    # Extract links if requested (never on synthetic PDF wrappers).
                    # Resolve relative links against final_uri (post-redirect).
                    links: List = []
                    if extract_links and not is_pdf:
                        links = await asyncio.to_thread(
                            extract_page_links, html, final_uri, extract_anchor_text
                        )
                        logger.info(f"Extracted {len(links)} links from {final_uri}")

                    self._record_redirect_target(uri, final_uri)
                    self._store_page_cache(
                        uri, html, links, extract_links, extract_anchor_text, is_pdf
                    )
                    return html, links

            _set_last_fetch_error({
                'type': 'too_many_redirects',
                'details': f'Exceeded {MAX_REDIRECTS} redirects',
                'uri': current_uri,
            })
            return None, []

        except asyncio.TimeoutError:
            _set_last_fetch_error({
                'type': 'timeout',
                'details': f'Connection timeout (>{self.page_timeout} seconds)',
                'uri': current_uri,
            })
            logger.error(f"Timeout fetching {current_uri}")
            return None, []
        except Exception as e:
            error_str = str(e)
            if 'SSL' in error_str or 'certificate' in error_str.lower():
                _set_last_fetch_error({'type': 'ssl', 'details': str(e), 'uri': current_uri})
            elif 'Name or service not known' in error_str or 'DNS' in error_str:
                _set_last_fetch_error({'type': 'dns', 'details': 'DNS resolution failed', 'uri': current_uri})
            else:
                _set_last_fetch_error({'type': 'unknown', 'details': str(e), 'uri': current_uri})
            logger.error(f"Error fetching {current_uri}: {e}")
            return None, []
        finally:
            err = get_last_fetch_error()
            if isinstance(err, dict) and err.get("uri") and err.get("uri") != uri:
                _set_last_fetch_error({**err, "requested_uri": uri})

    def extract_text_content(self, html: str) -> str:
        """
        Extract main text content from HTML using BeautifulSoup.

        Args:
            html: HTML content

        Returns:
            Extracted text
        """
        soup = BeautifulSoup(html, "html.parser")

        # Remove script and style elements
        for script in soup(["script", "style"]):
            script.extract()

        # Block-level elements that should create paragraph breaks
        block_tags = {'p', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
                      'section', 'article', 'header', 'footer', 'main',
                      'li', 'tr', 'blockquote', 'pre', 'br', 'hr'}

        # Insert markers before/after block elements
        for tag in soup.find_all(block_tags):
            tag.insert_before('\n\n')
            tag.insert_after('\n\n')

        # Get text with spaces between inline elements
        text = soup.get_text(separator=' ')

        # Clean up: split on newlines, strip lines, filter empties
        lines = []
        for line in text.split('\n'):
            # Collapse multiple spaces to single space
            cleaned = re.sub(r' +', ' ', line.strip())
            if cleaned:
                lines.append(cleaned)

        # Join with single newlines, then collapse 2+ to paragraph breaks
        text = '\n'.join(lines)
        text = re.sub(r'\n{2,}', '\n\n', text)

        return text

    def extract_title(self, html: str) -> str:
        """Extract title from HTML"""
        soup = BeautifulSoup(html, "html.parser")
        if soup.title and soup.title.string:
            return soup.title.string.strip()
        return "Untitled"

    def _simple_stem(self, word: str) -> str:
        """
        Simple suffix-stripping stemmer for common English suffixes.

        Args:
            word: Word to stem

        Returns:
            Stemmed word
        """
        word = word.lower()
        # Common suffixes in order of longest first so e.g. 'ness' precedes 's'
        suffixes = [
            'ings', 'tion', 'sion', 'ness', 'ment', 'able', 'ible',
            'ing', 'est', 'ed', 'es', 'ly', 'er', 's',
        ]
        for suffix in suffixes:
            if word.endswith(suffix) and len(word) > len(suffix) + 2:  # Keep at least 3 chars in stem
                return word[:-len(suffix)]
        return word

    def _score_link(self, link_uri: str, anchor_text: str, query_keywords: Optional[List[str]] = None, keyword_variations: Optional[List[str]] = None) -> float:
        """
        Score a link based on URI and anchor text keyword matches.
        Uses both exact and stemmed matching with different scoring weights.

        Scoring weights:
        - Exact primary keyword match: 10.0 (URI) / 5.0 (anchor)
        - Stemmed primary keyword match: 7.0 (URI) / 3.5 (anchor) [70% of exact]
        - Exact variation match: 6.0 (URI) / 3.0 (anchor) [60% of exact primary]
        - Stemmed variation match: 4.0 (URI) / 2.0 (anchor) [40% of exact primary]

        Args:
            link_uri: URI of the link
            anchor_text: Anchor text of the link
            query_keywords: Primary keywords to match against (full score)
            keyword_variations: Keyword variations/synonyms (reduced score)

        Returns:
            Float score (higher = more relevant to follow)
        """
        if not query_keywords and not keyword_variations:
            return 0.0

        score = 0.0
        # Match against path + query (skipping scheme/host so "http"/"com" don't match every link)
        try:
            parts = urlsplit(link_uri or "")
            uri_lower = (parts.path + (f"?{parts.query}" if parts.query else "")).lower()
        except ValueError:
            uri_lower = (link_uri or "").lower()
        anchor_lower = (anchor_text or "").lower()

        # Score primary keywords (exact and stemmed matching)
        if query_keywords:
            for keyword in query_keywords:
                if not keyword:
                    continue
                keyword_lower = keyword.strip().lower()
                if not keyword_lower:
                    continue
                keyword_stem = self._simple_stem(keyword_lower)

                # Exact match for keywords in URI path
                if keyword_lower in uri_lower:
                    score += 10.0
                    logger.debug(f"Link URI contains exact primary keyword '{keyword_lower}': {link_uri}")
                # Stemmed match for keywords in URI path (70% of exact)
                elif keyword_stem in uri_lower and keyword_stem != keyword_lower:
                    score += 7.0
                    logger.debug(f"Link URI contains stemmed primary keyword '{keyword_stem}' (from '{keyword_lower}'): {link_uri}")

                # Exact match for keywords in anchor text
                if keyword_lower in anchor_lower:
                    score += 5.0
                    logger.debug(f"Link anchor contains exact primary keyword '{keyword_lower}': {anchor_text}")
                # Stemmed match for keywords in anchor text (70% of exact)
                elif keyword_stem in anchor_lower and keyword_stem != keyword_lower:
                    score += 3.5
                    logger.debug(f"Link anchor contains stemmed primary keyword '{keyword_stem}' (from '{keyword_lower}'): {anchor_text}")

        # Score keyword variations (exact and stemmed matching, reduced weight)
        if keyword_variations:
            for variation in keyword_variations:
                if not variation:
                    continue
                variation_lower = variation.strip().lower()
                if not variation_lower:
                    continue
                variation_stem = self._simple_stem(variation_lower)

                # Exact match for variations in URI path (60% of exact primary)
                if variation_lower in uri_lower:
                    score += 6.0
                    logger.debug(f"Link URI contains exact keyword variation '{variation_lower}': {link_uri}")
                # Stemmed match for variations in URI path (40% of exact primary)
                elif variation_stem in uri_lower and variation_stem != variation_lower:
                    score += 4.0
                    logger.debug(f"Link URI contains stemmed keyword variation '{variation_stem}' (from '{variation_lower}'): {link_uri}")

                # Exact match for variations in anchor text (60% of exact primary)
                if variation_lower in anchor_lower:
                    score += 3.0
                    logger.debug(f"Link anchor contains exact keyword variation '{variation_lower}': {anchor_text}")
                # Stemmed match for variations in anchor text (40% of exact primary)
                elif variation_stem in anchor_lower and variation_stem != variation_lower:
                    score += 2.0
                    logger.debug(f"Link anchor contains stemmed keyword variation '{variation_stem}' (from '{variation_lower}'): {anchor_text}")

        return score

    def _score_page(self, page_data: Dict[str, str], query_keywords: Optional[List[str]] = None) -> float:
        """
        Score a page based on content quality metrics and optional query relevance.
        Higher scores indicate more valuable content.

        Scoring factors:
        - Content length (more content = higher score)
        - Title quality (descriptive titles = higher score)
        - URI quality (cleaner URIs = higher score)
        - Content density (unique words = higher score)
        - Query relevance (if keywords provided, matching content scores higher)

        Args:
            page_data: Dict with 'text', 'title', 'uri' keys
            query_keywords: Optional list of keywords from user's query for relevance scoring

        Returns:
            Float score (0-100+, can exceed 100 with relevance bonus)
        """
        score = 0.0

        # Factor 1: Content length (0-30 points - reduced from 40 to make room for relevance)
        # Award points for substantial content, max at 5000 chars
        page_text = page_data.get('text') or ''
        text_len = len(page_text)
        score += min(30, text_len / 167)  # 5000 chars = 30 points

        # Factor 2: Title quality (0-15 points - reduced from 20)
        # Descriptive titles with meaningful length get higher scores
        title = page_data.get('title') or ''
        if title and title != "Untitled":
            title_len = len(title)
            if 10 <= title_len <= 100:  # Sweet spot for titles
                score += 15
            elif 5 <= title_len < 10 or 100 < title_len <= 150:
                score += 8
            else:
                score += 3

        # Factor 3: URI quality (0-15 points - reduced from 20)
        # Prefer shorter, cleaner URIs over long query-string heavy URIs
        uri = page_data.get('uri') or ''
        if uri:
            # Penalize query strings and fragments
            if '?' in uri:
                score += 3  # Query strings often mean dynamic/less important content
            elif '#' in uri:
                score += 8  # Fragments are slightly better
            else:
                score += 15  # Clean URIs are best

            # Bonus for human-readable paths
            path_parts = uri.split('/')
            if any(len(part) > 3 and part.replace('-', '').replace('_', '').isalnum() for part in path_parts):
                score += 3  # Readable path segments

        # Factor 4: Content density (0-15 points - reduced from 20)
        # Reward pages with substantial, non-repetitive content
        words = []  # Initialize words for use in Factor 5
        if text_len > 0:
            # Check for unique words (simple heuristic for content quality)
            words = page_text.lower().split()
            unique_words = len(set(words))
            if len(words) > 0:
                uniqueness_ratio = unique_words / len(words)
                score += uniqueness_ratio * 15  # Higher uniqueness = better content

        # Factor 5: Query relevance (0-40 points - NEW!)
        # If user's query keywords are provided, boost pages that contain them
        valid_keywords = [
            k.strip().lower() for k in (query_keywords or []) if k and k.strip()
        ]
        if valid_keywords:
            text_lower = page_text.lower()
            title_lower = title.lower()
            try:
                parts = urlsplit(uri)
                uri_lower = (parts.path + (f"?{parts.query}" if parts.query else "")).lower()
            except ValueError:
                uri_lower = uri.lower()

            keyword_matches = 0
            keyword_density = 0.0

            # MOAD-0001 fix: single-pass multi-keyword regex scan O(|text|) instead of O(K * |text|)
            _kw_pat = re.compile("|".join(re.escape(k) for k in sorted(set(valid_keywords), key=len, reverse=True))) if valid_keywords else None
            _text_counts = Counter(_kw_pat.findall(text_lower)) if _kw_pat else Counter()
            _title_counts = Counter(_kw_pat.findall(title_lower)) if _kw_pat else Counter()
            _uri_counts = Counter(_kw_pat.findall(uri_lower)) if _kw_pat else Counter()

            for keyword_lower in valid_keywords:
                # Count occurrences in different sections with different weights
                text_count = _text_counts[keyword_lower]
                title_count = _title_counts[keyword_lower]
                uri_count = _uri_counts[keyword_lower]

                if text_count > 0:
                    keyword_matches += 1
                    keyword_density += text_count

                # Bonus for keywords in title (very relevant)
                if title_count > 0:
                    score += 5 * title_count  # Up to 5 points per title match

                # HIGH BONUS for keywords in URI (strong signal for topic-specific pages)
                if uri_count > 0:
                    score += 15 * uri_count
                    logger.debug(f"URI contains keyword '{keyword_lower}' ({uri_count}x) - boosting score by {15 * uri_count} points")

            # Award points based on what percentage of query keywords matched
            match_ratio = keyword_matches / len(valid_keywords)
            score += match_ratio * 20  # Up to 20 points for matching all keywords

            # Award points for keyword density (how often keywords appear)
            if len(words) > 0 and keyword_density > 0:
                density_score = min(10, (keyword_density / len(words)) * 1000)  # Up to 10 points
                score += density_score

        return score

    async def fetch_feeds(
        self,
        base_uri: str,
        html: str = None,
        max_sitemaps: int = 10,
        feed_uris: List[str] = None,
    ) -> List[FeedItem]:
        """
        Hydra mode: Fetch RSS/Atom/Sitemap feeds.

        Args:
            base_uri: Base URI to discover feeds from
            html: Optional HTML content (if already fetched)
            max_sitemaps: Maximum nested sitemaps to follow
            feed_uris: Optional list of known feed URIs to fetch directly

        Returns:
            List of FeedItems with discovered URIs
        """
        all_items: List[FeedItem] = []
        processed_feeds: Set[str] = set()

        # Use provided feed URIs or discover them
        if feed_uris:
            # Use known feeds directly
            feeds_to_check = list(feed_uris)
            self._last_discovered_feeds = []  # No new discovery
        elif html:
            feeds_to_check = discover_feeds(html, base_uri)
            self._last_discovered_feeds = list(feeds_to_check)  # Track discovered
        else:
            # Try common sitemap locations
            base = _origin_of(base_uri)
            if base:
                feeds_to_check = [
                    base + '/sitemap.xml',
                    base + '/sitemap_index.xml',
                    base + '/feed/',
                    base + '/rss/',
                    base + '/atom.xml',
                ]
            else:
                feeds_to_check = []
            self._last_discovered_feeds = []  # Will track which ones actually work

        # Queue for processing (includes nested sitemaps)
        to_process = list(feeds_to_check)
        sitemap_count = 0

        while to_process and sitemap_count < max_sitemaps:
            feed_uri = to_process.pop(0)
            if feed_uri in processed_feeds:
                continue
            processed_feeds.add(feed_uri)

            if not _is_public_uri(feed_uri, self.allow_private_ips):
                logger.debug(f"Skipping invalid or non-public feed URI: {feed_uri}")
                continue
            feed_domain = self._get_domain(feed_uri)
            if feed_domain in self.skip_domains or active_refusal(feed_uri):
                logger.debug(f"Skipping refused/skipped feed URI: {feed_uri}")
                continue

            # Count every attempted feed/sitemap fetch against max_sitemaps
            sitemap_count += 1

            try:
                session = await self._get_session()
                current_uri = feed_uri
                for hop in range(MAX_REDIRECTS + 1):
                    if hop > 0:
                        if not _is_public_uri(current_uri, self.allow_private_ips):
                            break
                        hop_domain = self._get_domain(current_uri)
                        if hop_domain in self.skip_domains or active_refusal(current_uri):
                            break
                        await self._enforce_crawl_delay(hop_domain)

                    async with session.get(
                        current_uri,
                        headers={'User-Agent': self.user_agent},
                        timeout=aiohttp.ClientTimeout(total=30),
                        allow_redirects=False,
                    ) as response:
                        if response.status in _REDIRECT_STATUSES:
                            location = _get_header(response.headers, "Location")
                            if not location or hop >= MAX_REDIRECTS:
                                break
                            next_uri = _safe_urljoin(current_uri, location)
                            if not next_uri:
                                break
                            current_uri = next_uri
                            continue

                        final_uri = str(response.url) if getattr(response, "url", None) else current_uri
                        if response.status != 200:
                            challenge = await self._inspect_error_for_challenge(response)
                            remember_refusal(
                                final_uri,
                                response.status,
                                _get_header(response.headers, "Retry-After"),
                                challenge=challenge,
                            )
                            logger.debug(f"Feed {final_uri} returned {response.status}")
                            break

                        raw = await _read_bounded(response, MAX_HTML_BYTES)
                        if raw is None:
                            logger.debug(f"Feed {final_uri} exceeds {MAX_HTML_BYTES} bytes")
                            break
                        content = _decode_bytes(raw, response)
                        challenge = bot_challenge(content)
                        if challenge:
                            remember_refusal(final_uri, response.status, challenge=challenge)
                            logger.debug(f"Feed {final_uri} returned {challenge} bot challenge")
                            break

                        # Parse feed
                        items, sub_feeds = parse_feed(content, final_uri)
                        all_items.extend(items)

                        # Add nested sitemaps to queue (validated)
                        for sub_feed in sub_feeds:
                            if sub_feed not in processed_feeds and _is_public_uri(sub_feed, self.allow_private_ips):
                                to_process.append(sub_feed)

                        if items:
                            logger.info(f"Hydra: Found {len(items)} URIs in {final_uri}")
                            # Track working feeds for persistence
                            if not feed_uris and feed_uri not in self._last_discovered_feeds:
                                self._last_discovered_feeds.append(feed_uri)
                        break

            except asyncio.TimeoutError:
                logger.debug(f"Timeout fetching feed: {feed_uri}")
            except Exception as e:
                logger.debug(f"Error fetching feed {feed_uri}: {e}")

        logger.info(f"Hydra mode: Discovered {len(all_items)} URIs from {len(processed_feeds)} feeds")
        return all_items

    # ------------------------------------------------------------------
    # Crawl-walk helpers.
    #
    # Each of these ran TWICE inside fetch_with_depth, once for the
    # target page and once per child page, in two copies that had to be
    # kept in step by hand. They are the same operation either way, so
    # they are the same code either way.
    # ------------------------------------------------------------------

    @staticmethod
    def _dedupe_page_links(links: List) -> List[Tuple[str, str]]:
        """Deduplicate links emitted by a single page by normalized URI so
        repeated anchors on one page cannot inflate seen_count."""
        deduped: Dict[str, str] = {}
        order: List[str] = []
        for link in links:
            raw_uri, anchor_text = normalize_link(link)
            norm_uri = _normalize_crawl_uri(raw_uri)
            if not norm_uri:
                continue
            if norm_uri not in deduped:
                deduped[norm_uri] = anchor_text
                order.append(norm_uri)
            elif not deduped[norm_uri] and anchor_text:
                deduped[norm_uri] = anchor_text
        return [(u, deduped[u]) for u in order]

    def _register_link(self, link_registry: Dict[str, Dict], link,
                       visited: Set[str], base_domain: str,
                       query_keywords: Optional[List[str]],
                       keyword_variations: Optional[List[str]],
                       discovered_at_depth: int = 0) -> Optional[bool]:
        """Record one discovered link, or reinforce one already held.

        A link several pages point at is a stronger signal than one
        seen once, so a repeat sighting ADDS to the score rather than
        replacing it.

        Returns whether the link was same-domain, or None if it was
        already visited and so not registered at all.
        """
        raw_uri, anchor_text = normalize_link(link)
        link_uri = _normalize_crawl_uri(raw_uri)
        if not link_uri or link_uri in visited:
            return None

        link_domain = self._get_domain(link_uri)
        is_same_domain = (link_domain == base_domain)
        scoring = bool(query_keywords or keyword_variations)

        entry = link_registry.get(link_uri)
        if entry is None:
            link_score = self._score_link(
                link_uri, anchor_text, query_keywords,
                keyword_variations) if scoring else 0.0
            link_registry[link_uri] = {
                'anchor_texts': [anchor_text],
                'seen_count': 1,
                'total_link_score': link_score,
                'domain': link_domain,
                'is_same_domain': is_same_domain,
                'discovered_at_depth': discovered_at_depth,
            }
        else:
            entry['anchor_texts'].append(anchor_text)
            entry['seen_count'] += 1
            if discovered_at_depth < entry.get('discovered_at_depth', discovered_at_depth):
                entry['discovered_at_depth'] = discovered_at_depth
            if scoring:
                entry['total_link_score'] += self._score_link(
                    link_uri, anchor_text, query_keywords, keyword_variations)

        return is_same_domain

    @staticmethod
    def _scored_candidates(link_registry: Dict[str, Dict],
                           visited: Set[str] = frozenset(),
                           max_discovered_depth: Optional[int] = None) -> List[Dict]:
        """Registry entries as crawl candidates, best first.

        ALL same-domain links sort before ANY cross-domain one: a crawl
        pointed at a domain should exhaust it before wandering off it.
        Within that, each sighting after the first adds two points.
        """
        candidates = []
        for link_uri, meta in link_registry.items():
            if link_uri in visited:
                continue
            if (
                max_discovered_depth is not None
                and meta.get('discovered_at_depth', 0) > max_discovered_depth
            ):
                continue
            seen_count_boost = (meta['seen_count'] - 1) * 2
            candidates.append({
                'uri': link_uri,
                'anchor_texts': meta['anchor_texts'],
                'seen_count': meta['seen_count'],
                'link_score': meta['total_link_score'],
                'combined_score': meta['total_link_score'] + seen_count_boost,
                'domain': meta['domain'],
                'is_same_domain': meta['is_same_domain'],
            })

        candidates.sort(key=lambda x: (not x['is_same_domain'],
                                       -x['combined_score']))
        return candidates

    @staticmethod
    def _eligible_candidates(candidates: List[Dict], visited: Set[str],
                             pages_so_far: int, max_pages: int,
                             query_keywords: Optional[List[str]],
                             keyword_variations: Optional[List[str]] = None) -> List[Dict]:
        """The candidates that clear the thresholds, claimed as visited.

        A same-domain link needs a positive keyword score once keywords
        are in play. A cross-domain link needs a positive keyword score
        AND CROSS_DOMAIN_SCORE_FLOOR on its boosted score — so repeated
        zero-score links cannot escape off-domain via seen_count alone.

        Each returned candidate is added to ``visited`` immediately:
        the batch below fetches in parallel, so a link has to be claimed
        when it is chosen rather than when it comes back.
        """
        has_keywords = bool(query_keywords or keyword_variations)
        eligible: List[Dict] = []
        for link_data in candidates:
            if max_pages > 0 and pages_so_far + len(eligible) >= max_pages:
                break

            if link_data['is_same_domain']:
                if has_keywords and link_data['link_score'] <= 0:
                    continue
            elif (
                link_data['link_score'] <= 0
                or link_data['combined_score'] < CROSS_DOMAIN_SCORE_FLOOR
            ):
                continue

            link_uri = link_data['uri']
            if link_uri in visited:
                continue

            eligible.append(link_data)
            visited.add(link_uri)

        return eligible

    async def _build_page(self, uri: str, html: str, links: List,
                          depth: int) -> Dict[str, Any]:
        """One fetched page as a result record.

        Title and text extraction run in a thread: both are pure CPU
        over a parsed tree, and blocking the loop here stalls every
        other fetch in the wave.
        """
        def _extract_content():
            return self.extract_title(html), self.extract_text_content(html)

        title, text = await asyncio.to_thread(_extract_content)
        return {
            "uri": uri,
            "title": title,
            "text": text,
            "html": html,   # raw HTML for cache storage (virtual crawling)
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "depth": depth,
            "links_from_page": [l['uri'] if isinstance(l, dict) else l
                                for l in links],
        }

    @staticmethod
    async def _archive_page(page_callback, uri: str, html: str) -> None:
        """Hand raw HTML to the consumer that asked to archive it.

        A consumer's failure costs that page's archive, never the crawl.
        """
        if not (page_callback and html):
            return
        try:
            await page_callback(uri, html)
        except Exception as e:
            logger.warning(f"Page callback failed for {uri}: {e}")

    @staticmethod
    async def _attach_media(page_data: Dict[str, Any], uri: str, html: str,
                            mode: CrawlMode, media_callback) -> int:
        """Extract media onto a page record and notify the consumer.

        Callbacks are gathered rather than awaited one at a time, and
        exceptions are returned rather than raised: one consumer's
        failure must not hold up or sink the rest.
        """
        if mode not in MEDIA_MODES:
            return 0

        media_items = await asyncio.to_thread(
            extract_media_from_html, html, uri, mode)
        page_data["media"] = media_items

        if media_callback:
            await asyncio.gather(*[media_callback(item)
                                   for item in media_items],
                                 return_exceptions=True)
        return len(media_items)

    async def fetch_with_depth(
        self,
        start_uri: str,
        depth: int = 2,
        max_pages: int = 10,
        query_keywords: Optional[List[str]] = None,
        keyword_variations: Optional[List[str]] = None,
        progress_callback = None,
        cache_check_callback = None,
        should_continue_callback = None,  # Deprecated - kept for compatibility
        user_query: Optional[str] = None,  # Deprecated - kept for compatibility
        mode: CrawlMode = CrawlMode.TEXT,
        media_callback = None,  # Callback for discovered media: async fn(media_item: Dict) -> None
        page_callback = None,  # Callback for page HTML: async fn(uri: str, html: str) -> None
        uris_total_callback = None,  # Callback for URI total updates: fn(total: int) -> None
        initial_visited: Optional[Set[str]] = None,  # Pre-visited URIs for resume support
        hydra_uris: Optional[List[str]] = None,  # Priority URIs from feeds/sitemaps (hydra mode)
    ) -> List[Dict[str, str]]:
        """
        Intelligent keyword-driven crawl strategy with domain prioritization.

        Supports multiple crawl modes:
        - TEXT (default): Extract text content only
        - IMAGES: Collect images from pages
        - VIDEOS: Collect videos from pages
        - MEDIA: Collect all media (images + videos + audio)
        - ALL: Uber crawl - text + all media

        Crawl strategy:
        1. Always fetch target URI first (the URI user asked about) and extract ALL links
        2. Register links in link_registry with seen_count (boost for repeated links)
        3. Sort links: ALL same-domain before ANY cross-domain
        4. Crawl high-scoring links automatically up to max_pages
        5. Cross-domain links only crawled if score >= CROSS_DOMAIN_SCORE_FLOOR

        Args:
            start_uri: Starting URI
            depth: How many levels deep to crawl (0 = just this page, 1 = page + links, etc.)
                   Use -1 for unlimited depth (full domain crawl)
            max_pages: Maximum number of pages to fetch (default 10, use -1 for unlimited)
            query_keywords: Optional list of primary keywords from user's query (full scoring weight)
            keyword_variations: Optional list of keyword variations/synonyms (60% scoring weight)
            progress_callback: Optional callback for progress updates
            cache_check_callback: Optional callback for cache checking
            should_continue_callback: DEPRECATED - no longer used
            user_query: DEPRECATED - no longer used
            mode: CrawlMode - what type of content to extract (default: TEXT)
            media_callback: Optional async callback for discovered media items.

        Returns:
            List of dicts with keys: uri, title, text, fetched_at, score, depth, links_from_page
            If mode includes media, each page dict also contains 'media' list
        """
        # Clamp invalid negatives; -1 means unlimited; 0 means fetch nothing.
        if max_pages < -1:
            max_pages = 0
        if max_pages == 0:
            return []
        if depth < -1:
            depth = 0
        if depth == -1:
            depth = UNLIMITED
        if max_pages == -1:
            max_pages = UNLIMITED

        norm_start_uri = _normalize_crawl_uri(start_uri)
        all_pages: List[Dict[str, Any]] = []
        visited = {_normalize_crawl_uri(u) for u in initial_visited} if initial_visited else set()
        base_domain = self._get_domain(norm_start_uri)
        want_anchors = bool(query_keywords or keyword_variations)

        if initial_visited:
            logger.info(f"Resuming with {len(initial_visited)} previously visited pages")

        # {uri: {'anchor_texts', 'seen_count', 'total_link_score',
        #        'domain', 'is_same_domain', 'discovered_at_depth'}}
        link_registry: Dict[str, Dict] = {}

        # Hydra mode: addresses that came out of a feed or sitemap are
        # known-good content, so they enter pre-scored and go first.
        if hydra_uris:
            logger.info(f"Hydra mode: Injecting {len(hydra_uris)} priority URIs from feeds/sitemaps")
            for raw_uri in hydra_uris:
                uri = _normalize_crawl_uri(raw_uri)
                if uri and uri not in visited:
                    domain = self._get_domain(uri)
                    link_registry[uri] = {
                        'anchor_texts': ['[hydra]'],
                        'seen_count': HYDRA_PRIORITY,
                        'total_link_score': float(HYDRA_PRIORITY),
                        'domain': domain,
                        'is_same_domain': (domain == base_domain),
                        'from_hydra': True,
                        'discovered_at_depth': 0,
                    }

        if query_keywords or keyword_variations:
            logger.info(f"Using query-aware scoring with keywords: {query_keywords}, variations: {keyword_variations}")

        logger.info(f"Starting intelligent crawl with depth={depth}, max_pages={max_pages}, primary_domain={base_domain}")

        # PHASE 1: Always fetch target URI first
        logger.info(f"Phase 1: Fetching target URI: {norm_start_uri}")
        html, links = await self.fetch_webpage(
            norm_start_uri,
            extract_links=True,
            extract_anchor_text=want_anchors,
            cache_check_callback=cache_check_callback,
        )

        if html is None:
            logger.error(f"Failed to fetch target URI {norm_start_uri}")
            return []

        if not html:
            # A cache hit that stored no raw HTML: the page still counts,
            # but there is nothing to extract links from.
            logger.warning(f"Got empty HTML for {norm_start_uri} (likely from cache without raw_html), cannot extract links for virtual crawl")

        if looks_like_feed(norm_start_uri, html):
            logger.warning(f"Skipping RSS/XML feed: {norm_start_uri}")
            return []

        target_page = await self._build_page(norm_start_uri, html, links, 0)
        await self._archive_page(page_callback, norm_start_uri, html)
        media_count = await self._attach_media(target_page, norm_start_uri, html,
                                               mode, media_callback)

        target_page["score"] = self._score_page(target_page,
                                                query_keywords=query_keywords)
        all_pages.append(target_page)
        visited.add(norm_start_uri)
        redirected_start = self._redirect_targets.get(norm_start_uri)
        if redirected_start:
            visited.add(_normalize_crawl_uri(redirected_start))

        text = target_page["text"]
        logger.info(f"Crawled target page (depth 0, score {target_page['score']:.1f}): {len(text)} chars, {len(links)} links, {media_count} media extracted")

        if progress_callback:
            await progress_callback(f"📄 **Fetched page 1**\n{target_page['title'][:50]}\n<{norm_start_uri}>\n~{len(text)//4} tokens (estimated)")

        # PHASE 2: Register ALL links from target page (deduped per source page)
        deduped_links = self._dedupe_page_links(links)
        logger.info(f"Phase 2: Registering {len(deduped_links)} unique links from target page")
        same_domain_count = 0
        cross_domain_count = 0
        for link_uri_item, anchor_text_item in deduped_links:
            is_same_domain = self._register_link(
                link_registry,
                {"uri": link_uri_item, "anchor_text": anchor_text_item},
                visited, base_domain, query_keywords, keyword_variations,
                discovered_at_depth=0,
            )
            if is_same_domain is None:
                continue
            if is_same_domain:
                same_domain_count += 1
            else:
                cross_domain_count += 1

        logger.info(f"Registered {len(link_registry)} unique links from target page (same-domain: {same_domain_count}, cross-domain: {cross_domain_count})")
        if uris_total_callback:
            uris_total_callback(len(link_registry) + 1)  # +1 for target page

        # PHASE 3: Decide whether to crawl deeper
        if depth == 0 or (max_pages > 0 and len(all_pages) >= max_pages):
            logger.info(f"Stopping crawl (depth={depth}, pages={len(all_pages)})")
            return self._finalize_results(all_pages)

        # PHASE 4: Crawl links iteratively, one wave per depth level
        max_depth = depth if depth > 0 else UNLIMITED
        for current_depth in range(1, max_depth + 1):
            if max_pages > 0 and len(all_pages) >= max_pages:
                break

            remaining = "unlimited" if max_pages < 0 else str(max_pages - len(all_pages))
            logger.info(f"Phase 4.{current_depth}: Crawling depth-{current_depth} links (max {remaining} more pages)")

            pages_at_this_depth = 0
            while max_pages <= 0 or len(all_pages) < max_pages:
                candidates = self._scored_candidates(
                    link_registry, visited, max_discovered_depth=current_depth - 1
                )
                if not candidates:
                    logger.info(f"No more unvisited links at depth {current_depth}")
                    break

                _log_top_candidates(candidates, current_depth)

                valid_candidates = self._eligible_candidates(
                    candidates, visited, len(all_pages), max_pages,
                    query_keywords, keyword_variations,
                )
                if not valid_candidates:
                    logger.info(f"No valid candidates at depth {current_depth}")
                    break

                # Parallel fetching with a semaphore (fast_mode widens it).
                semaphore = asyncio.Semaphore(self.max_page_workers)
                if self.fast_mode and self.max_page_workers > 1:
                    logger.info(f"Parallel fetch: {len(valid_candidates)} pages with {self.max_page_workers} workers")

                async def fetch_one(link_data, _sem=semaphore):
                    """Fetch a single page under the semaphore."""
                    async with _sem:
                        link_uri = link_data['uri']
                        try:
                            page_html, child_links = await self.fetch_webpage(
                                link_uri,
                                extract_links=True,
                                extract_anchor_text=want_anchors,
                                cache_check_callback=cache_check_callback,
                            )
                            return {'uri': link_uri, 'html': page_html,
                                    'child_links': child_links,
                                    'link_data': link_data, 'error': None}
                        except Exception as e:
                            return {'uri': link_uri, 'html': None,
                                    'child_links': [],
                                    'link_data': link_data, 'error': str(e)}

                # Process each result as it lands rather than waiting for the
                # whole wave: a slow page must not hold up the pages behind it.
                fetch_tasks = [asyncio.create_task(fetch_one(c))
                               for c in valid_candidates]
                logger.info(f"Streaming {len(fetch_tasks)} fetches (processing as each completes)")

                processed_count = 0
                try:
                    for coro in asyncio.as_completed(fetch_tasks):
                        result = await coro
                        if max_pages > 0 and len(all_pages) >= max_pages:
                            logger.info(f"Reached max_pages limit ({max_pages}), stopping")
                            break

                        link_uri = result['uri']
                        page_html = result['html']
                        child_links = result['child_links']
                        processed_count += 1

                        redirected = self._redirect_targets.get(link_uri)
                        if redirected:
                            visited.add(_normalize_crawl_uri(redirected))

                        if page_html is None:
                            reason = f" ({result['error']})" if result['error'] else ""
                            logger.warning(f"Skipping {link_uri} (fetch failed){reason}")
                            continue

                        if looks_like_feed(link_uri, page_html):
                            logger.warning(f"Skipping RSS/XML feed: {link_uri}")
                            continue

                        page_data = await self._build_page(link_uri, page_html,
                                                           child_links, current_depth)
                        await self._archive_page(page_callback, link_uri, page_html)
                        media_count = await self._attach_media(
                            page_data, link_uri, page_html, mode, media_callback)

                        page_data["score"] = self._score_page(
                            page_data, query_keywords=query_keywords)
                        all_pages.append(page_data)
                        pages_at_this_depth += 1

                        logger.info(f"Crawled {link_uri} (depth {current_depth}, score {page_data['score']:.1f}): {len(page_data['text'])} chars, {len(child_links)} links, {media_count} media")

                        if progress_callback:
                            await progress_callback(f"📄 **Fetched page {len(all_pages)}** (depth {current_depth})\n{page_data['title'][:50]}\n<{link_uri}>")

                        # Register newly discovered links for the next wave (deduped per source page).
                        for child_uri, child_anchor in self._dedupe_page_links(child_links):
                            self._register_link(
                                link_registry,
                                {"uri": child_uri, "anchor_text": child_anchor},
                                visited, base_domain, query_keywords,
                                keyword_variations,
                                discovered_at_depth=current_depth,
                            )

                        if uris_total_callback:
                            uris_total_callback(len(link_registry) + 1)
                finally:
                    pending = [t for t in fetch_tasks if not t.done()]
                    for t in pending:
                        t.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)

                logger.info(f"Depth {current_depth} sub-wave complete: processed {processed_count}/{len(fetch_tasks)} results, crawled {pages_at_this_depth} pages so far")

            # Stop when nothing came back at this depth and no eligible
            # unvisited candidates remain anywhere in the registry.
            if pages_at_this_depth == 0:
                remaining_any = self._scored_candidates(link_registry, visited)
                if not self._eligible_candidates(
                    remaining_any, set(visited), len(all_pages), max_pages,
                    query_keywords, keyword_variations,
                ):
                    logger.info("No pages crawled at this depth and no eligible candidates remain - stopping crawl")
                    break

        return self._finalize_results(all_pages)

    def _finalize_results(self, all_pages: List[Dict]) -> List[Dict]:
        """Sort and finalize crawl results"""
        # Sort by depth first (main page first), then by score within each depth
        all_pages.sort(key=lambda p: (p.get("depth", 0), -p["score"]))

        logger.info(f"Crawl complete: fetched {len(all_pages)} pages")
        if len(all_pages) > 1:
            logger.info(f"Score range: {all_pages[-1]['score']:.1f} to {all_pages[0]['score']:.1f}")

        return all_pages

    def select_pages_by_token_budget(
        self,
        pages: list,
        token_budget: int,
        reserve_tokens: int = 1000
    ) -> list:
        """
        Select highest-value pages that fit within token budget using greedy
        knapsack with best-single comparison (2-approximation for 0/1 knapsack).

        Args:
            pages: List of page dicts with 'score', 'tokens', 'uri', 'title', 'text' keys
            token_budget: Maximum tokens available for page content
            reserve_tokens: Tokens to reserve for output and system prompts

        Returns:
            List of selected pages (sorted by score descending) that fit in budget
        """
        if not pages:
            return []

        # Adjust budget for reserved tokens
        effective_budget = max(0, token_budget - reserve_tokens)

        if effective_budget <= 0:
            logger.warning(f"Token budget too low after reserving {reserve_tokens} tokens")
            return []

        # Calculate value/token ratio for each page (efficiency metric)
        pages_with_ratio = []
        for page in pages:
            raw_tokens = page.get('tokens')
            if raw_tokens is None:
                text = page.get('text') or ''
                tokens = max(1, len(text) // 4) if text else 0
            else:
                tokens = raw_tokens
            if tokens < 0:
                continue
            score = page.get('score')
            score = 0.0 if score is None else float(score)
            if tokens == 0:
                ratio = float('inf') if score > 0 else 0.0
            else:
                ratio = score / tokens
            pages_with_ratio.append({
                **page,
                'tokens': tokens,
                'score': score,
                'value_per_token': ratio,
            })

        if not pages_with_ratio:
            return []

        # Greedy algorithm: Sort by value/token ratio (descending)
        pages_with_ratio.sort(key=lambda p: (p['value_per_token'], p['score']), reverse=True)

        # Select pages greedily until budget exhausted
        greedy_selected = []
        total_tokens = 0

        for page in pages_with_ratio:
            page_tokens = page['tokens']
            page_title = page.get('title') or 'Untitled'
            if total_tokens + page_tokens <= effective_budget:
                greedy_selected.append(page)
                total_tokens += page_tokens
                logger.debug(f"Selected page: {page_title} (score={page['score']:.1f}, tokens={page_tokens}, ratio={page['value_per_token']:.3f})")
            else:
                logger.debug(f"Skipped page: {page_title} (would exceed budget: {total_tokens + page_tokens} > {effective_budget})")

        # 2-approximation for 0/1 knapsack: compare greedy total score against
        # the highest-scoring single page that fits within effective_budget.
        fitting = [p for p in pages_with_ratio if p['tokens'] <= effective_budget]
        best_single = max(fitting, key=lambda p: p['score']) if fitting else None
        greedy_score = sum(p['score'] for p in greedy_selected)

        if best_single is not None and best_single['score'] > greedy_score:
            selected = [best_single]
            total_tokens = best_single['tokens']
        else:
            selected = greedy_selected

        # Sort selected pages by score (highest first) for presentation
        selected.sort(key=lambda p: p['score'], reverse=True)

        logger.info(f"Selected {len(selected)}/{len(pages)} pages using {total_tokens}/{effective_budget} tokens (budget utilization: {total_tokens/effective_budget*100:.1f}%)")

        return selected


if __name__ == "__main__":
    # Test the async web fetcher
    async def test():
        logging.basicConfig(level=logging.INFO)

        fetcher = AsyncWebFetcher()

        # Test single page fetch
        print("Testing single page fetch...")
        results = await fetcher.fetch_with_depth("https://example.com", depth=0)

        if results:
            print(f"\nFetched: {results[0]['title']}")
            print(f"Content length: {len(results[0]['text'])} chars")
            print(f"Preview: {results[0]['text'][:200]}...")
        else:
            print("Failed to fetch")

    asyncio.run(test())
