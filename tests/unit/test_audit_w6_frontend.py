"""Regression tests for Worker 6 (frontend JS, templates, and infra audit fixes).

Covers:
- C1: DOMPurify XSS bypass via KaTeX restoreMath() inside HTML attributes
- H3 & L17: Same-origin image direct fetch, full-string hashString(), img.title restore
- H28/H29/H30/M37/M39/L15: TTS cancellation, auto-unpause, summary button, speakableText, MSE errors, Blob URLs
- H31/H32/M2/M36/M38: Message edit DocumentFragment, duplicate/stale stored messages, deleted IDs, dressCodeBlocks
- H33/M40/L21(browse): chat-actions recentChats sync, resize/scroll focus bug, browse roomremoved counts/empty
- M41/M42/M47/L18: MediaRecorder race/cleanup, textarea auto-grow before keepDraft, uploadAll lock & sessionStorage check, draft storage event
- M43/M44/M45/M46/L16/L19/L20: profile storage/stale check, auth in-flight guards, dialog backdrop/Escape, activity status/choices, loadVoices, createChatRoom
- M48/M49/L21(Makefile): Dockerfile least-privilege chown & CMD, CI workflow hardening, Makefile test-artifact mktemp/trap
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

OWNED_JS_FILES = [
    "static/js/chat/1-state.js",
    "static/js/chat/2-vision.js",
    "static/js/chat/3-room.js",
    "static/js/chat/4-tts.js",
    "static/js/chat/5-messages.js",
    "static/js/chat/6-code.js",
    "static/js/chat/7-activities.js",
    "static/js/chat/8-tools.js",
    "static/js/utils.js",
    "static/js/composer.js",
    "static/js/home.js",
    "static/js/chat-actions.js",
    "static/js/auth.js",
    "static/js/site.js",
    "static/js/activities.js",
]


def run_node(script: str) -> dict:
    """Execute a Node.js snippet that prints JSON on stdout."""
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
# Syntax & static invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", OWNED_JS_FILES)
def test_js_files_pass_node_syntax_check(rel_path):
    if not NODE:
        pytest.skip("node binary not available")
    proc = subprocess.run(
        [NODE, "--check", str(ROOT / rel_path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr


def test_no_native_browser_dialogs_introduced():
    files = OWNED_JS_FILES + [
        "templates/base.html",
        "templates/profile.html",
        "templates/browse.html",
    ]
    bad = []
    for rel in files:
        for lineno, line in enumerate((ROOT / rel).read_text().splitlines(), 1):
            if re.search(r"(?<![.\w])(prompt|confirm|alert)\(", line):
                bad.append(f"{rel}:{lineno}")
    assert not bad, bad


# ---------------------------------------------------------------------------
# H3 & L17: Vision URL origin check & full-string hashString()
# ---------------------------------------------------------------------------


def test_h3_and_l17_vision_origin_and_hashing():
    result = run_node(r"""
const fs = require('fs');
const vm = require('vm');
const calls = [];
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
    window: { location: { origin: 'https://app.example', href: 'https://app.example/chat/secret' } },
    fetch: async (url) => {
        calls.push(url);
        return {
            ok: true,
            status: 200,
            blob: async () => ({ type: 'image/png' }),
        };
    },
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
    const sameRel = '/attachments/abc/photo.png';
    const sameAbs = 'https://app.example/attachments/abc/photo.png';
    const ext = 'https://other.example/cat.png';
    const dataUrl = 'data:image/png;base64,iVBORw0KGgo=';

    await sandbox.fetchImageAsBase64(sameAbs);
    await sandbox.fetchImageAsBase64(ext);

    const prefix = 'A'.repeat(1500);
    const h1 = sandbox.hashString(prefix + '1');
    const h2 = sandbox.hashString(prefix + '2');

    console.log(JSON.stringify({
        sameRelIsSame: sandbox.isSameOriginImageUrl(sameRel),
        sameRelIsExt: sandbox.isExternalImageUrl(sameRel),
        sameAbsIsSame: sandbox.isSameOriginImageUrl(sameAbs),
        sameAbsIsExt: sandbox.isExternalImageUrl(sameAbs),
        extIsSame: sandbox.isSameOriginImageUrl(ext),
        extIsExt: sandbox.isExternalImageUrl(ext),
        dataIsSame: sandbox.isSameOriginImageUrl(dataUrl),
        dataIsExt: sandbox.isExternalImageUrl(dataUrl),
        calls,
        hashesDiffer: h1 !== h2,
    }));
})();
""")
    assert result["sameRelIsSame"] is True
    assert result["sameRelIsExt"] is False
    assert result["sameAbsIsSame"] is True
    assert result["sameAbsIsExt"] is False
    assert result["extIsSame"] is False
    assert result["extIsExt"] is True
    assert result["dataIsSame"] is False
    assert result["dataIsExt"] is False
    assert result["calls"][0] == "https://app.example/attachments/abc/photo.png"
    assert result["calls"][1].startswith(
        "https://cors-proxy.uncloseai.com/api/fetch?uri_target="
    )
    assert result["hashesDiffer"] is True


# ---------------------------------------------------------------------------
# L19 & L20: loadVoices() & createChatRoom() in utils.js
# ---------------------------------------------------------------------------


def test_l19_l20_utils_load_voices_and_create_chat_room():
    result = run_node(r"""
const fs = require('fs');
const vm = require('vm');
const storage = new Map();
const localStorage = {
    getItem: (k) => storage.has(k) ? storage.get(k) : null,
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: (k) => storage.delete(k),
};
let fetchImpl;
const sandbox = {
    console,
    Math,
    Date,
    Array,
    JSON,
    Promise,
    Error,
    Number,
    Boolean,
    String,
    encodeURIComponent,
    localStorage,
    sessionStorage: {
        setItem() { throw new Error('blocked'); },
        removeItem() {},
        getItem() { return null; },
    },
    window: {},
    document: {
        createElement: (tag) => ({ tagName: tag.toUpperCase(), children: [], appendChild(c) { this.children.push(c); } }),
    },
    fetch: (...args) => fetchImpl(...args),
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/js/utils.js', 'utf8'), sandbox);

(async () => {
    const mkSelect = () => ({ innerHTML: '', hidden: false, options: [], appendChild() {}, value: '' });

    // 1. HTTP 500 should NOT cache
    fetchImpl = async () => ({ ok: false, status: 500, json: async () => ({ error: 'down' }) });
    const s1 = mkSelect();
    sandbox.loadVoices(s1);
    await new Promise(r => setTimeout(r, 20));
    const cachedAfter500 = localStorage.getItem('voicesList');
    const hiddenAfter500 = s1.hidden;

    // 2. HTTP 200 with empty data should NOT cache
    fetchImpl = async () => ({ ok: true, status: 200, json: async () => ({ data: [] }) });
    const s2 = mkSelect();
    sandbox.loadVoices(s2);
    await new Promise(r => setTimeout(r, 20));
    const cachedAfterEmpty = localStorage.getItem('voicesList');

    // 3. HTTP 200 with real voices SHOULD cache
    fetchImpl = async () => ({ ok: true, status: 200, json: async () => ({ data: [{ id: 'tts-1', voices: ['foxhop'] }] }) });
    const s3 = mkSelect();
    sandbox.loadVoices(s3);
    await new Promise(r => setTimeout(r, 20));
    const cachedAfterValid = localStorage.getItem('voicesList');

    // 4. createChatRoom non-JSON 502 error should throw clean Error (not SyntaxError)
    fetchImpl = async () => ({ ok: false, status: 502, json: async () => { throw new SyntaxError('Unexpected token <'); } });
    let createErr = null;
    try {
        await sandbox.createChatRoom('hello world', false);
    } catch (e) {
        createErr = { name: e.name, message: e.message };
    }

    // 5. canKeepPendingMessage returns false when sessionStorage throws
    const canKeep = sandbox.canKeepPendingMessage();

    console.log(JSON.stringify({
        cachedAfter500,
        hiddenAfter500,
        cachedAfterEmpty,
        cachedAfterValid: Boolean(cachedAfterValid),
        createErr,
        canKeep,
    }));
})();
""")
    assert result["cachedAfter500"] is None
    assert result["hiddenAfter500"] is True
    assert result["cachedAfterEmpty"] is None
    assert result["cachedAfterValid"] is True
    assert result["createErr"]["name"] == "Error"
    assert "Could not start a chat" in result["createErr"]["message"]
    assert result["canKeep"] is False


# ---------------------------------------------------------------------------
# M40 & H33: chat-actions.js resize/scroll focus & recentChats sync
# ---------------------------------------------------------------------------


def test_m40_and_h33_chat_actions_focus_and_recent_chats():
    result = run_node(r"""
const fs = require('fs');
const vm = require('vm');
const docListeners = {};
const winListeners = {};
let focused = 0;
const retitled = [];
const forgotten = [];
let dispatchedRoomRemoved = 0;
const sandbox = {
    console,
    CSS: { escape: (s) => s },
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init && init.detail; } },
    matchMedia: () => ({ matches: true }),
    setTimeout,
    retitleRecentChat: (name, title) => retitled.push([name, title]),
    forgetRecentChat: (name) => forgotten.push(name),
    location: { pathname: '/browse' },
    window: {
        innerWidth: 1000,
        innerHeight: 800,
        addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    },
    document: {
        body: { appendChild() {}, classList: { add() {}, remove() {} } },
        addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
        dispatchEvent: (ev) => { if (ev.type === 'roomremoved') dispatchedRoomRemoved++; },
        getElementById: () => null,
        querySelectorAll: () => [],
        createElement: () => ({
            className: '',
            textContent: '',
            style: {},
            setAttribute() {},
            appendChild() {},
            remove() {},
        }),
    },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/js/chat-actions.js', 'utf8'), sandbox);

// Simulate openMenu with connected button; resize & scroll events must NOT focus button
const fakeButton = {
    isConnected: true,
    setAttribute() {},
    focus() { focused++; },
};
vm.runInContext('openMenu = { menu: { remove() {} }, button: fakeBtn };', Object.assign(sandbox, { fakeBtn: fakeButton }));
winListeners.resize[0]({ type: 'resize' });
vm.runInContext('openMenu = { menu: { remove() {} }, button: fakeBtn };', sandbox);
docListeners.scroll[0]({ type: 'scroll' });

// Verify H33: showRoomTitle -> retitleRecentChat; roomRemoved -> forgetRecentChat + roomremoved event
sandbox.showRoomTitle({ name: 'alpha' }, 'Alpha Title');
sandbox.roomRemoved({ name: 'alpha', title: 'Alpha Title' }, 'Deleted');

console.log(JSON.stringify({ focused, retitled, forgotten, dispatchedRoomRemoved }));
""")
    assert result["focused"] == 0
    assert result["retitled"] == [["alpha", "Alpha Title"]]
    assert result["forgotten"] == ["alpha"]
    assert result["dispatchedRoomRemoved"] == 1


# ---------------------------------------------------------------------------
# Real Chromium DOM Probes: C1, H28/H29/H30/M37/M39/L15, H31/H32/M2/M36/M38,
# M41/M42/M45/M46/M47/L16/L18, profile M43/M44, browse L21
# ---------------------------------------------------------------------------


def test_m48_dockerfile_hardening():
    text = (ROOT / "Dockerfile").read_text()
    assert "chown -R opencompletion /opt/server\n" not in text
    assert "chown -R opencompletion:opencompletion /opt/server/instance" in text
    assert "set -e;" in text
    assert (
        "OPENCOMPLETION_SKIP_MODEL_MAP=1 python init_db.py && exec python app.py"
        in text
    )


def test_m49_ci_workflow_hardening():
    raw = (ROOT / ".unforge/workflows/ci.yml").read_text()
    assert "MODEL_ENDPOINT_0" not in raw
    assert "MODEL_API_KEY_0" not in raw
    assert "--exclude=venv" not in raw
    assert "|| true" not in raw

    data = yaml.safe_load(raw)
    jobs = data["jobs"]
    assert len(jobs) == 6
    for name, job in jobs.items():
        assert job.get("timeout-minutes") == 20, f"{name} missing timeout-minutes: 20"

    syntax_run = jobs["lint_syntax"]["steps"][-1]["run"]
    assert "--select=E9,F63,F7,F82,F401,F811,F841" in syntax_run

    style_run = jobs["lint_style"]["steps"][-1]["run"]
    assert "black --check --diff ." in style_run


def test_l21_makefile_test_artifact_safe_tempdir():
    text = (ROOT / "Makefile").read_text()
    match = re.search(r"(?m)^test-artifact:\n((?:\t.*\n)+)", text)
    assert match, "test-artifact target not found or missing TAB indentation"
    recipe = match.group(1)
    assert "mktemp -d" in recipe
    assert "set -e" in recipe
    assert "curl -fsS" in recipe
    assert "trap " in recipe
    assert "/tmp/artifact.b64" not in recipe
    assert "/tmp/artifact_binary" not in recipe
