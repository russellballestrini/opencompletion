"""Chromium functional regression tests for Worker 6 frontend audit fixes."""

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _run_chromium_probe(
    html: str, probe: str, tmp_path: Path, width: int = 1280
) -> str:
    func_dir = str(ROOT / "tests" / "functional")
    if func_dir not in sys.path:
        sys.path.insert(0, func_dir)
    from browser import run_probe

    out = run_probe(
        html, probe, tmp_path, width, extra_flags=["--force-prefers-reduced-motion"]
    )
    match = re.search(r'data-probe="([^"]*)"', out)
    verdict = match.group(1) if match else "no verdict"
    assert verdict == "passed", verdict
    return out


@pytest.fixture
def chat_client(test_app):
    from models import Room, db

    if not Room.query.filter_by(name="audit-room").first():
        db.session.add(Room(name="audit-room"))
        db.session.commit()
    return test_app.test_client()


def test_c1_restore_math_blocks_attribute_xss_in_chromium(chat_client, tmp_path):
    html = chat_client.get("/chat/audit-room").get_data(as_text=True)
    probe = r"""
<script>
window.addEventListener('load', () => {
    const problems = [];
    const check = (ok, name) => { if (!ok) problems.push(name); };
    window.__xss = 0;

    // 1. Math inside image alt attribute must NEVER break out of alt="..." or inject handlers
    const payload1 = '![$x$ onerror="window.__xss=1"](https://example.com/a.png)';
    testSocket.deliver('chat_message', {id: 501, username: 'eve', content: payload1});
    const m1 = document.querySelector('#message-501 .message-content');
    const img1 = m1.querySelector('img');
    check(Boolean(img1), 'image still rendered');
    check(!img1.hasAttribute('onerror'), 'no onerror attribute injected');
    check(!m1.querySelector('.katex'), 'math inside attribute is not expanded to KaTeX DOM');
    check(window.__xss === 0, 'no XSS executed for img alt');

    // 2. Math inside link title/href attribute must NEVER mutate attributes
    const payload2 = '[link](https://example.com "$a+b$ onmouseover=window.__xss=2")';
    testSocket.deliver('chat_message', {id: 502, username: 'eve', content: payload2});
    const m2 = document.querySelector('#message-502 .message-content');
    const link2 = m2.querySelector('a');
    check(Boolean(link2) && !link2.hasAttribute('onmouseover'), 'no onmouseover attribute injected on link');
    check(!m2.querySelector('.katex'), 'math inside link title not expanded');
    check(window.__xss === 0, 'no XSS executed for link title');

    // 3. Raw HTML img with math in alt/title
    const payload3 = '<img src="https://example.com/b.png" alt="$\\alpha$" title="$\\beta$">';
    testSocket.deliver('chat_message', {id: 503, username: 'eve', content: payload3});
    const m3 = document.querySelector('#message-503 .message-content');
    const img3 = m3.querySelector('img');
    check(Boolean(img3) && !m3.querySelector('.katex'), 'raw HTML img attributes untouched by restoreMath');

    // 4. Normal math in text node still typesets cleanly, and code nodes stay untouched
    const payload4 = 'Inline $x^2 + 1$ and code `$y^2$`';
    testSocket.deliver('chat_message', {id: 504, username: 'ada', content: payload4});
    const m4 = document.querySelector('#message-504 .message-content');
    check(m4.querySelectorAll('.katex').length === 1, 'normal inline math renders once');
    check(m4.querySelector('code').textContent === '$y^2$', 'code keeps literal dollars');

    // 5. Direct restoreMath call restores raw text (not KaTeX) in <code>/<pre> and attributes
    const direct = restoreMath('<p>mathxabc123n0x</p><pre><code>mathxabc123n0x</code></pre><img alt="mathxabc123n0x">', {
        key: 'mathxabc123',
        found: [{ tex: 'x+1', display: false, whole: '$x+1$' }]
    });
    const tpl = document.createElement('template');
    tpl.innerHTML = direct;
    check(tpl.content.querySelectorAll('p .katex').length === 1, 'direct restoreMath renders in <p>');
    check(tpl.content.querySelector('pre code').textContent === '$x+1$', 'direct restoreMath restores raw text in <pre><code>');
    check(tpl.content.querySelector('img').getAttribute('alt') === '$x+1$', 'direct restoreMath restores raw text in img alt');
    check(!tpl.content.querySelector('pre code .katex'), 'no KaTeX inside <pre><code>');

    document.body.dataset.probe = problems.length ? 'failed: ' + problems.join('; ') : 'passed';
});
</script>
"""
    _run_chromium_probe(html, probe, tmp_path)


def test_h31_h32_m2_m36_m38_message_dom_integrity_in_chromium(chat_client, tmp_path):
    html = chat_client.get("/chat/audit-room").get_data(as_text=True)
    probe = r"""
<script>
window.addEventListener('load', () => {
    const problems = [];
    const check = (ok, name) => { if (!ok) problems.push(name); };

    // H31 + M36: editMessage preserves live DOM listeners in DocumentFragment;
    // cancelEdit restores them; message_updated recovers .message-tools & exits edit mode.
    testSocket.deliver('previous_messages', {
        id: 10,
        username: 'qwen',
        from_model: true,
        content: 'Here is code:\n\n```python\nprint(1)\n```',
        tools: [{
            tool: 'sandbox_shell',
            label: 'ls',
            where: 'sandbox',
            asker: 'ada',
            status: 'done',
            at: 0,
            detail: { language: 'bash', input: 'ls', stdout: 'file.txt' }
        }]
    });
    const msg10 = document.getElementById('message-10');
    const content10 = msg10.querySelector('.message-content');
    // M38: dressCodeBlocks must NOT add .code-block-button-container or .line-numbers-rows inside .message-tools
    check(!content10.querySelector('.message-tools .code-block-button-container'), 'M38: no code buttons inside .message-tools');
    check(!content10.querySelector('.message-tools .line-numbers-rows'), 'M38: no line numbers inside .message-tools');
    // Also check redrawWords does not add them
    redrawWords(content10, content10.dataset.rawMarkdown);
    check(!content10.querySelector('.message-tools .code-block-button-container'), 'M38: redrawWords adds no code buttons inside .message-tools');
    check(!content10.querySelector('.message-tools .line-numbers-rows'), 'M38: redrawWords adds no line numbers inside .message-tools');

    // Attach a custom listener onto a node inside .message-tools to prove live node survives edit+cancel
    const toolList = content10.querySelector('.message-tools');
    let toolClicked = 0;
    toolList.addEventListener('click', () => { toolClicked++; });
    msg10.querySelector('.edit-button').click();
    check(Boolean(content10._savedNodes), 'H31: editMessage saves DocumentFragment');
    check(!content10.dataset.originalHtml, 'H31: does not serialize originalHtml');
    // Cancel edit -> live node & listener restored
    msg10.querySelector('.edit-button').click();
    check(content10.querySelector('.message-tools') === toolList, 'H31: exact live .message-tools node restored');
    toolList.dispatchEvent(new Event('click'));
    check(toolClicked === 1, 'H31: event listener on restored node still works');

    // M36: enter edit mode, then receive remote message_updated -> tools recovered & edit mode exited
    msg10.querySelector('.edit-button').click();
    check(Boolean(msg10.querySelector('.save-button')), 'entered edit mode');
    testSocket.deliver('message_updated', { message_id: 10, username: 'qwen', content: 'Updated reply' });
    check(content10.querySelector('.message-tools') === toolList, 'M36: .message-tools recovered from _savedNodes on message_updated');
    check(!msg10.querySelector('.save-button') && !msg10.querySelector('.resend-button'), 'M36: save/resend buttons removed on message_updated');
    check(msg10.querySelector('.edit-button').textContent === 'Edit', 'M36: edit button text restored');
    check(!content10._savedNodes, 'M36: _savedNodes cleaned up');

    // H32: duplicate chat_message replaces in place; showStoredMessage removes deleted line,
    // inserts in ID order, and re-renders if rawMarkdown changed
    testSocket.deliver('chat_message', { id: 20, username: 'ada', content: 'first copy' });
    testSocket.deliver('chat_message', { id: 20, username: 'ada', content: 'second copy' });
    check(document.querySelectorAll('#message-20').length === 1, 'H32: no duplicate message-20 on repeated chat_message');
    check(document.querySelector('#message-20 .message-content').dataset.rawMarkdown === 'second copy', 'H32: updated in place');

    testSocket.deliver('chat_message', { id: 22, username: 'ada', content: 'twenty-two' });
    testSocket.deliver('message_deleted', { message_id: 21, username: 'ada', deleted_by: 'ada', restorable: true });
    check(Boolean(document.getElementById('deleted-21')), 'deleted-21 present');
    testSocket.deliver('previous_messages', { id: 21, username: 'ada', content: 'twenty-one' });
    check(!document.getElementById('deleted-21'), 'H32: showStoredMessage removed #deleted-21');
    const order = [...document.getElementById('chat').children]
        .filter(el => /^message-(20|21|22)$/.test(el.id)).map(el => el.id).join(',');
    check(order === 'message-20,message-21,message-22', 'H32: showStoredMessage placed message-21 in ID order: ' + order);
    testSocket.deliver('previous_messages', { id: 21, username: 'ada', content: 'twenty-one edited offline' });
    check(document.querySelector('#message-21 .message-content').dataset.rawMarkdown === 'twenty-one edited offline', 'H32: showStoredMessage re-rendered changed content');

    // M2: deleted streaming message is NOT resurrected by late message_chunk or tool_activity
    testSocket.deliver('message_chunk', { id: 30, content: 'hello ', model_name: 'qwen' });
    check(Boolean(document.getElementById('message-30')), 'streamed message-30 created');
    testSocket.deliver('message_deleted', { message_id: 30, username: 'qwen', deleted_by: 'ada', restorable: true });
    check(!document.getElementById('message-30'), 'message-30 removed');
    testSocket.deliver('message_chunk', { id: 30, content: 'late chunk', model_name: 'qwen' });
    testSocket.deliver('tool_activity', { id: 30, tool: 'web_search', label: 'late', where: 'server', status: 'done' });
    check(!document.getElementById('message-30'), 'M2: late chunk & tool_activity did not resurrect message-30');
    // Once restored, it can appear again
    testSocket.deliver('message_restored', { id: 30, username: 'qwen', from_model: true, content: 'restored reply' });
    check(Boolean(document.getElementById('message-30')), 'M2: message_restored brings message-30 back');

    document.body.dataset.probe = problems.length ? 'failed: ' + problems.join('; ') : 'passed';
});
</script>
"""
    _run_chromium_probe(html, probe, tmp_path)


def test_h28_h29_h30_m37_m39_l15_tts_and_video_in_chromium(chat_client, tmp_path):
    html = chat_client.get("/chat/audit-room").get_data(as_text=True)
    probe = r"""
<script>
window.addEventListener('load', async () => {
    const problems = [];
    const check = (ok, name) => { if (!ok) problems.push(name); };

    // Populate voice picker so speakText/speakTextQueued have a voice
    const voiceSelect = document.getElementById('voice-select');
    const opt = document.createElement('option');
    opt.value = 'tts-1:foxhop';
    opt.textContent = 'foxhop';
    voiceSelect.appendChild(opt);
    voiceSelect.value = 'tts-1:foxhop';

    // M37: code-only message returns empty speakableText (never falls back to code/buttons)
    testSocket.deliver('chat_message', { id: 40, username: 'qwen', content: '```python\nprint("secret code")\n```', from_model: true });
    const spokenCodeOnly = speakableText('print("secret code") Copy Run', 40);
    check(spokenCodeOnly.trim() === '', 'M37: code-only DOM returns empty speakableText: ' + JSON.stringify(spokenCodeOnly));

    let fetchCount = 0;
    const abortedSignals = [];
    let pendingFetchReject = null;
    window.fetch = (url, opts) => {
        fetchCount++;
        if (opts && opts.signal) {
            opts.signal.addEventListener('abort', () => abortedSignals.push(url));
        }
        return new Promise((resolve, reject) => {
            pendingFetchReject = reject;
            if (opts && opts.signal) {
                opts.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
            }
        });
    };

    // M37: speakText & speakTextQueued skip fetch when cleanText is empty
    const btn40 = document.createElement('button');
    btn40.textContent = 'Play';
    await speakText('```python\nprint(1)\n```', btn40, 40);
    await speakTextQueued('```python\nprint(1)\n```', btn40, 40);
    check(fetchCount === 0, 'M37: empty cleanText never calls fetch: ' + fetchCount);

    // H30: summaryPlayButton uses onclick property, not addEventListener
    const fakeLine = document.createElement('li');
    fakeLine.dataset.summary = 'All tests passed.';
    const sumBtn = summaryPlayButton(fakeLine);
    check(typeof sumBtn.onclick === 'function', 'H30: summaryPlayButton sets button.onclick');

    // H28: cancelling queued playback aborts in-flight fetch & settles speakTextQueued promise
    testSocket.deliver('chat_message', { id: 41, username: 'qwen', content: 'Hello world from TTS test.', from_model: true });
    const btn41 = document.createElement('button');
    btn41.textContent = 'Queued';
    const queuedPromise = speakTextQueued('Hello world from TTS test.', btn41, 41);
    await new Promise(r => setTimeout(r, 10));
    check(fetchCount === 1, 'H28: fetch started');
    cancelQueuedPlayback();
    await queuedPromise;
    check(abortedSignals.length === 1, 'H28: in-flight fetch was aborted on cancel');
    check(btn41.textContent === 'Play' && !btn41.disabled, 'H28: button reset after cancel');

    // H28 via toggleAudioPlayback stopping currentQueuedAudio
    const fakeBlob = new Blob([new Uint8Array([1, 2, 3])], { type: 'audio/mpeg' });
    audioCache['41-tts-1:foxhop'] = { blob: fakeBlob };
    const revokedUrls = [];
    const origCreate = URL.createObjectURL.bind(URL);
    const origRevoke = URL.revokeObjectURL.bind(URL);
    let urlCounter = 0;
    URL.createObjectURL = () => 'blob:test-' + (++urlCounter);
    URL.revokeObjectURL = (u) => revokedUrls.push(u);

    const OrigAudio = window.Audio;
    window.Audio = class {
        constructor(src) {
            this.src = src;
            this.paused = true;
            this.ended = false;
            this.currentTime = 0;
            this._listeners = {};
        }
        addEventListener(ev, fn) { (this._listeners[ev] = this._listeners[ev] || []).push(fn); }
        play() { this.paused = false; if (this.onplay) this.onplay(); return Promise.resolve(); }
        pause() { this.paused = true; if (this.onpause) this.onpause(); }
    };

    const qPromise2 = speakTextQueued('Hello world from TTS test.', btn41, 41);
    await new Promise(r => setTimeout(r, 10));
    check(currentQueuedAudio !== null, 'H28: cached queued audio playing');
    const otherAudio = new window.Audio('blob:other');
    const otherBtn = document.createElement('button');
    toggleAudioPlayback(otherAudio, otherBtn);
    await qPromise2;
    check(currentQueuedAudio === null, 'H28: toggleAudioPlayback settled queued promise & cleared currentQueuedAudio');
    check(revokedUrls.length >= 1, 'L15: replaced replay blob URL revoked');

    // M39 + H29 + L15: MSE appendBuffer failure clears queue & rejects streamingComplete;
    // MediaSource URL revoked on sourceopen; paused audio never auto-unpauses.
    const OrigMS = window.MediaSource;
    let msInstance = null;
    window.MediaSource = class {
        static isTypeSupported() { return true; }
        constructor() { this.readyState = 'open'; this._ev = {}; msInstance = this; }
        addEventListener(ev, fn) { (this._ev[ev] = this._ev[ev] || []).push(fn); }
        addSourceBuffer() {
            return {
                mode: '',
                addEventListener() {},
                appendBuffer() { throw new Error('QuotaExceededError'); }
            };
        }
        endOfStream() { this.readyState = 'ended'; }
    };
    let readCalls = 0;
    window.fetch = async () => ({
        ok: true,
        status: 200,
        body: {
            getReader: () => ({
                read: async () => {
                    readCalls++;
                    if (readCalls === 1) return { done: false, value: new Uint8Array(2048) };
                    return { done: true };
                },
                cancel: async () => {}
            })
        }
    });
    const beforeRevokes = revokedUrls.length;
    const streamRes = await fetchTTSStreaming('hello', 'tts-1', 'foxhop');
    // Fire sourceopen -> revokes MediaSource URL, hits appendBuffer error -> streamingComplete rejects promptly
    msInstance._ev.sourceopen.forEach(fn => fn());
    let streamErr = null;
    try {
        await streamRes.streamingComplete;
    } catch (e) {
        streamErr = e.message;
    }
    check(streamErr === 'QuotaExceededError', 'M39: MSE appendBuffer error rejected streamingComplete: ' + streamErr);
    check(revokedUrls.length > beforeRevokes, 'L15: MediaSource URL revoked on sourceopen');

    // H29: verify paused audio does NOT auto-unpause on second chunk
    let playCalls = 0;
    let sbListeners = {};
    window.Audio = class {
        constructor(src) {
            this.src = src;
            this.paused = true;
            this.ended = false;
            this.currentTime = 0;
            this._listeners = {};
        }
        addEventListener(ev, fn) { (this._listeners[ev] = this._listeners[ev] || []).push(fn); }
        play() {
            playCalls++;
            this.paused = false;
            (this._listeners.play || []).forEach(fn => fn());
            return Promise.resolve();
        }
        pause() { this.paused = true; }
    };
    window.MediaSource = class {
        static isTypeSupported() { return true; }
        constructor() { this.readyState = 'open'; this._ev = {}; msInstance = this; }
        addEventListener(ev, fn) { (this._ev[ev] = this._ev[ev] || []).push(fn); }
        addSourceBuffer() {
            return {
                mode: '',
                addEventListener(ev, fn) { (sbListeners[ev] = sbListeners[ev] || []).push(fn); },
                appendBuffer() { setTimeout(() => (sbListeners.updateend || []).forEach(fn => fn()), 0); }
            };
        }
        endOfStream() { this.readyState = 'ended'; }
    };
    let chunkIdx = 0;
    let streamAudioRef = null;
    window.fetch = async () => ({
        ok: true,
        status: 200,
        body: {
            getReader: () => ({
                read: async () => {
                    chunkIdx++;
                    if (chunkIdx === 1) return { done: false, value: new Uint8Array(2048) };
                    if (chunkIdx === 2) {
                        // Simulate user pausing between chunk 1 and chunk 2
                        streamAudioRef.pause();
                        return { done: false, value: new Uint8Array(2048) };
                    }
                    return { done: true };
                },
                cancel: async () => {}
            })
        }
    });
    const streamRes2 = await fetchTTSStreaming('hello two chunks', 'tts-1', 'foxhop');
    streamAudioRef = streamRes2.audio;
    msInstance._ev.sourceopen.forEach(fn => fn());
    await streamRes2.streamingComplete;
    check(playCalls === 1 && streamAudioRef.paused === true, 'H29: paused streaming audio was not auto-unpaused (playCalls=' + playCalls + ')');

    // L15: Video artifact viewer revokes Blob URL when closed
    const item = document.createElement('div');
    document.body.appendChild(item);
    const revBeforeVid = revokedUrls.length;
    await viewArtifact({ content_base64: btoa('fake-video'), mime_type: 'video/mp4' }, item, false, true);
    check(Boolean(item.querySelector('.artifact-viewer')), 'video viewer opened');
    await viewArtifact({ content_base64: btoa('fake-video'), mime_type: 'video/mp4' }, item, false, true);
    check(!item.querySelector('.artifact-viewer'), 'video viewer closed');
    check(revokedUrls.length === revBeforeVid + 1, 'L15: video viewer Blob URL revoked on close');

    window.MediaSource = OrigMS;
    window.Audio = OrigAudio;
    URL.createObjectURL = origCreate;
    URL.revokeObjectURL = origRevoke;
    document.body.dataset.probe = problems.length ? 'failed: ' + problems.join('; ') : 'passed';
});
</script>
"""
    _run_chromium_probe(html, probe, tmp_path)


def test_l16_l18_m41_m42_m46_m47_chat_and_dialog_fixes_in_chromium(
    chat_client, tmp_path
):
    html = chat_client.get("/chat/audit-room").get_data(as_text=True)
    probe = r"""
<script>
window.addEventListener('load', async () => {
    const problems = [];
    const check = (ok, name) => { if (!ok) problems.push(name); };

    // L16: joined emits get_activity_status
    testSocket.deliver('joined', {});
    check(testSocket.sent.some(([e, d]) => e === 'get_activity_status' && d.room_name === 'audit-room'),
        'L16: joined re-emits get_activity_status');

    // L16: activity_choices targets last stored System message even when user/processing messages follow
    testSocket.deliver('chat_message', { id: 60, username: 'System', content: 'Question 1' });
    testSocket.deliver('chat_message', { id: 'processing-1', content: 'Processing...' });
    testSocket.deliver('activity_choices', { choices: [{ id: 'a', text: 'Alpha' }], multiple: false });
    check(Boolean(document.querySelector('#message-60 .activity-choices')), 'L16: choices attached to stored System message-60');
    check(!document.querySelector('#message-processing-1 .activity-choices'), 'L16: choices not attached to processing placeholder');

    // M46: askDialog ignores backdrop click if mousedown started inside dialog;
    // Escape on open dialog does NOT close drawer or auth modal.
    openDrawer('rooms');
    document.getElementById('auth-modal').hidden = false;
    const asked = askText({ title: 'Rename', label: 'Title', value: 'hello' });
    const dlg = document.querySelector('dialog.ask-dialog');
    const field = dlg.querySelector('input');
    // Simulate drag from inside input out to backdrop
    field.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    dlg.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    check(dlg.open && dlg.isConnected, 'M46: drag from input to backdrop did not dismiss dialog');
    // Escape keydown while dialog is open should NOT close drawer or auth-modal
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    check(document.body.dataset.drawer === 'rooms', 'M46: Escape ignored by drawer while dialog[open]');
    check(document.getElementById('auth-modal').hidden === false, 'M46: Escape ignored by auth-modal while dialog[open]');
    // Real backdrop mousedown + click dismisses
    dlg.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    dlg.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    check(await asked === null, 'M46: genuine backdrop click resolves null');
    // Now with no dialog open, Escape closes drawer & auth-modal
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    check(!document.body.dataset.drawer && document.getElementById('auth-modal').hidden === true, 'M46: Escape works once dialog closes');

    // L18: keepDraft does not re-persist draft on pagehide after storage removal / draftsforgotten
    const box = document.getElementById('message');
    box.value = 'sensitive unsent draft';
    box.dispatchEvent(new Event('input'));
    check(localStorage.getItem('draft:room:audit-room') === 'sensitive unsent draft', 'draft saved');
    forgetDrafts();
    window.dispatchEvent(new Event('pagehide'));
    check(localStorage.getItem('draft:room:audit-room') === null, 'L18: forgetDrafts prevents pagehide from re-persisting draft');

    // Also test cross-tab StorageEvent
    box.value = 'another draft';
    box.dispatchEvent(new Event('input'));
    localStorage.removeItem('draft:room:audit-room');
    window.dispatchEvent(new StorageEvent('storage', { key: 'draft:room:audit-room', newValue: null }));
    window.dispatchEvent(new Event('pagehide'));
    check(localStorage.getItem('draft:room:audit-room') === null, 'L18: cross-tab storage event prevents pagehide re-persist');

    // M47: uploadAll locks removals/additions during upload
    const form = document.createElement('form');
    form.innerHTML = '<input type="file" class="composer-file-input"><button type="button" data-attach></button><button type="button" data-mic></button><textarea></textarea>';
    document.body.appendChild(form);
    const tools = composerTools(form, form.querySelector('textarea'));
    const f1 = new File(['hello'], 'one.txt', { type: 'text/plain' });
    const f2 = new File(['world'], 'two.txt', { type: 'text/plain' });
    const dt = new DataTransfer();
    dt.items.add(f1);
    form.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, bubbles: true }));
    let resolveUpload;
    window.fetch = () => new Promise(r => {
        resolveUpload = () => r(new Response(JSON.stringify({ filename: 'one.txt', url: '/attachments/1/one.txt', size: 5, is_image: false }), { status: 200 }));
    });
    const up = tools.uploadAll('audit-room');
    await new Promise(r => setTimeout(r, 10));
    const remBtn = form.querySelector('.composer-file button');
    check(remBtn && remBtn.disabled === true, 'M47: remove button disabled during uploadAll');
    const dt2 = new DataTransfer();
    dt2.items.add(f2);
    form.dispatchEvent(new DragEvent('drop', { dataTransfer: dt2, bubbles: true }));
    check(form.querySelectorAll('.composer-file').length === 1, 'M47: new files ignored while uploadAll is in flight');
    resolveUpload();
    const md = await up;
    check(md.includes('one\\.txt'), 'M47: uploadAll completed with snapshot');

    // M41: MediaRecorder starting guard & error track cleanup
    let gumCalls = 0;
    let stoppedTracks = 0;
    let resolveGum;
    Object.defineProperty(navigator, 'mediaDevices', {
        configurable: true,
        value: {
            getUserMedia: () => {
                gumCalls++;
                return new Promise(r => {
                    resolveGum = () => r({ getTracks: () => [{ stop: () => { stoppedTracks++; } }] });
                });
            }
        }
    });
    window.MediaRecorder = class {
        constructor() { throw new Error('unsupported codec'); }
    };
    const mic = form.querySelector('[data-mic]');
    mic.click();
    mic.click(); // second click while getUserMedia pending must be ignored
    check(gumCalls === 1, 'M41: concurrent getUserMedia prevented by starting guard');
    resolveGum();
    await new Promise(r => setTimeout(r, 20));
    check(stoppedTracks === 1, 'M41: tracks stopped when MediaRecorder constructor throws');

    document.body.dataset.probe = problems.length ? 'failed: ' + problems.join('; ') : 'passed';
});
</script>
"""
    _run_chromium_probe(html, probe, tmp_path)


def test_m45_auth_inflight_guards_in_chromium(test_app, tmp_path):
    html = test_app.test_client().get("/auth").get_data(as_text=True)
    probe = r"""
<script>
window.addEventListener('load', async () => {
    const problems = [];
    const check = (ok, name) => { if (!ok) problems.push(name); };
    let requests = 0;
    let release;
    window.fetch = () => {
        requests++;
        return new Promise(r => {
            release = (payload) => r(new Response(JSON.stringify(payload), { status: 200 }));
        });
    };
    document.getElementById('auth-email').value = 'ada@example.test';
    const sendBtn = document.querySelector('#auth-step-email button');
    const p1 = sendOTP();
    const p2 = sendOTP(); // duplicate call while in flight
    check(sendBtn.disabled === true, 'M45: sendOTP disables button while in flight');
    check(requests === 1, 'M45: sendOTP ignores duplicate concurrent call');
    release({ ok: true });
    await Promise.all([p1, p2]);
    check(sendBtn.disabled === false, 'M45: sendOTP re-enables button after completion');

    document.getElementById('auth-otp').value = '123456';
    const verifyBtn = document.querySelector('#auth-step-otp button');
    const v1 = verifyOTP();
    const v2 = verifyOTP();
    check(verifyBtn.disabled === true && requests === 2, 'M45: verifyOTP guards concurrent calls & disables button');
    release({ needs_display_name: true });
    await Promise.all([v1, v2]);
    check(verifyBtn.disabled === false, 'M45: verifyOTP re-enables button');

    document.getElementById('auth-display-name').value = 'ada_lovelace';
    const claimBtn = document.querySelector('#auth-step-name button');
    const c1 = claimName();
    const c2 = claimName();
    check(claimBtn.disabled === true && requests === 3, 'M45: claimName guards concurrent calls & disables button');
    release({ user: { display_name: 'ada_lovelace' } });
    await Promise.all([c1, c2]);
    check(claimBtn.disabled === false, 'M45: claimName re-enables button');

    document.body.dataset.probe = problems.length ? 'failed: ' + problems.join('; ') : 'passed';
});
</script>
"""
    _run_chromium_probe(html, probe, tmp_path)


def test_m43_and_m44_profile_page_fixes_in_chromium(test_app, tmp_path):
    from models import User, db

    client = test_app.test_client()
    # M43: guest profile handles localStorage throwing cleanly with user feedback
    guest_html = client.get("/profile").get_data(as_text=True)
    guest_probe = r"""
<script>
window.addEventListener('load', () => {
    const problems = [];
    const check = (ok, name) => { if (!ok) problems.push(name); };
    Storage.prototype.setItem = () => { throw new DOMException('QuotaExceededError'); };
    Storage.prototype.removeItem = () => { throw new DOMException('SecurityError'); };
    document.getElementById('new-guest-username').value = 'guest_ada';
    document.getElementById('guest-username-form').dispatchEvent(new Event('submit', { cancelable: true }));
    const msg = document.getElementById('guest-message');
    check(msg.classList.contains('alert-error') && msg.textContent.includes('storage'), 'M43: save shows storage error: ' + msg.textContent);
    document.getElementById('clear-guest-btn').click();
    check(msg.classList.contains('alert-error') && msg.textContent.includes('storage'), 'M43: clear shows storage error: ' + msg.textContent);
    document.body.dataset.probe = problems.length ? 'failed: ' + problems.join('; ') : 'passed';
});
</script>
"""
    _run_chromium_probe(guest_html, guest_probe, tmp_path)

    # M44: signed-in profile ignores stale /api/check-username responses & checks response.ok
    user = User.query.filter_by(email="m44@example.test").first()
    if not user:
        user = User(email="m44@example.test", display_name="initial_name")
        db.session.add(user)
        db.session.commit()
    with client.session_transaction() as sess:
        sess["user_id"] = user.id
    signed_html = client.get("/profile").get_data(as_text=True)
    signed_probe = r"""
<script>
window.addEventListener('load', async () => {
    const problems = [];
    const check = (ok, name) => { if (!ok) problems.push(name); };
    const resolvers = [];
    window.fetch = (url) => new Promise(resolve => resolvers.push({ url, resolve }));
    const inp = document.getElementById('new-username');
    const btn = document.getElementById('update-username-btn');
    const ind = document.getElementById('availability-indicator');

    // Type first name, wait for debounce so request #1 starts
    inp.value = 'first_choice';
    inp.dispatchEvent(new Event('input'));
    await new Promise(r => setTimeout(r, 550));
    check(resolvers.length === 1, 'first check started');

    // Change input BEFORE request #1 resolves, wait for request #2
    inp.value = 'second_choice';
    inp.dispatchEvent(new Event('input'));
    await new Promise(r => setTimeout(r, 550));
    check(resolvers.length === 2, 'second check started');

    // Resolve request #1 (stale) as available -> MUST be ignored!
    resolvers[0].resolve(new Response(JSON.stringify({ available: true }), { status: 200 }));
    await new Promise(r => setTimeout(r, 20));
    check(btn.disabled === true, 'M44: stale available response did not enable submit button');

    // Resolve request #2 with HTTP 500 -> MUST show error & keep button disabled
    resolvers[1].resolve(new Response(JSON.stringify({ available: true }), { status: 500 }));
    await new Promise(r => setTimeout(r, 20));
    check(btn.disabled === true && ind.textContent.includes('Could not check'), 'M44: non-OK response treated as error: ' + ind.textContent);

    document.body.dataset.probe = problems.length ? 'failed: ' + problems.join('; ') : 'passed';
});
</script>
"""
    _run_chromium_probe(signed_html, signed_probe, tmp_path)


def test_l21_browse_updates_counts_and_empty_state_on_roomremoved(test_app, tmp_path):
    from models import Room, User, db

    client = test_app.test_client()
    user = User.query.filter_by(email="browse_l21@example.test").first()
    if not user:
        user = User(email="browse_l21@example.test", display_name="browse_l21")
        db.session.add(user)
        db.session.commit()
    if not Room.query.filter_by(name="only-solo-room").first():
        db.session.add(Room(name="only-solo-room", is_private=True, owner_id=user.id))
        db.session.commit()
    with client.session_transaction() as sess:
        sess["user_id"] = user.id
    html = client.get("/browse?show=solo").get_data(as_text=True)
    probe = r"""
<script>
window.addEventListener('load', () => {
    const problems = [];
    const check = (ok, name) => { if (!ok) problems.push(name); };
    const soloBadge = document.querySelector('.segmented-option[data-show="solo"] .segmented-count');
    const empty = document.getElementById('rooms-empty');
    check(soloBadge.textContent.trim() === '1', 'starts with 1 solo room: ' + soloBadge.textContent);
    check(empty.hidden === true, 'empty state initially hidden');

    // Trigger roomRemoved directly (reduced motion removes synchronously & dispatches roomremoved)
    roomRemoved({ name: 'only-solo-room', title: 'only-solo-room' }, 'Deleted');
    check(soloBadge.textContent.trim() === '0', 'L21: solo badge updated to 0: ' + soloBadge.textContent);
    check(empty.hidden === false, 'L21: empty state shown after last room removed');

    document.body.dataset.probe = problems.length ? 'failed: ' + problems.join('; ') : 'passed';
});
</script>
"""
    _run_chromium_probe(html, probe, tmp_path)


def test_m42_restored_multiline_draft_autosizes_on_home(test_app, tmp_path):
    html = test_app.test_client().get("/").get_data(as_text=True)
    probe = r"""
<script>
localStorage.setItem('draft:home', 'line1\nline2\nline3\nline4\nline5');
</script>
<script>
window.addEventListener('load', () => {
    const problems = [];
    const check = (ok, name) => { if (!ok) problems.push(name); };
    const box = document.getElementById('composer-input');
    check(box.value.includes('line5'), 'draft restored');
    check(Boolean(box.style.height && box.style.height !== 'auto'), 'M42: restored multiline draft sized textarea on load: ' + box.style.height);
    document.body.dataset.probe = problems.length ? 'failed: ' + problems.join('; ') : 'passed';
});
</script>
"""
    # Inject localStorage seed before scripts run, and load check at end
    seed = "<script>localStorage.setItem('draft:home', 'line1\\nline2\\nline3\\nline4\\nline5');</script>"
    seeded_html = html.replace("<head>", "<head>" + seed, 1)
    check_probe = probe.split("</script>", 1)[1]
    _run_chromium_probe(seeded_html, check_probe, tmp_path)


# ---------------------------------------------------------------------------
# M48, M49, L21(Makefile): Infrastructure hardening
# ---------------------------------------------------------------------------
