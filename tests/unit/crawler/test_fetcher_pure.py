"""Hermetic tests for the fetcher's pure surface.

Everything here is string-in / value-out: feed parsing, feed discovery,
robots.txt explanation, link normalisation, link scoring, and the
token-budget knapsack. No sockets, no aiohttp, no event loop.

That surface was almost entirely unmeasured — the feed parsers, feed
discovery and the robots analyser all sat at 0% while being pure
functions with no reason to be. A crawler's feed and robots handling
decides what it will and will not fetch, so a silent failure there is
not a crash, it is a crawl that quietly does less than it reports.

This file is SHARED VERBATIM across arborist,
agents.ai.unturf.com, crawler.unturf.com and neopig, like the fetcher it
tests. The import path is the one thing that cannot be shared, so it
lives in each repo's conftest.py, bound to the name
``shared_web_fetcher``. `make ship-delta` (in crawler.unturf.com) fails
on any drift.
"""

from __future__ import annotations

import pytest


pytest.importorskip("shared_web_fetcher")

import shared_web_fetcher as mod  # noqa: E402
from shared_web_fetcher import (  # noqa: E402
    AsyncWebFetcher,
    analyze_robots_txt_blocking,
    discover_feeds,
    normalize_link,
    parse_atom,
    parse_feed,
    parse_rss,
    strip_uri_fragment,
)

BASE = "https://example.com/"


def _loc(item):
    """The located address of a media item, page or feed entry."""
    if isinstance(item, dict):
        return item.get("uri")
    return getattr(item, "uri", None)


# --------------------------------------------------------------------
# parse_rss
# --------------------------------------------------------------------


RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>One</title><link>https://example.com/1</link>
      <pubDate>Mon, 01 Jan 2026 00:00:00 GMT</pubDate></item>
<item><title>Two</title><link>/two</link></item>
</channel></rss>"""


def test_rss_items_are_extracted():
    items = parse_rss(RSS, BASE)
    assert [_loc(i) for i in items] == ["https://example.com/1",
                                        "https://example.com/two"]


def test_rss_titles_are_carried():
    assert [i.title for i in parse_rss(RSS, BASE)] == ["One", "Two"]


def test_an_rss_publication_date_is_carried():
    assert parse_rss(RSS, BASE)[0].published.startswith("Mon, 01 Jan 2026")


def test_an_rss_item_without_a_date_is_still_returned():
    """A feed that omits pubDate is common and not a reason to drop the
    entry."""
    assert parse_rss(RSS, BASE)[1].published is None


def test_a_relative_rss_link_resolves_against_the_base():
    assert _loc(parse_rss(RSS, BASE)[1]) == "https://example.com/two"


def test_an_rss_item_with_no_link_is_skipped():
    """Nothing to fetch, so nothing to queue."""
    xml = ("<rss><channel><item><title>No link</title></item>"
           "<item><link>/ok</link></item></channel></rss>")
    assert len(parse_rss(xml, BASE)) == 1


def test_a_malformed_rss_yields_nothing_rather_than_raising():
    """One broken feed must not end a crawl."""
    assert parse_rss("<not xml", BASE) == []


def test_an_empty_rss_channel_yields_nothing():
    assert parse_rss("<rss><channel></channel></rss>", BASE) == []


# --------------------------------------------------------------------
# parse_atom
# --------------------------------------------------------------------


ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Alpha</title><link href="https://example.com/a"/>
       <published>2026-01-01T00:00:00Z</published>
       <updated>2026-02-01T00:00:00Z</updated></entry>
<entry><title>Beta</title><link href="/b"/></entry>
</feed>"""


def test_atom_entries_are_extracted():
    items = parse_atom(ATOM, BASE)
    assert [_loc(i) for i in items] == ["https://example.com/a",
                                        "https://example.com/b"]


def test_an_atom_link_is_read_from_its_href():
    """Atom puts the address in an attribute, not in element text —
    the opposite of RSS."""
    assert _loc(parse_atom(ATOM, BASE)[0]) == "https://example.com/a"


def test_atom_published_and_updated_are_distinct_fields():
    e = parse_atom(ATOM, BASE)[0]
    assert e.published.startswith("2026-01-01")
    assert e.updated.startswith("2026-02-01")


def test_an_atom_link_falls_back_to_element_text():
    """Some feeds write <link>https://…</link> instead of an href."""
    xml = ("<feed xmlns='http://www.w3.org/2005/Atom'><entry>"
           "<link>https://example.com/text-form</link></entry></feed>")
    assert _loc(parse_atom(xml, BASE)[0]) == "https://example.com/text-form"


def test_an_atom_entry_with_no_link_is_skipped():
    xml = ("<feed xmlns='http://www.w3.org/2005/Atom'>"
           "<entry><title>No link</title></entry></feed>")
    assert parse_atom(xml, BASE) == []


def test_a_malformed_atom_yields_nothing_rather_than_raising():
    assert parse_atom("<not xml", BASE) == []


# --------------------------------------------------------------------
# parse_feed — the dispatcher
# --------------------------------------------------------------------


def test_parse_feed_reads_an_rss_document():
    items, subs = parse_feed(RSS, BASE)
    assert len(items) == 2 and subs == []


def test_parse_feed_reads_an_atom_document():
    items, subs = parse_feed(ATOM, BASE)
    assert len(items) == 2 and subs == []


def test_parse_feed_reads_a_sitemap():
    """The one branch that can return sub-feeds — a sitemap index
    points at further sitemaps."""
    xml = ("<sitemapindex xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
           "<sitemap><loc>https://example.com/s1.xml</loc></sitemap>"
           "</sitemapindex>")
    items, subs = parse_feed(xml, BASE)
    assert subs == ["https://example.com/s1.xml"]


def test_parse_feed_on_unrecognised_content_yields_nothing():
    """Always a 2-tuple, on every branch. The caller unpacks it
    directly, so a bare list on one path would raise there rather than
    here."""
    items, subs = parse_feed("<html><body>not a feed</body></html>", BASE)
    assert items == [] and subs == []


def test_parse_feed_detects_the_type_from_the_content_not_the_uri():
    """A feed served from a path with no useful extension still has to
    parse."""
    items, _ = parse_feed(RSS, "https://example.com/opaque-endpoint")
    assert len(items) == 2


# --------------------------------------------------------------------
# discover_feeds
# --------------------------------------------------------------------


def test_an_rss_alternate_link_is_discovered():
    html = ('<link rel="alternate" type="application/rss+xml" '
            'href="/feed.xml">')
    assert "https://example.com/feed.xml" in discover_feeds(html, BASE)


def test_an_atom_alternate_link_is_discovered():
    html = ('<link rel="alternate" type="application/atom+xml" '
            'href="/atom.xml">')
    assert "https://example.com/atom.xml" in discover_feeds(html, BASE)


def test_an_alternate_link_of_another_type_is_not_a_feed():
    """rel=alternate also carries translations and print stylesheets;
    queueing those as feeds wastes fetches on documents that parse to
    nothing."""
    html = ('<link rel="alternate" type="text/html" hreflang="fr" '
            'href="/fr/">')
    assert "https://example.com/fr/" not in discover_feeds(html, BASE)


def test_a_declared_sitemap_link_is_discovered():
    html = '<link rel="sitemap" href="/custom-sitemap.xml">'
    assert "https://example.com/custom-sitemap.xml" in discover_feeds(html, BASE)


def test_the_common_sitemap_locations_are_probed():
    """A site that declares nothing still usually has /sitemap.xml, and
    guessing it is free relative to crawling blind."""
    feeds = discover_feeds("<html></html>", BASE)
    assert any(f.endswith("/sitemap.xml") for f in feeds)


def test_discovery_survives_html_with_no_head():
    assert isinstance(discover_feeds("plain text", BASE), list)


def test_discovered_feeds_are_absolute():
    feeds = discover_feeds('<link rel="alternate" type="application/rss+xml" '
                           'href="feed.xml">', BASE)
    assert all(f.startswith("http") for f in feeds)


# --------------------------------------------------------------------
# analyze_robots_txt_blocking
# --------------------------------------------------------------------


def test_a_blocking_rule_is_named():
    """The point of this function: say WHICH rule stopped the fetch, so
    an operator can tell a deliberate exclusion from a mistake."""
    robots = "User-agent: *\nDisallow: /private/\n"
    out = analyze_robots_txt_blocking(robots, "https://example.com/private/x")
    assert "/private/" in out


def test_a_wildcard_agent_rule_applies_to_us():
    robots = "User-agent: *\nDisallow: /no/\n"
    out = analyze_robots_txt_blocking(robots, "https://example.com/no/page")
    assert out


def test_a_rule_for_another_agent_is_reported_differently():
    """A Disallow aimed at some other crawler did not block us, and
    saying it did would send someone chasing the wrong line."""
    robots = "User-agent: BadBot\nDisallow: /private/\n"
    ours = analyze_robots_txt_blocking(
        "User-agent: *\nDisallow: /private/\n",
        "https://example.com/private/x")
    theirs = analyze_robots_txt_blocking(
        robots, "https://example.com/private/x")
    assert ours != theirs


def test_comments_and_blank_lines_are_ignored():
    robots = "# a comment\n\nUser-agent: *\nDisallow: /x/\n\n"
    assert analyze_robots_txt_blocking(robots, "https://example.com/x/y")


def test_an_empty_robots_txt_still_returns_an_explanation():
    """Never None — the caller renders this straight into an operator
    message."""
    assert isinstance(
        analyze_robots_txt_blocking("", "https://example.com/x"), str)


def test_a_uri_with_no_path_is_treated_as_root():
    assert isinstance(
        analyze_robots_txt_blocking("User-agent: *\nDisallow: /\n",
                                    "https://example.com"), str)


# --------------------------------------------------------------------
# strip_uri_fragment / normalize_link
# --------------------------------------------------------------------


def test_a_fragment_is_stripped():
    """Two links differing only by #anchor are the same fetch; keeping
    the fragment would crawl the same page once per heading."""
    assert strip_uri_fragment("https://example.com/p#section") == (
        "https://example.com/p")


def test_a_query_survives_fragment_stripping():
    assert strip_uri_fragment("https://example.com/p?a=1#x") == (
        "https://example.com/p?a=1")


def test_a_uri_without_a_fragment_is_unchanged():
    assert strip_uri_fragment("https://example.com/p") == (
        "https://example.com/p")


def test_an_empty_uri_is_returned_as_is():
    assert strip_uri_fragment("") == ""


def test_a_dict_link_yields_its_address_and_anchor():
    uri, anchor = normalize_link({"uri": "https://example.com/p#f",
                                  "url": "https://example.com/p#f",
                                  "anchor_text": "Click me"})
    assert uri == "https://example.com/p"
    assert anchor == "Click me"


def test_a_bare_string_link_yields_an_empty_anchor():
    uri, anchor = normalize_link("https://example.com/p#f")
    assert uri == "https://example.com/p"
    assert anchor == ""


def test_a_dict_link_without_an_anchor_yields_empty():
    uri, anchor = normalize_link({"uri": "https://example.com/p",
                                  "url": "https://example.com/p"})
    assert anchor == ""


# --------------------------------------------------------------------
# _score_link
# --------------------------------------------------------------------


@pytest.fixture()
def fetcher():
    return AsyncWebFetcher()


def test_no_keywords_scores_zero(fetcher):
    """Nothing to be relevant TO, so every link ranks alike and the
    caller falls back to document order."""
    assert fetcher._score_link("https://example.com/x", "anything") == 0.0


def test_a_keyword_in_the_uri_scores(fetcher):
    assert fetcher._score_link(
        "https://example.com/merkle-proofs", "", ["merkle"]) > 0


def test_a_keyword_in_the_anchor_scores(fetcher):
    assert fetcher._score_link(
        "https://example.com/x", "about merkle trees", ["merkle"]) > 0


def test_a_uri_match_outweighs_an_anchor_match(fetcher):
    """The address is the site's own classification of the page; anchor
    text is whatever one author happened to write."""
    in_uri = fetcher._score_link("https://example.com/merkle", "", ["merkle"])
    in_anchor = fetcher._score_link("https://example.com/x", "merkle",
                                    ["merkle"])
    assert in_uri > in_anchor


def test_a_primary_keyword_outweighs_a_variation(fetcher):
    """Variations are synonyms the caller supplied, not what was asked
    for."""
    primary = fetcher._score_link("https://example.com/merkle", "",
                                  ["merkle"], [])
    variation = fetcher._score_link("https://example.com/merkle", "",
                                    [], ["merkle"])
    assert primary > variation


def test_matching_is_case_insensitive(fetcher):
    assert fetcher._score_link("https://example.com/MERKLE", "",
                               ["merkle"]) > 0


def test_an_unrelated_link_scores_zero(fetcher):
    assert fetcher._score_link("https://example.com/gardening", "roses",
                               ["merkle"]) == 0.0


def test_more_matching_keywords_score_higher(fetcher):
    one = fetcher._score_link("https://example.com/merkle", "", ["merkle"])
    two = fetcher._score_link("https://example.com/merkle-proof", "",
                              ["merkle", "proof"])
    assert two > one


# --------------------------------------------------------------------
# select_pages_by_token_budget
# --------------------------------------------------------------------


def _page(score, tokens, uri="https://example.com/p"):
    return {"score": score, "tokens": tokens, "uri": uri, "url": uri,
            "title": "T", "text": "x"}


def test_no_pages_select_nothing(fetcher):
    assert fetcher.select_pages_by_token_budget([], 10_000) == []


def test_pages_are_selected_highest_score_first(fetcher):
    pages = [_page(1.0, 100, "a"), _page(9.0, 100, "b")]
    out = fetcher.select_pages_by_token_budget(pages, 10_000, reserve_tokens=0)
    assert _loc(out[0]) == "b"


def test_selection_stops_at_the_budget(fetcher):
    pages = [_page(9.0, 600), _page(8.0, 600), _page(7.0, 600)]
    out = fetcher.select_pages_by_token_budget(pages, 1500, reserve_tokens=0)
    assert sum(p["tokens"] for p in out) <= 1500


def test_the_reserve_is_taken_off_the_budget(fetcher):
    """Tokens held back for the system prompt and the answer. Spending
    them on context is how a request overruns its window."""
    pages = [_page(9.0, 900)]
    assert fetcher.select_pages_by_token_budget(
        pages, 1000, reserve_tokens=500) == []


def test_a_budget_smaller_than_the_reserve_selects_nothing(fetcher):
    assert fetcher.select_pages_by_token_budget(
        [_page(9.0, 10)], 100, reserve_tokens=1000) == []


def test_a_page_that_does_not_fit_does_not_block_a_smaller_one(fetcher):
    """Greedy by score, but a giant page must not starve the rest of the
    budget."""
    pages = [_page(9.0, 5000, "big"), _page(8.0, 100, "small")]
    out = fetcher.select_pages_by_token_budget(pages, 1000, reserve_tokens=0)
    assert [_loc(p) for p in out] == ["small"]


# --------------------------------------------------------------------
# PDF text extraction
#
# pypdf does the parsing; what is ours is the page loop, the join, and
# refusing to return an empty string as if it were text. A fake reader
# isolates exactly that.
# --------------------------------------------------------------------


class _FakePage:
    def __init__(self, text):
        self._text = text

    def extract_text(self):
        if isinstance(self._text, BaseException):
            raise self._text
        return self._text


class _FakeReader:
    def __init__(self, *pages):
        self.pages = [_FakePage(p) for p in pages]


def _reader(*pages):
    return lambda stream: _FakeReader(*pages)


def test_pdf_text_is_extracted(monkeypatch):
    monkeypatch.setattr(mod, "PDF_SUPPORT", True)
    monkeypatch.setattr(mod, "PdfReader", _reader("Some prose."))
    assert mod.extract_text_from_pdf(b"%PDF-1.4") == "Some prose."


def test_pages_are_joined_with_a_blank_line(monkeypatch):
    """The break has to survive: chunkers downstream split on it, and a
    page boundary is a real boundary in the source."""
    monkeypatch.setattr(mod, "PDF_SUPPORT", True)
    monkeypatch.setattr(mod, "PdfReader", _reader("One.", "Two."))
    assert mod.extract_text_from_pdf(b"%PDF") == "One.\n\nTwo."


def test_an_empty_page_is_skipped(monkeypatch):
    """A scanned page with no text layer yields '' — joining it would
    fabricate a blank page break that is not in the document."""
    monkeypatch.setattr(mod, "PDF_SUPPORT", True)
    monkeypatch.setattr(mod, "PdfReader", _reader("One.", "", "Three."))
    assert mod.extract_text_from_pdf(b"%PDF") == "One.\n\nThree."


def test_a_pdf_with_no_text_at_all_yields_nothing(monkeypatch):
    """None, not "" — the caller branches on it to decide the PDF was
    unextractable rather than empty."""
    monkeypatch.setattr(mod, "PDF_SUPPORT", True)
    monkeypatch.setattr(mod, "PdfReader", _reader("", ""))
    assert mod.extract_text_from_pdf(b"%PDF") is None


def test_a_pdf_with_no_pages_yields_nothing(monkeypatch):
    monkeypatch.setattr(mod, "PDF_SUPPORT", True)
    monkeypatch.setattr(mod, "PdfReader", _reader())
    assert mod.extract_text_from_pdf(b"%PDF") is None


def test_unparseable_bytes_yield_nothing_rather_than_raising(monkeypatch):
    """One corrupt PDF in a crawl must cost that page, not the run."""
    def _boom(stream):
        raise ValueError("not a PDF")

    monkeypatch.setattr(mod, "PDF_SUPPORT", True)
    monkeypatch.setattr(mod, "PdfReader", _boom)
    assert mod.extract_text_from_pdf(b"garbage") is None


def test_a_page_that_raises_mid_document_yields_nothing(monkeypatch):
    monkeypatch.setattr(mod, "PDF_SUPPORT", True)
    monkeypatch.setattr(mod, "PdfReader",
                        _reader("One.", RuntimeError("bad page")))
    assert mod.extract_text_from_pdf(b"%PDF") is None


def test_without_pypdf_installed_extraction_yields_nothing(monkeypatch):
    """The dependency is optional, so its absence is a degraded crawl,
    not an import error at startup."""
    monkeypatch.setattr(mod, "PDF_SUPPORT", False)
    assert mod.extract_text_from_pdf(b"%PDF") is None


# --------------------------------------------------------------------
# Bot challenges: a 200 that is a puzzle, not the page
# --------------------------------------------------------------------

# Trimmed from what wiki.dominionstrategy.com served our user agent on
# 2026-11-20 (HTTP 200, 7,297 bytes), down to the markup that marks it.
ANUBIS_PAGE = (
    '<!doctype html><html><head><title>Making sure you&#39;re not a bot!</title>'
    '<script id="anubis_version" type="application/json">"v1.28.2"</script>'
    '<script id="anubis_challenge" type="application/json">{"rules":{}}</script>'
    '</head><body><main id="anubis-main"><h1>Making sure you&#39;re not a bot!</h1>'
    '<p>Protected by Anubis From Techaro.</p></main></body></html>'
)


@pytest.mark.parametrize("vendor, html", [
    ("Anubis", ANUBIS_PAGE),
    ("Cloudflare", '<html><head><title>Just a moment...</title></head></html>'),
    ("Cloudflare", '<script>(function(){window._cf_chl_opt={cvId:"3"};})();</script>'),
    ("DDoS-Guard", '<html><head><title>DDoS-Guard</title></head></html>'),
    ("Vercel", '<html><head><title>Vercel Security Checkpoint</title></head></html>'),
    ("Sucuri", '<title>Sucuri WebSite Firewall - Access Denied</title>'),
    ("DataDome", '<script src="https://ct.captcha-delivery.com/c.js"></script>'),
    ("PerimeterX", '<div id="px-captcha"></div>'),
])
def test_a_challenge_page_names_its_vendor(vendor, html):
    assert mod.bot_challenge(html) == vendor


def test_a_real_page_is_no_challenge():
    assert mod.bot_challenge("<html><head><title>Removed cards</title></head>"
                             "<body><p>Woodcutter was removed.</p></body></html>") == ""
    assert mod.bot_challenge("") == "" and mod.bot_challenge(None) == ""


def test_a_page_quoting_a_challenge_is_no_challenge():
    """An article about Anubis carries its markup escaped, and only a
    real challenge carries the attribute with its literal quotes."""
    article = ('<html><body><p>Anubis pages hold a script with '
               '<code>id=&quot;anubis_challenge&quot;</code> and the title '
               '&lt;title&gt;Just a moment...&lt;/title&gt;.</p></body></html>')
    assert mod.bot_challenge(article) == ""


def test_a_large_page_is_never_read_as_a_challenge():
    big = ANUBIS_PAGE + "<p>" + "x" * mod.BOT_CHALLENGE_MAX_BYTES + "</p>"
    assert mod.bot_challenge(big) == ""


# --------------------------------------------------------------------
# Hardening regressions: IP validation, URI parsing, feeds, PDF,
# bot-challenge false positives, scoring, and knapsack
# --------------------------------------------------------------------


@pytest.mark.parametrize("addr,expected", [
    ("93.184.216.34", True),
    ("2606:2800:220:1:248:1893:25c8:1946", True),
    ("::ffff:8.8.8.8", True),
    ("127.0.0.1", False),
    ("10.0.0.1", False),
    ("172.16.0.1", False),
    ("192.168.1.1", False),
    ("169.254.169.254", False),
    ("0.0.0.0", False),
    ("224.0.0.1", False),
    ("::1", False),
    ("fe80::1", False),
    ("fc00::1", False),
    ("::ffff:127.0.0.1", False),
    ("::ffff:169.254.169.254", False),
    ("64:ff9b::7f00:1", False),
    ("64:ff9b:1::1", False),
    ("not-an-ip", False),
])
def test_is_public_ip_classifies_addresses(addr, expected):
    assert mod.is_public_ip(addr) is expected


def test_bot_challenge_ignores_prose_mentions_outside_script_or_iframe():
    prose_cf = "<html><body><p>Cloudflare sets window._cf_chl_opt in JS.</p></body></html>"
    prose_dd = "<html><body><p>DataDome uses //ct.captcha-delivery.com/ scripts.</p></body></html>"
    assert mod.bot_challenge(prose_cf) == ""
    assert mod.bot_challenge(prose_dd) == ""


def test_retry_after_handles_unicode_digits_and_naive_dates():
    assert mod._retry_after_s("²", now=0.0) is None
    assert mod._retry_after_s("120", now=0.0) == 120.0
    # HTTP date without explicit tz offset is treated as UTC
    val = mod._retry_after_s("Thu, 01 Jan 1970 00:02:00", now=0.0)
    assert val == pytest.approx(120.0)


def test_refusals_canonicalize_uri_keys_and_ignore_empty_hosts():
    mod.clear_refusals()
    try:
        mod.remember_refusal("https://EXAMPLE.COM:443/secret#frag", 403, now=0.0)
        assert mod.active_refusal("https://example.com/secret", now=1.0) is not None
        # Empty host must never create a global "host:" key
        mod.remember_refusal("not-a-uri", 429, now=0.0)
        assert mod.active_refusal("another-bare", now=1.0) is None
    finally:
        mod.clear_refusals()


def test_strip_uri_fragment_handles_ipv6_uppercase_and_relative():
    assert strip_uri_fragment("https://EXAMPLE.COM/p#x") == "https://example.com/p"
    assert strip_uri_fragment("http://[2001:db8::1]:8080/a#b") == "http://[2001:db8::1]:8080/a"
    assert strip_uri_fragment("relative/path#frag") == "relative/path"
    assert strip_uri_fragment("http://[::1#frag") == "http://[::1"


def test_parse_sitemap_bad_priority_empty_loc_and_sub_sitemap_schemes():
    xml = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<url><loc>   </loc></url>'
        '<url><loc>https://example.com/ok</loc><priority>invalid</priority></url>'
        '</urlset>'
    )
    items, _ = mod.parse_sitemap(xml, BASE)
    assert len(items) == 1
    assert _loc(items[0]) == "https://example.com/ok"
    assert items[0].priority == 0.5

    idx = (
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<sitemap><loc>/sub.xml</loc></sitemap>'
        '<sitemap><loc>file:///etc/passwd</loc></sitemap>'
        '</sitemapindex>'
    )
    _, subs = mod.parse_sitemap(idx, BASE)
    assert subs == ["https://example.com/sub.xml"]


def test_parse_feed_detects_rss_before_feed_and_past_1000_bytes():
    padded_rss = (
        "<?xml version='1.0'?>" + ("<!-- " + "x" * 1200 + " -->")
        + "<rss version='2.0'><channel><feedburner:info/>"
        + "<item><link>https://example.com/post</link></item>"
        + "</channel></rss>"
    )
    items, subs = parse_feed(padded_rss, BASE)
    assert [_loc(i) for i in items] == ["https://example.com/post"]
    assert subs == []


def test_parse_atom_prefers_alternate_link():
    xml = (
        "<feed xmlns='http://www.w3.org/2005/Atom'><entry>"
        "<link rel='self' href='https://example.com/self'/>"
        "<link rel='alternate' href='https://example.com/article'/>"
        "</entry></feed>"
    )
    assert [_loc(i) for i in parse_atom(xml, BASE)] == ["https://example.com/article"]


def test_discover_feeds_handles_uppercase_rel_port_and_invalid_base():
    html = '<link rel="ALTERNATE" type="APPLICATION/RSS+XML" href="/rss.xml">'
    found = discover_feeds(html, "https://example.com:8443/blog")
    assert "https://example.com:8443/rss.xml" in found
    assert "https://example.com:8443/sitemap.xml" in found
    assert discover_feeds("", "not-a-uri") == []


def test_encrypted_pdf_handles_empty_and_locked_passwords(monkeypatch):
    class _EncryptedReader(_FakeReader):
        def __init__(self, decrypt_result, *pages):
            super().__init__(*pages)
            self.is_encrypted = True
            self._decrypt_result = decrypt_result

        def decrypt(self, password):
            return self._decrypt_result

    monkeypatch.setattr(mod, "PDF_SUPPORT", True)
    monkeypatch.setattr(mod, "PdfReader", lambda s: _EncryptedReader(1, "Unlocked."))
    assert mod.extract_text_from_pdf(b"%PDF") == "Unlocked."

    monkeypatch.setattr(mod, "PdfReader", lambda s: _EncryptedReader(0, "Locked."))
    assert mod.extract_text_from_pdf(b"%PDF") is None


def test_stemmer_and_scoring_regressions(fetcher):
    assert fetcher._simple_stem("darkness") == "dark"
    # Empty/whitespace keywords must not match everything
    assert fetcher._score_link("https://example.com/about", "About", ["", "   "]) == 0.0
    # Scheme/host words like "https" or "example" must not match path/query scoring
    assert fetcher._score_link("https://example.com/about", "About", ["https", "example"]) == 0.0


def test_knapsack_handles_missing_fields_zero_tokens_and_best_single(fetcher):
    # Missing title/score and tokens=None/0 must not crash
    pages = [
        {"uri": "a", "tokens": None, "text": "hello world " * 20, "score": 5.0},
        {"uri": "b", "tokens": 0, "score": 1.0},
        {"uri": "c", "tokens": 50},
    ]
    out = fetcher.select_pages_by_token_budget(pages, 1000, reserve_tokens=0)
    assert len(out) == 3

    # 2-approximation: high-value single page beats tiny high-ratio crumb
    knapsack_pages = [
        _page(2.0, 1, "crumb"),
        _page(100.0, 100, "gold"),
    ]
    best = fetcher.select_pages_by_token_budget(knapsack_pages, 100, reserve_tokens=0)
    assert [_loc(p) for p in best] == ["gold"]
