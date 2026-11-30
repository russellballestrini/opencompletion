"""Regression tests for Pass-2 Worker B4 (frontend JS, templates, Docker & CI).

Verifies:
- 5-messages.js: KaTeX bounds, restoreMath raw placeholder recovery in code &
  attributes, non-locking message edit save, Blob URL & summary audio cleanup on
  removal, reconnect stale-message pruning, follow-up quick-send helper
- 7-activities.js: activity choice quick-send helper, response.ok check
- 3-room.js: IME isComposing Enter guard, /models response.ok & empty-list cache
  guard, sendQuickMessage helper
- 4-tts.js: abortable manual TTS fetch/stream, audio.play().catch() UI restore,
  CRLF SSE normalization, bounded audioCache (25 entries + Blob URL revocation)
- 6-code.js: bounded poll loop (isConnected & 180 cap), nextElementSibling,
  escaped exitCode, TextDecoder UTF-8 decoding
- 8-tools.js & 2-vision.js: Object.hasOwn BROWSER_TOOLS dispatch, toolSources
  type guard, bounded imageBase64Cache (25 entries), retryable vision failures
- home.js, verify.js, chat-actions.js, site.js, templates/base.html,
  templates/profile.html: response.ok / .json().catch(), verify checkSeq guard,
  menu Escape propagation & ArrowUp/ArrowDown navigation, auth modal focus
  restore & backdrop dismissal
- .dockerignore, .github/workflows/test.yml, .gitlab-ci.yml,
  .unforge/workflows/ci.yml: secret exclusions, read-only workflow permissions,
  flake8 config adherence, research/*.yaml validation, single venv activation &
  venv_prune.py invocation
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")

TOUCHED_JS_FILES = [
    "static/js/chat/2-vision.js",
    "static/js/chat/3-room.js",
    "static/js/chat/4-tts.js",
    "static/js/chat/5-messages.js",
    "static/js/chat/6-code.js",
    "static/js/chat/7-activities.js",
    "static/js/chat/8-tools.js",
    "static/js/chat-actions.js",
    "static/js/home.js",
    "static/js/site.js",
    "static/js/verify.js",
]


def run_node(script: str) -> dict:
    """Execute a Node.js snippet that prints JSON on its last stdout line."""
    if not NODE:
        pytest.skip("node binary not available")
    proc = subprocess.run(
        [NODE, "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert (
        proc.returncode == 0
    ), f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# Syntax & static checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", TOUCHED_JS_FILES)
def test_touched_js_files_pass_node_syntax_check(rel_path):
    if not NODE:
        pytest.skip("node binary not available")
    proc = subprocess.run(
        [NODE, "--check", str(ROOT / rel_path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 5-messages.js invariants
# ---------------------------------------------------------------------------


def test_5_messages_katex_bounds_and_placeholder_recovery():
    text = (ROOT / "static/js/chat/5-messages.js").read_text()
    assert "maxSize: 10" in text
    assert "maxExpand: 100" in text
    assert 'for (const attr of ["href", "src", "alt", "title"])' in text
    assert "codeTargets.push(current)" in text
    assert "node.nodeValue = rawRestore(node.nodeValue)" in text


def test_5_messages_edit_save_and_guard():
    text = (ROOT / "static/js/chat/5-messages.js").read_text()
    assert "if (!messageContentContainer) return;" in text
    save_match = re.search(
        r"function saveEditedMessage\b[\s\S]*?\n\}",
        text,
    )
    assert save_match, "saveEditedMessage not found"
    save_body = save_match.group(0)
    assert "exitEditControls(" not in save_body
    assert "saveButton.disabled = true" in save_body


def test_5_messages_removal_cleanup_reconnect_pruning_and_followups():
    text = (ROOT / "static/js/chat/5-messages.js").read_text()
    assert ".artifact-viewer[data-blob-url]" in text
    assert "URL.revokeObjectURL(viewer.dataset.blobUrl)" in text
    assert "btn.dataset.summaryAudioId" in text
    assert "function pruneStaleReconnectMessages()" in text
    assert 'socket.on("room_stats", pruneStaleReconnectMessages)' in text
    assert "if (el.dataset.streaming) return;" in text
    assert "sendQuickMessage(question)" in text


# ---------------------------------------------------------------------------
# 3-room.js & 7-activities.js invariants
# ---------------------------------------------------------------------------


def test_3_room_and_7_activities_guards_and_quick_send():
    room_js = (ROOT / "static/js/chat/3-room.js").read_text()
    assert "!e.isComposing" in room_js
    assert "if (!response.ok) throw new Error" in room_js
    assert "if (models.length > 0)" in room_js
    assert "async function sendQuickMessage(text)" in room_js

    act_js = (ROOT / "static/js/chat/7-activities.js").read_text()
    assert "if (!response.ok) throw new Error" in act_js
    assert "sendQuickMessage(text)" in act_js
    send_ans = re.search(r"function sendActivityAnswer\b[\s\S]*?\n\}", act_js)
    assert send_ans and "textarea.value" not in send_ans.group(0)


# ---------------------------------------------------------------------------
# 4-tts.js: SSE CRLF normalization, bounded audioCache, abortable streams
# ---------------------------------------------------------------------------


def test_4_tts_sse_crlf_and_bounded_audio_cache_in_node():
    result = run_node(r"""
const fs = require('fs');
const vm = require('vm');

const revoked = [];
const sandbox = {
    console,
    TextDecoder,
    TextEncoder,
    Promise,
    Object,
    Array,
    Math,
    String,
    Number,
    Boolean,
    Error,
    DOMException,
    URL: {
        createObjectURL: () => 'blob:x',
        revokeObjectURL: (u) => revoked.push(u),
    },
    audioCache: {},
    AUDIO_FORMAT: { format: 'mp3', mime: 'audio/mpeg', mseMime: 'audio/mpeg' },
    TTS_API_URL: '/speech/audio',
    ttsQueue: [],
    isPlayingTTS: false,
    currentAudio: null,
    currentQueuedAudio: null,
    currentQueuedMessageId: null,
    currentQueuedCancel: null,
    autoPlayTTS: false,
    enableThinking: true,
    bareReplies: false,
    doneChime: true,
    window: {},
    document: { getElementById: () => ({ value: 'tts-1:foxhop' }) },
    setTimeout,
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/js/chat/4-tts.js', 'utf8'), sandbox);

(async () => {
    // 1. CRLF SSE stream split across chunks (including split \r and \n)
    const enc = new TextEncoder();
    const chunks = [
        enc.encode('event: sentence\r'),
        enc.encode('\ndata: {"index":0}\r\n\r\nevent: done\r\ndata: {}\r\n\r\n'),
    ];
    let idx = 0;
    const reader = {
        async read() {
            if (idx < chunks.length) return { done: false, value: chunks[idx++] };
            return { done: true };
        },
    };
    const events = [];
    for await (const ev of sandbox.sseEvents(reader)) {
        events.push(ev);
    }

    // 2. Bounded audioCache (max 25 entries, evicts oldest & revokes blobUrl)
    for (let i = 1; i <= 30; i++) {
        sandbox.setAudioCache(`msg${i}-tts-1:foxhop`, { blob: {}, blobUrl: `blob:audio-${i}` });
    }
    const remainingKeys = Object.keys(sandbox.audioCache);

    // 3. toggleAudioPlayback attaches .catch() restoring Play button on rejected play()
    const btn = { textContent: 'Play' };
    const failingAudio = {
        paused: true,
        play() { return Promise.reject(new Error('NotAllowedError')); },
        pause() { this.paused = true; },
        addEventListener() {},
    };
    sandbox.toggleAudioPlayback(failingAudio, btn);
    await new Promise(r => setTimeout(r, 10));

    // 4. Switching audio invokes previous._abort() and previous._revokeUrl()
    let aborted = 0;
    let revokedPrev = 0;
    const prevAudio = {
        paused: false,
        playButton: { textContent: 'Pause' },
        _abort() { aborted++; },
        _revokeUrl() { revokedPrev++; },
        pause() { this.paused = true; },
        addEventListener() {},
    };
    sandbox.currentAudio = prevAudio;
    const nextAudio = {
        paused: true,
        play() { this.paused = false; return Promise.resolve(); },
        pause() { this.paused = true; },
        addEventListener() {},
    };
    sandbox.toggleAudioPlayback(nextAudio, { textContent: 'Play' });

    console.log(JSON.stringify({
        events,
        cacheSize: remainingKeys.length,
        hasOldest: remainingKeys.includes('msg1-tts-1:foxhop'),
        hasNewest: remainingKeys.includes('msg30-tts-1:foxhop'),
        revokedCount: revoked.length,
        revokedFirst: revoked[0],
        rejectedPlayButtonText: btn.textContent,
        aborted,
        revokedPrev,
    }));
})();
""")
    assert result["events"] == [
        {"event": "sentence", "data": '{"index":0}'},
        {"event": "done", "data": "{}"},
    ]
    assert result["cacheSize"] == 25
    assert result["hasOldest"] is False
    assert result["hasNewest"] is True
    assert result["revokedCount"] == 5
    assert result["revokedFirst"] == "blob:audio-1"
    assert result["rejectedPlayButtonText"] == "Play"
    assert result["aborted"] == 1
    assert result["revokedPrev"] == 1


def test_4_tts_speak_text_passes_abort_signal():
    text = (ROOT / "static/js/chat/4-tts.js").read_text()
    assert "fetchTTSStreamingSSE(cleanText, model, voice, signal)" in text
    assert "fetchTTSStreaming(cleanText, model, voice, signal)" in text
    assert "audio._abort = () => controller.abort();" in text
    assert "audio._revokeUrl = revokeMediaUrl;" in text


# ---------------------------------------------------------------------------
# 6-code.js invariants
# ---------------------------------------------------------------------------


def test_6_code_poll_bounds_escaping_and_text_decoder():
    text = (ROOT / "static/js/chat/6-code.js").read_text()
    assert "resultsContainer.isConnected" in text
    assert "pollCount > 180" in text
    assert (
        "preElement?.nextElementSibling?.querySelector('.download-binary-button')"
        in text
    )
    assert "escapeHtml(String(exitCode))" in text
    assert "new TextDecoder('utf-8', { fatal: false }).decode(bytes)" in text
    assert "decodeURIComponent(escape(" not in text


# ---------------------------------------------------------------------------
# 8-tools.js & 2-vision.js
# ---------------------------------------------------------------------------


def test_8_tools_prototype_pollution_and_sources_guard_in_node():
    result = run_node(r"""
const fs = require('fs');
const vm = require('vm');

const handlers = {};
const emitted = [];
const sandbox = {
    console,
    Object,
    Array,
    Uint8Array,
    crypto: globalThis.crypto || require('crypto').webcrypto,
    String,
    Number,
    Math,
    RegExp,
    Boolean,
    Promise,
    socket: {
        on: (ev, fn) => { handlers[ev] = fn; },
        emit: (ev, payload) => { emitted.push([ev, payload]); },
    },
    document: {
        createElement: (tag) => ({
            tagName: tag.toUpperCase(),
            className: '',
            children: [],
            appendChild(c) { this.children.push(c); },
        }),
    },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/js/chat/8-tools.js', 'utf8'), sandbox);

(async () => {
    await handlers.tool_request({ request_id: 'r1', tool: 'toString', arguments: {} });
    await handlers.tool_request({ request_id: 'r2', tool: 'constructor', arguments: {} });
    const list = sandbox.toolSources([
        null,
        {},
        { url: 123, title: 'bad' },
        { url: 'javascript:alert(1)', title: 'xss' },
        { url: 'https://example.com/ok', title: 'ok' },
    ]);
    console.log(JSON.stringify({
        emitted,
        validCount: list ? list.children.length : 0,
    }));
})();
""")
    assert len(result["emitted"]) == 2
    assert "does not run in a browser" in result["emitted"][0][1]["result"]["error"]
    assert "does not run in a browser" in result["emitted"][1][1]["result"]["error"]
    assert result["validCount"] == 1


def test_2_vision_bounded_cache_and_retryable_failures():
    result = run_node(r"""
const fs = require('fs');
const vm = require('vm');
const sandbox = {
    console,
    URL,
    Promise,
    Math,
    String,
    Map,
    encodeURIComponent,
    CORS_PROXY_URL: 'https://cors-proxy.uncloseai.com/api/fetch',
    imageBase64Cache: new Map(),
    imageDescriptionCache: new Map(),
    window: { location: { origin: 'https://app.example', href: 'https://app.example/' } },
    fetch: async () => ({
        ok: true,
        status: 200,
        blob: async () => ({ type: 'image/png' }),
    }),
    FileReader: class {
        readAsDataURL() {
            this.result = 'data:image/png;base64,AAA=';
            setTimeout(() => this.onloadend && this.onloadend(), 0);
        }
    },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/js/chat/2-vision.js', 'utf8'), sandbox);

(async () => {
    for (let i = 1; i <= 30; i++) {
        await sandbox.fetchImageAsBase64(`https://app.example/img-${i}.png`);
    }
    const firstKey = sandbox.hashString('https://app.example/img-1.png');
    const lastKey = sandbox.hashString('https://app.example/img-30.png');
    console.log(JSON.stringify({
        size: sandbox.imageBase64Cache.size,
        hasFirst: sandbox.imageBase64Cache.has(firstKey),
        hasLast: sandbox.imageBase64Cache.has(lastKey),
    }));
})();
""")
    assert result["size"] == 25
    assert result["hasFirst"] is False
    assert result["hasLast"] is True

    text = (ROOT / "static/js/chat/2-vision.js").read_text()
    # visionDone must be inside the `if (description)` branch, not unconditional
    assert re.search(
        r"if \(description\)\s*\{[^}]*img\.dataset\.visionDone = 'true';",
        text,
        re.DOTALL,
    )
    assert not re.search(
        r"delete img\.dataset\.visionProcessing;\s*\n\s*img\.dataset\.visionDone = 'true';",
        text,
    )


# ---------------------------------------------------------------------------
# home.js, verify.js, chat-actions.js, site.js, templates
# ---------------------------------------------------------------------------


def test_home_and_verify_guards():
    home_js = (ROOT / "static/js/home.js").read_text()
    assert "if (!response.ok) throw new Error" in home_js

    verify_js = (ROOT / "static/js/verify.js").read_text()
    assert "let checkSeq = 0;" in verify_js
    assert "const seq = ++checkSeq;" in verify_js
    assert "if (seq !== checkSeq) return;" in verify_js
    assert re.search(r"clear\(\);\s*\n\s*show\(report, file\.name\);", verify_js)


def test_chat_actions_escape_propagation_and_arrow_navigation_in_node():
    result = run_node(r"""
const fs = require('fs');
const vm = require('vm');
const docListeners = {};
const winListeners = {};
let activeEl = null;

function makeEl(tag) {
    const el = {
        tagName: tag.toUpperCase(),
        className: '',
        textContent: '',
        style: {},
        attrs: {},
        children: [],
        listeners: {},
        isConnected: true,
        offsetWidth: 120,
        offsetHeight: 80,
        classList: { add() {}, remove() {} },
        setAttribute(k, v) { this.attrs[k] = v; },
        getAttribute(k) { return this.attrs[k]; },
        appendChild(c) { this.children.push(c); },
        addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
        querySelector(sel) {
            if (sel === 'button') return this.children[0] || null;
            return null;
        },
        querySelectorAll(sel) {
            if (sel === '[role="menuitem"]') return this.children.filter(c => c.attrs.role === 'menuitem');
            return [];
        },
        focus() { activeEl = this; },
        remove() { this.isConnected = false; },
    };
    return el;
}

const appended = [];
const sandbox = {
    console,
    CSS: { escape: (s) => s },
    CustomEvent: class { constructor(t, i) { this.type = t; this.detail = i && i.detail; } },
    matchMedia: () => ({ matches: true }),
    setTimeout,
    retitleRecentChat: () => {},
    forgetRecentChat: () => {},
    location: { pathname: '/browse' },
    window: {
        innerWidth: 1000,
        innerHeight: 800,
        addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    },
    document: {
        get activeElement() { return activeEl; },
        body: {
            appendChild(el) { appended.push(el); },
            classList: { add() {}, remove() {} },
        },
        addEventListener: (ev, fn, cap) => { (docListeners[ev] = docListeners[ev] || []).push({ fn, cap: Boolean(cap) }); },
        dispatchEvent: () => {},
        getElementById: () => null,
        querySelectorAll: () => [],
        createElement: makeEl,
    },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/js/chat-actions.js', 'utf8'), sandbox);

const row = {
    dataset: { roomId: '1', roomName: 'r1', roomTitle: 'Room 1', canRetitle: 'true', canRemove: 'true' },
    querySelector: () => ({ textContent: 'Room 1' }),
};
const triggerBtn = makeEl('button');
triggerBtn.closest = () => row;
triggerBtn.getBoundingClientRect = () => ({ right: 200, bottom: 100, top: 70 });

sandbox.openChatActions(triggerBtn);
const menu = appended[0];
const items = menu.querySelectorAll('[role="menuitem"]');
const firstLabel = activeEl.textContent;

// ArrowDown moves to second item
menu.listeners.keydown[0]({ key: 'ArrowDown', preventDefault() {} });
const secondLabel = activeEl.textContent;

// ArrowUp wraps back to first item, then wraps to last item
menu.listeners.keydown[0]({ key: 'ArrowUp', preventDefault() {} });
const backToFirst = activeEl.textContent;
menu.listeners.keydown[0]({ key: 'ArrowUp', preventDefault() {} });
const wrappedToLast = activeEl.textContent;

// Escape stops propagation & closes menu
let stopped = false;
let prevented = false;
const escEntry = docListeners.keydown[0];
escEntry.fn({
    key: 'Escape',
    stopPropagation() { stopped = true; },
    preventDefault() { prevented = true; },
});

console.log(JSON.stringify({
    itemCount: items.length,
    firstLabel,
    secondLabel,
    backToFirst,
    wrappedToLast,
    lastLabel: items[items.length - 1].textContent,
    capturePhase: escEntry.cap,
    stopped,
    prevented,
    focusRestoredToTrigger: activeEl === triggerBtn,
}));
""")
    assert result["itemCount"] >= 2
    assert result["firstLabel"] != result["secondLabel"]
    assert result["backToFirst"] == result["firstLabel"]
    assert result["wrappedToLast"] == result["lastLabel"]
    assert result["capturePhase"] is True
    assert result["stopped"] is True
    assert result["prevented"] is True
    assert result["focusRestoredToTrigger"] is True

    site_js = (ROOT / "static/js/site.js").read_text()
    assert "!event.defaultPrevented" in site_js
    assert "!document.querySelector('.chat-actions-menu')" in site_js


def test_templates_json_catch_and_auth_modal_focus_and_backdrop():
    base_html = (ROOT / "templates/base.html").read_text()
    assert "await response.json().catch(() => ({}))" in base_html
    assert "authModalReturnFocus = document.activeElement;" in base_html
    assert "authModalReturnFocus.focus()" in base_html
    assert "event.target === modal" in base_html

    profile_html = (ROOT / "templates/profile.html").read_text()
    assert "await response.json().catch(() => ({}))" in profile_html


# ---------------------------------------------------------------------------
# Docker & CI invariants
# ---------------------------------------------------------------------------


def test_dockerignore_excludes_secrets_and_dbs():
    lines = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for required in (".env", ".env.*", "*.db", "*.sqlite*", "*.pem", "*.key"):
        assert required in lines, f"Missing {required} in .dockerignore"


def test_github_workflow_has_read_only_permissions():
    data = yaml.safe_load((ROOT / ".github/workflows/test.yml").read_text())
    assert data.get("permissions") == {"contents": "read"}


def test_gitlab_ci_flake8_and_yaml_validation():
    raw = (ROOT / ".gitlab-ci.yml").read_text()
    data = yaml.safe_load(raw)
    validate_script = "\n".join(data["validate_yaml"]["script"])
    assert "research/*.yaml" in validate_script
    style_script = "\n".join(data["lint_style"]["script"])
    for line in style_script.splitlines():
        if "flake8" in line:
            assert "--exclude=venv" not in line


def test_unforge_ci_yaml_dedup_and_venv_prune():
    raw = (ROOT / ".unforge/workflows/ci.yml").read_text()
    data = yaml.safe_load(raw)
    jobs = data["jobs"]
    for name, job in jobs.items():
        script = job["steps"][-1]["run"]
        assert (
            script.count("source venv/bin/activate") == 1
        ), f"{name} duplicate activate"
        assert "venv_prune.py" in script, f"{name} missing venv_prune.py"
    validate_script = jobs["validate_yaml"]["steps"][-1]["run"]
    assert "research/*.yaml" in validate_script
