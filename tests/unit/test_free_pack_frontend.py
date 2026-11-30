"""Frontend unit tests for the Free Utility Pack:
- verify.js (`verifyTranscriptObject` on valid, tampered & unchained transcripts)
- palette.js (keyboard filtering, action gating & selection)
- shared-room.js (safe markdown + KaTeX rendering with maxSize/maxExpand/trust=false)
- chat/9-workbench.js (CSV parser & strict sandboxed iframe / textContent previews)
- Static template & CSS token contracts (no <style>, no alert/confirm/prompt,
  no Fork in .utility-belt, all CSS var(--x) tokens defined on :root & dark theme).
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "templates"
STYLESHEET = ROOT / "static" / "css" / "style.css"

NEW_JS_FILES = [
    ROOT / "static" / "js" / "verify.js",
    ROOT / "static" / "js" / "palette.js",
    ROOT / "static" / "js" / "shared-room.js",
    ROOT / "static" / "js" / "chat" / "9-workbench.js",
]


def _require_node():
    node = shutil.which("node")
    if not node:
        if os.environ.get("GITHUB_ACTIONS"):
            pytest.fail("node is required to run frontend unit tests")
        pytest.skip("node is required to run frontend unit tests")
    return node


def _run_node(script, args=()):
    node = _require_node()
    result = subprocess.run(
        [node, "-e", script, *map(str, args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert (
        result.returncode == 0
    ), f"Node failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    return result.stdout


@pytest.mark.parametrize("script_path", NEW_JS_FILES, ids=lambda p: p.name)
def test_js_files_pass_node_check_and_rules(script_path):
    node = _require_node()
    text = script_path.read_text(encoding="utf-8")
    assert "{{" not in text and "{%" not in text
    assert not re.search(r"(?<![.\w])(prompt|confirm|alert)\(", text)
    if script_path.name != "verify.js":
        assert not re.search(r"\bAI\b", text)
    result = subprocess.run(
        [node, "--check", str(script_path)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_verify_js_verify_transcript_object_valid_tampered_and_unchained():
    script = r"""
const verify = require(process.argv[1]);

async function buildEvent(bodyObj) {
    const preimage = JSON.stringify(bodyObj);
    const bytes = new TextEncoder().encode(preimage);
    const digest = new Uint8Array(await globalThis.crypto.subtle.digest('SHA-256', bytes));
    const hash = verify.toHex(digest);
    const line = preimage.slice(0, -1) + ',"hash":"' + hash + '"}';
    return {line, hash};
}

(async () => {
    if (typeof verify.verifyTranscriptObject !== 'function') {
        throw new Error('verifyTranscriptObject not exported');
    }
    if (globalThis.verifyTranscriptObject !== verify.verifyTranscriptObject) {
        throw new Error('verifyTranscriptObject not exposed on globalThis');
    }

    const msg1Text = 'Hello from Ada!';
    const msg2Text = 'Reply from model.';
    const sha1 = await verify.sha256Text(msg1Text);
    const sha2 = await verify.sha256Text(msg2Text);

    const e1 = await buildEvent({type: 'user', messageId: 101, contentSha256: sha1});
    const e2 = await buildEvent({type: 'assistant', messageId: 102, contentSha256: sha2});

    const leaf1 = await verify.hashLeaf(verify.fromHex(e1.hash));
    const leaf2 = await verify.hashLeaf(verify.fromHex(e2.hash));
    const rootBytes = await verify.hashCombine(leaf1, leaf2);
    const root = verify.toHex(rootBytes);

    const validDoc = {
        $schema: 'opencompletion-transcript/1',
        room: {name: 'demo', title: 'Demo'},
        chain: {chain: 'room:1', root, uptoSeq: 2, lines: '/api/rooms/1/chain.jsonl'},
        messages: [
            {
                id: 101,
                username: 'ada',
                role: 'user',
                content: msg1Text,
                chain: {
                    messageId: 101,
                    event: e1.hash,
                    line: e1.line,
                    contentSha256: sha1,
                    proof: {
                        leaf: verify.toHex(leaf1),
                        root,
                        siblings: [{hash: verify.toHex(leaf2), is_left: false}],
                    },
                },
            },
            {
                id: 102,
                username: 'qwen',
                role: 'assistant',
                content: msg2Text,
                chain: {
                    messageId: 102,
                    event: e2.hash,
                    line: e2.line,
                    contentSha256: sha2,
                    proof: {
                        leaf: verify.toHex(leaf2),
                        root,
                        siblings: [{hash: verify.toHex(leaf1), is_left: true}],
                    },
                },
            },
        ],
    };

    const okReport = await verify.verifyTranscriptObject(validDoc);
    const tamperedDoc = JSON.parse(JSON.stringify(validDoc));
    tamperedDoc.messages[0].content = 'Hello from Eve!';
    const tamperedReport = await verify.verifyTranscriptObject(tamperedDoc);

    const unchainedDoc = {
        $schema: 'opencompletion-transcript/1',
        room: {name: 'legacy', title: 'Legacy'},
        chain: null,
        messages: [{id: 1, username: 'ada', role: 'user', content: 'old message', chain: null}],
    };
    const unchainedReport = await verify.verifyTranscriptObject(unchainedDoc);

    let badSchemaError = null;
    try {
        await verify.verifyTranscriptObject({$schema: 'wrong/1', messages: []});
    } catch (e) {
        badSchemaError = e.message;
    }

    process.stdout.write(JSON.stringify({
        okReport,
        tamperedReport,
        unchainedReport,
        badSchemaError,
    }));
})();
"""
    out = json.loads(_run_node(script, [ROOT / "static" / "js" / "verify.js"]))
    assert out["okReport"]["ok"] is True
    assert out["okReport"]["verdict"] == "verified"
    assert out["okReport"]["total"] == 2
    assert out["okReport"]["verified"] == 2
    assert out["okReport"]["failed"] == 0
    assert out["okReport"]["unchained"] == 0

    assert out["tamperedReport"]["ok"] is False
    assert out["tamperedReport"]["verdict"] == "failed"
    assert out["tamperedReport"]["failed"] == 1
    assert out["tamperedReport"]["results"][0]["state"] == "failed"
    assert "words do not match" in out["tamperedReport"]["results"][0]["why"]

    assert out["unchainedReport"]["ok"] is False
    assert out["unchainedReport"]["verdict"] == "unproven"
    assert out["unchainedReport"]["unchained"] == 1

    assert (
        out["badSchemaError"] and "opencompletion-transcript/1" in out["badSchemaError"]
    )


def test_palette_js_filtering_and_keyboard_navigation():
    script = r"""
const palette = require(process.argv[1]);

const navigated = [];
const called = [];
const hooks = {
    navigate: (url) => navigated.push(url),
    toggleTheme: () => called.push('theme'),
    openFilesDrawer: () => called.push('files'),
    openVerifyChainModal: () => called.push('verify-chain'),
    openShareLink: () => called.push('share'),
};

const globalActions = palette.buildStaticActions(null, hooks).map((a) => a.label);
const guestChatActions = palette.buildStaticActions({roomName: 'lobby', mayRemove: false}, hooks).map((a) => a.label);
const ownerChatActions = palette.buildStaticActions({roomName: 'lobby', mayRemove: true}, hooks).map((a) => a.label);

const groups = palette.normalizePalettePayload(
    {
        your_rooms: [{name: 'alpha-notes', title: 'Alpha Notes', is_private: true, url: '/chat/alpha-notes'}],
        public_rooms: [{name: 'lobby', title: 'Lobby', is_private: false, url: '/chat/lobby'}],
        activities: [{title: 'Chess Trainer', path: 'research/activity_chess.yaml', kind: 'Game', description: 'Practice endgames'}],
    },
    {roomName: 'lobby', mayRemove: true},
    hooks
);

const state = palette.createPaletteState(groups);
const initialCount = state.getView().flat.length;

state.setQuery('alpha');
const alphaView = state.getView();
state.getActiveItem().run();

state.setQuery('');
state.move(1);
const afterDown = state.getActiveIndex();
state.move(-2);
const afterWrapUp = state.getActiveIndex();

state.setQuery('share link');
const shareItem = state.getActiveItem();
if (shareItem) shareItem.run();

state.setQuery('zzzz-no-match-xyz');
const emptyCount = state.getView().flat.length;
const emptyActive = state.getActiveIndex();

process.stdout.write(JSON.stringify({
    globalActions,
    guestChatActions,
    ownerChatActions,
    groupNames: groups.map((g) => g.name),
    initialCount,
    alphaLabels: alphaView.flat.map((i) => i.label),
    afterDown,
    afterWrapUp,
    navigated,
    called,
    emptyCount,
    emptyActive,
}));
"""
    out = json.loads(_run_node(script, [ROOT / "static" / "js" / "palette.js"]))
    assert "New chat" in out["globalActions"]
    assert "Verify a transcript" in out["globalActions"]
    assert "Room files" not in out["globalActions"]

    assert "Room files" in out["guestChatActions"]
    assert "Verify chain" in out["guestChatActions"]
    assert "Compare models" in out["guestChatActions"]
    assert "Share link" not in out["guestChatActions"]

    assert "Share link" in out["ownerChatActions"]
    assert out["groupNames"] == ["Actions", "Your rooms", "Public rooms", "Activities"]
    assert out["alphaLabels"] == ["Alpha Notes"]
    assert out["afterDown"] == 1
    assert out["afterWrapUp"] == out["initialCount"] - 1
    assert out["navigated"] == ["/chat/alpha-notes"]
    assert out["called"] == ["share"]
    assert out["emptyCount"] == 0
    assert out["emptyActive"] == -1


def test_shared_room_js_safe_markdown_and_katex_options():
    script = r"""
const shared = require(process.argv[1]);
const marked = require(process.argv[2]);
const katex = require(process.argv[3]);

// Verify DOMPurify configuration blocks hostile tags/attrs.
const cfg = shared.SHARED_DOMPURIFY_CONFIG;

// Spy on katex.renderToString to assert exact safety options while executing real KaTeX.
const katexCalls = [];
const katexSpy = {
    renderToString(tex, opts) {
        katexCalls.push({tex, opts});
        return katex.renderToString(tex, opts);
    },
};

// Lightweight fake DOM/TreeWalker sufficient to exercise protectMath + restoreMath.
function makeFakeDoc() {
    class FakeNode {
        constructor(type, value) {
            this.nodeType = type;
            this.nodeValue = value;
            this.parentNode = null;
            this.parentElement = null;
            this.children = [];
        }
        appendChild(child) {
            if (child.nodeType === 11) {
                for (const c of child.children) this.appendChild(c);
                return child;
            }
            child.parentNode = this;
            if (this.nodeType === 1) child.parentElement = this;
            this.children.push(child);
            return child;
        }
        replaceChild(newChild, oldChild) {
            const idx = this.children.indexOf(oldChild);
            if (idx === -1) return;
            const toInsert = newChild.nodeType === 11 ? newChild.children : [newChild];
            for (const c of toInsert) {
                c.parentNode = this;
                if (this.nodeType === 1) c.parentElement = this;
            }
            this.children.splice(idx, 1, ...toInsert);
        }
        serialize() {
            if (this.nodeType === 3) return this.nodeValue;
            if (this.nodeType === 11) return this.children.map((c) => c.serialize()).join('');
            return this._rawHtml || this.children.map((c) => c.serialize()).join('');
        }
    }

    return {
        createTextNode(val) { return new FakeNode(3, val); },
        createDocumentFragment() { return new FakeNode(11, ''); },
        createElement(tag) {
            const el = new FakeNode(1, '');
            el.tagName = tag.toUpperCase();
            if (tag === 'template') {
                el.content = new FakeNode(11, '');
                el.content.querySelectorAll = () => [];
                Object.defineProperty(el, 'innerHTML', {
                    get() { return el.content.serialize(); },
                    set(v) {
                        el.content.children = [];
                        const node = new FakeNode(3, String(v));
                        el.content.appendChild(node);
                    },
                });
            }
            return el;
        },
        createTreeWalker(root, what, filter) {
            const list = [];
            function walk(n) {
                for (const c of n.children) {
                    if (c.nodeType === 3 && (!filter || filter.acceptNode(c) === 1)) {
                        list.push(c);
                    }
                    walk(c);
                }
            }
            walk(root);
            let idx = 0;
            return { nextNode: () => (idx < list.length ? list[idx++] : null) };
        },
    };
}

// Minimal sanitizer that enforces FORBID_TAGS & strips on* / javascript: for unit verification.
const purifyMock = {
    addHook() {},
    sanitize(html, config) {
        let out = String(html);
        for (const tag of config.FORBID_TAGS.concat(['script'])) {
            out = out.replace(new RegExp('<' + tag + '[\\s\\S]*?<\\/' + tag + '>', 'gi'), '');
            out = out.replace(new RegExp('<' + tag + '[^>]*>', 'gi'), '');
        }
        out = out.replace(/\son\w+="[^"]*"/gi, '');
        out = out.replace(/href="javascript:[^"]*"/gi, 'href=""');
        return out;
    },
};

const md = [
    'Price is $5 and $10.',
    'Inline math $x^2 + 1$ and code `$y^2$`.',
    '<script>window.pwned=1</script>',
    '<iframe src="https://evil.example"></iframe>',
    '<img src="x" onerror="alert(1)">',
].join('\n\n');

const rendered = shared.renderSharedMarkdown(md, {
    marked,
    DOMPurify: purifyMock,
    katex: katexSpy,
    document: makeFakeDoc(),
});

process.stdout.write(JSON.stringify({
    forbidTags: cfg.FORBID_TAGS,
    allowDataAttr: cfg.ALLOW_DATA_ATTR,
    allowAriaAttr: cfg.ALLOW_ARIA_ATTR,
    katexCalls,
    rendered,
}));
"""
    out = json.loads(
        _run_node(
            script,
            [
                ROOT / "static" / "js" / "shared-room.js",
                ROOT / "static" / "vendor" / "marked-9.1.2.min.js",
                ROOT / "static" / "vendor" / "katex-0.19.1.min.js",
            ],
        )
    )
    assert set(out["forbidTags"]) >= {"iframe", "form", "style"}
    assert out["allowDataAttr"] is False
    assert out["allowAriaAttr"] is False
    assert len(out["katexCalls"]) == 1
    call = out["katexCalls"][0]
    assert call["tex"] == "x^2 + 1"
    assert call["opts"]["maxSize"] == 10
    assert call["opts"]["maxExpand"] == 100
    assert call["opts"]["trust"] is False
    assert "$5 and $10" in out["rendered"]
    assert "$y^2$" in out["rendered"]
    assert "<script" not in out["rendered"].lower()
    assert "<iframe" not in out["rendered"].lower()
    assert "onerror=" not in out["rendered"].lower()
    assert "katex" in out["rendered"]


def test_workbench_js_csv_parser_and_sandboxed_iframe_preview():
    script = r"""
const wb = require(process.argv[1]);

// 1. CSV parser edge cases: BOM, quoted commas, doubled quotes, embedded newline, row cap.
const csvText = '\uFEFFName,Note,Score\r\n"Ada, Lovelace","She said ""hello""\nnext line",100\r\nBob,"plain",95\r\nCarol,extra,90\r\n';
const parsedFull = wb.parseCsvRows(csvText);
const parsedCapped = wb.parseCsvRows(csvText, 2);

// 2. Preview kind classification.
const kinds = {
    svgMime: wb.classifyPreviewKind('diagram.bin', 'image/svg+xml'),
    svgExt: wb.classifyPreviewKind('diagram.svg', 'image/png'),
    htmlExt: wb.classifyPreviewKind('page.html', 'text/plain'),
    htmlMime: wb.classifyPreviewKind('doc', 'text/html; charset=utf-8'),
    png: wb.classifyPreviewKind('photo.png', 'image/png'),
    mp3: wb.classifyPreviewKind('clip.mp3', 'audio/mpeg'),
    mp4: wb.classifyPreviewKind('clip.mp4', 'video/mp4'),
    pdf: wb.classifyPreviewKind('paper.pdf', 'application/pdf'),
    csv: wb.classifyPreviewKind('metrics.csv', 'text/csv'),
    py: wb.classifyPreviewKind('script.py', 'application/octet-stream'),
    bin: wb.classifyPreviewKind('archive.bin', 'application/octet-stream'),
};

// 3. URL safety validation.
const urls = {
    ok: wb.safeRelativeUrl('/attachments/abc123/notes.txt'),
    js: wb.safeRelativeUrl('javascript:alert(1)'),
    protoRel: wb.safeRelativeUrl('//evil.example/x'),
    abs: wb.safeRelativeUrl('https://evil.example/x'),
};

// 4. DOM preview rendering assertions: HTML/SVG sandbox="", CSV/text use textContent only.
function makeEl(tag) {
    const attrs = {};
    let innerHtmlWrites = 0;
    const node = {
        tagName: tag.toUpperCase(),
        className: '',
        textContent: '',
        children: [],
        attrs,
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
        appendChild(c) { this.children.push(c); return c; },
        append(...items) { for (const c of items) this.children.push(c); },
        replaceChildren() { this.children = []; },
        remove() {},
        get innerHtmlWrites() { return innerHtmlWrites; },
    };
    Object.defineProperty(node, 'innerHTML', {
        get() { return ''; },
        set() { innerHtmlWrites++; },
    });
    return node;
}

globalThis.document = { createElement: makeEl };

function findAll(root, tag) {
    const out = [];
    for (const c of root.children || []) {
        if (c.tagName === tag.toUpperCase()) out.push(c);
        out.push(...findAll(c, tag));
    }
    return out;
}

function sumInnerHtmlWrites(root) {
    let total = root.innerHtmlWrites || 0;
    for (const c of root.children || []) total += sumInnerHtmlWrites(c);
    return total;
}

(async () => {
    const htmlContainer = makeEl('div');
    const htmlFetch = async () => ({
        ok: true,
        status: 200,
        text: async () => '<h1>Hello</h1><script>alert(1)</script>',
    });
    await wb.renderFilePreview(
        htmlContainer,
        {filename: 'preview.html', url: '/attachments/1/preview.html', mime_type: 'text/html'},
        htmlFetch
    );
    const htmlIframes = findAll(htmlContainer, 'iframe');

    const svgContainer = makeEl('div');
    const svgFetch = async () => ({
        ok: true,
        status: 200,
        text: async () => '<svg onload="alert(1)"></svg>',
    });
    await wb.renderFilePreview(
        svgContainer,
        {filename: 'icon.svg', url: '/attachments/2/icon.svg', mime_type: 'image/svg+xml'},
        svgFetch
    );
    const svgIframes = findAll(svgContainer, 'iframe');

    const csvContainer = makeEl('div');
    const csvFetch = async () => ({
        ok: true,
        status: 200,
        text: async () => 'col1,col2\n"<img src=x onerror=alert(1)>","safe"',
    });
    await wb.renderFilePreview(
        csvContainer,
        {filename: 'data.csv', url: '/attachments/3/data.csv', mime_type: 'text/csv'},
        csvFetch
    );
    const csvCells = findAll(csvContainer, 'td').map((c) => c.textContent);

    const codeContainer = makeEl('div');
    const codeFetch = async () => ({
        ok: true,
        status: 200,
        text: async () => 'print("<script>x</script>")',
    });
    await wb.renderFilePreview(
        codeContainer,
        {filename: 'run.py', url: '/attachments/4/run.py', mime_type: 'text/plain'},
        codeFetch
    );
    const codeNodes = findAll(codeContainer, 'code').map((c) => c.textContent);

    process.stdout.write(JSON.stringify({
        parsedFull,
        parsedCapped,
        kinds,
        urls,
        htmlIframe: htmlIframes.length ? {
            sandbox: htmlIframes[0].getAttribute('sandbox'),
            referrerpolicy: htmlIframes[0].getAttribute('referrerpolicy'),
            srcdoc: htmlIframes[0].srcdoc,
        } : null,
        svgIframe: svgIframes.length ? {
            sandbox: svgIframes[0].getAttribute('sandbox'),
            referrerpolicy: svgIframes[0].getAttribute('referrerpolicy'),
            srcdoc: svgIframes[0].srcdoc,
        } : null,
        csvCells,
        csvInnerHtmlWrites: sumInnerHtmlWrites(csvContainer),
        codeNodes,
        codeInnerHtmlWrites: sumInnerHtmlWrites(codeContainer),
    }));
})();
"""
    out = json.loads(
        _run_node(script, [ROOT / "static" / "js" / "chat" / "9-workbench.js"])
    )

    assert out["parsedFull"]["truncated"] is False
    assert out["parsedFull"]["rows"][0] == ["Name", "Note", "Score"]
    assert out["parsedFull"]["rows"][1] == [
        "Ada, Lovelace",
        'She said "hello"\nnext line',
        "100",
    ]
    assert out["parsedCapped"]["truncated"] is True
    assert len(out["parsedCapped"]["rows"]) == 2

    assert out["kinds"]["svgMime"] == "sandboxed-html"
    assert out["kinds"]["svgExt"] == "sandboxed-html"
    assert out["kinds"]["htmlExt"] == "sandboxed-html"
    assert out["kinds"]["htmlMime"] == "sandboxed-html"
    assert out["kinds"]["png"] == "image"
    assert out["kinds"]["mp3"] == "audio"
    assert out["kinds"]["mp4"] == "video"
    assert out["kinds"]["pdf"] == "pdf"
    assert out["kinds"]["csv"] == "csv"
    assert out["kinds"]["py"] == "text"
    assert out["kinds"]["bin"] == "download"

    assert out["urls"] == {
        "ok": "/attachments/abc123/notes.txt",
        "js": "",
        "protoRel": "",
        "abs": "",
    }

    assert out["htmlIframe"]["sandbox"] == ""
    assert out["htmlIframe"]["referrerpolicy"] == "no-referrer"
    assert "<h1>Hello</h1>" in out["htmlIframe"]["srcdoc"]

    assert out["svgIframe"]["sandbox"] == ""
    assert out["svgIframe"]["referrerpolicy"] == "no-referrer"
    assert "<svg" in out["svgIframe"]["srcdoc"]

    assert out["csvCells"] == ["<img src=x onerror=alert(1)>", "safe"]
    assert out["csvInnerHtmlWrites"] == 0
    assert out["codeNodes"] == ['print("<script>x</script>")']
    assert out["codeInnerHtmlWrites"] == 0


def test_templates_have_no_style_blocks_no_browser_dialogs_and_no_fork_in_utility_belt():
    target_templates = [
        "shared_room.html",
        "chat.html",
        "base.html",
        "layout.html",
    ]
    for name in target_templates:
        path = TEMPLATES / name
        assert path.exists(), f"Missing template: {name}"
        source = path.read_text(encoding="utf-8")
        assert "<style" not in source, f"<style> found in {name}"
        for style in re.findall(r'style="([^"]*)"', source):
            assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgb", style), (name, style)
        assert not re.search(
            r"(?<![.\w])(prompt|confirm|alert)\(", source
        ), f"Browser dialog found in {name}"

    base_html = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert "js/verify.js" in base_html

    layout_html = (TEMPLATES / "layout.html").read_text(encoding="utf-8")
    assert "js/palette.js" in layout_html
    assert layout_html.index("js/chat-actions.js") < layout_html.index("js/palette.js")

    chat_html = (TEMPLATES / "chat.html").read_text(encoding="utf-8")
    belt_match = re.search(r'<aside class="utility-belt".*?</aside>', chat_html, re.S)
    assert belt_match, "utility-belt missing from chat.html"
    buttons = re.findall(r"<button\b[^>]*>(.*?)</button>", belt_match.group(0), re.S)
    assert not any(
        re.search(r"\bfork\b", b, re.I) for b in buttons
    ), "Fork button must not live in .utility-belt"


def test_css_tokens_defined_on_root_and_dark_theme():
    css = STYLESHEET.read_text(encoding="utf-8")
    defined = set(re.findall(r"(--[\w-]+)\s*:", css))
    used = set(re.findall(r"var\((--[\w-]+)", css))
    for template in TEMPLATES.glob("*.html"):
        source = template.read_text(encoding="utf-8")
        defined |= set(re.findall(r"(--[\w-]+)\s*:", source))
        used |= set(re.findall(r"var\((--[\w-]+)", source))
    used = {name for name in used if "{" not in name}
    assert used <= defined, f"Undefined CSS tokens: {sorted(used - defined)}"

    root_block = re.search(r":root\s*\{(.*?)\}", css, re.S).group(1)
    dark_block = re.search(r'\[data-theme="dark"\]\s*\{(.*?)\}', css, re.S).group(1)
    root_defs = set(re.findall(r"(--[\w-]+)\s*:", root_block))
    dark_defs = set(re.findall(r"(--[\w-]+)\s*:", dark_block))

    marker = "FREE UTILITY PACK:"
    assert marker in css
    new_css = css[css.index(marker) :]
    new_used = set(re.findall(r"var\((--[\w-]+)", new_css))
    assert (
        new_used <= root_defs
    ), f"Tokens missing from :root: {sorted(new_used - root_defs)}"
    theme_tokens = {
        tok for tok in new_used if not tok.startswith(("--space-", "--radius-"))
    }
    assert (
        theme_tokens <= dark_defs
    ), f"Theme tokens missing from [data-theme='dark']: {sorted(theme_tokens - dark_defs)}"


def test_permalink_label_and_compare_highlight_ux():
    static_js = ROOT / "static" / "js"
    messages_js = (static_js / "chat" / "5-messages.js").read_text(encoding="utf-8")
    shared_js = (static_js / "shared-room.js").read_text(encoding="utf-8")
    room_js = (static_js / "chat" / "3-room.js").read_text(encoding="utf-8")
    composer_js = (static_js / "composer.js").read_text(encoding="utf-8")
    home_js = (static_js / "home.js").read_text(encoding="utf-8")
    chat_html = (TEMPLATES / "chat.html").read_text(encoding="utf-8")
    home_html = (TEMPLATES / "home.html").read_text(encoding="utf-8")
    css = STYLESHEET.read_text(encoding="utf-8")

    # Permalink actions read "Link", not "#".
    assert 'linkButton.textContent = "Link"' in messages_js
    assert "permalink.textContent = 'Link'" in shared_js

    # Model chooser & compare are consolidated in composerModelPicker for both home & chat.
    assert 'id="compare-btn"' not in chat_html
    assert 'id="home-models-bar"' in home_html
    assert "function composerModelPicker(" in composer_js
    assert "composerModelPicker(" in home_js
    assert "composerModelPicker(" in room_js
    assert '.compare-model-pill[aria-pressed="true"]' in css
    assert ".compare-pill-add" in css
    assert "function openModelChooser(" in room_js
    assert "function closeComparePicker(" in room_js
    assert "function stopCompareMode(" in room_js
    assert "compare-models-bar is-summary" in composer_js
