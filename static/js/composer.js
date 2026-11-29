// Our composer's tools, shared by home & chat (_composer_tools.html):
// attach files (pick, drop or paste; uploaded on send, each within our
// limit) & speak instead of typing (recorded here, transcribed by our
// speech service, never a browser vendor's).
//
// const tools = composerTools(form, textarea);
// tools.hasFiles(); await tools.uploadAll(roomName) -> markdown to send.

function formatSize(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// How a sent file reads in a message: images show, other files link.
// Names are markdown-escaped so a file can't inject a link or markup.
function attachmentMarkdown(file) {
    const name = String(file.filename).replace(/([\\`*_{}\[\]()#+\-.!<>|~])/g, '\\$1');
    // Spaces & parentheses in a name would end a markdown link early.
    const url = encodeURI(file.url).replace(/\(/g, '%28').replace(/\)/g, '%29');
    return file.is_image
        ? `![${name}](${url})`
        : `[📎 ${name} · ${formatSize(file.size)}](${url})`;
}

// A draft per place (fox, 2026-11-02): what's typed in a composer outlives
// a refresh, in localStorage under its own key (home: draft:home, a room:
// draft:room:<name>), so one place's draft never shows in another. Saved
// as you type & as the page goes; draft.clear() when it's sent.
// A send our server refuses (a notice carrying `refused`, e.g. over
// OPENCOMPLETION_MESSAGE_LIMIT) arrives after our box was cleared, so the
// text just sent is remembered for DRAFT_GIVE_BACK_MS & draft.giveBack()
// puts it back, a draft again, unless something new was typed meanwhile.
const DRAFT_GIVE_BACK_MS = 10000;
function keepDraft(textarea, place) {
    const key = 'draft:' + place;
    let sent = null;  // the text just sent: leaving now must not keep it
    let lastSent = null;  // {text, at}: what giveBack() may put back
    let forgotten = false;  // cleared externally (e.g. signOut -> forgetDrafts)
    const save = () => {
        if (forgotten) return;
        try {
            if (textarea.value.trim() && textarea.value !== sent) localStorage.setItem(key, textarea.value);
            else localStorage.removeItem(key);
        } catch (e) {}
    };
    const forget = () => {
        forgotten = true;
        sent = textarea.value;
        lastSent = null;
    };
    try {
        const saved = localStorage.getItem(key);
        if (saved && !textarea.value) {
            textarea.value = saved;
            textarea.dispatchEvent(new Event('input'));  // sizes the box
        }
    } catch (e) {}
    textarea.addEventListener('input', () => { sent = null; forgotten = false; save(); });
    window.addEventListener('storage', event => {
        if (event.storageArea && event.storageArea !== localStorage) return;
        if (event.key === null || (event.key === key && event.newValue === null)) {
            forget();
        }
    });
    window.addEventListener('draftsforgotten', forget);
    window.addEventListener('pagehide', save);
    return {
        clear() {
            sent = textarea.value;
            lastSent = {text: sent, at: Date.now()};
            try { localStorage.removeItem(key); } catch (e) {}
        },
        // True when the text just sent went back into an empty box.
        giveBack() {
            const last = lastSent;
            lastSent = null;
            if (!last || !last.text.trim() || Date.now() - last.at > DRAFT_GIVE_BACK_MS) return false;
            if (textarea.value.trim()) return false;
            forgotten = false;
            textarea.value = last.text;
            textarea.dispatchEvent(new Event('input'));  // sizes the box & keeps it as our draft
            return true;
        },
    };
}

function composerTools(form, textarea) {
    const maxBytes = Number(form.dataset.maxUpload) || 7 * 1024 * 1024;
    const fileInput = form.querySelector('.composer-file-input');
    const attachButton = form.querySelector('[data-attach]');
    const micButton = form.querySelector('[data-mic]');
    const queued = [];
    let uploading = false;

    const chips = document.createElement('ul');
    chips.className = 'composer-files';
    chips.hidden = true;
    textarea.before(chips);
    const status = document.createElement('p');
    status.className = 'composer-status';
    status.setAttribute('role', 'status');
    form.after(status);

    function say(text) {
        status.textContent = text || '';
    }

    function render() {
        chips.textContent = '';
        queued.forEach((file, index) => {
            const chip = document.createElement('li');
            chip.className = 'composer-file';
            const label = document.createElement('span');
            label.textContent = `${file.name} · ${formatSize(file.size)}`;
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.textContent = '×';
            remove.disabled = uploading;
            remove.setAttribute('aria-label', `Remove ${file.name}`);
            remove.onclick = () => {
                if (uploading) return;
                queued.splice(index, 1);
                render();
            };
            chip.append(label, remove);
            chips.appendChild(chip);
        });
        chips.hidden = queued.length === 0;
    }

    function add(files) {
        if (uploading) return;
        const refused = [];
        [...files].forEach(file => {
            if (file.size > maxBytes) refused.push(file.name);
            else if (file.size > 0) queued.push(file);
        });
        render();
        say(refused.length
            ? `Not attached (over ${formatSize(maxBytes)} each): ${refused.join(', ')}`
            : '');
    }

    attachButton.addEventListener('click', () => { if (!uploading) fileInput.click(); });
    fileInput.addEventListener('change', () => { add(fileInput.files); fileInput.value = ''; });
    form.addEventListener('dragover', event => { event.preventDefault(); form.classList.add('composer-drop'); });
    form.addEventListener('dragleave', () => form.classList.remove('composer-drop'));
    form.addEventListener('drop', event => {
        event.preventDefault();
        form.classList.remove('composer-drop');
        add(event.dataTransfer.files);
    });
    textarea.addEventListener('paste', event => {
        const files = event.clipboardData && event.clipboardData.files;
        if (files && files.length) {
            event.preventDefault();
            add(files);
        }
    });

    // Upload every queued file to `roomName`; resolves to the markdown that
    // links them, or rejects with a message (nothing is sent then).
    async function uploadAll(roomName) {
        if (uploading) throw new Error('Files are already uploading.');
        uploading = true;
        render();
        const batch = queued.slice();
        const links = [];
        try {
            for (const file of batch) {
                say(`Uploading ${file.name}…`);
                const body = new FormData();
                body.append('file', file, file.name);
                let response;
                try {
                    response = await fetch(`/api/rooms/${encodeURIComponent(roomName)}/attachments`, {method: 'POST', body});
                } catch (error) {
                    say('');
                    throw new Error(`Network error: ${file.name} was not uploaded, so nothing was sent.`);
                }
                const data = await response.json().catch(() => ({}));
                if (!response.ok) {
                    say('');
                    throw new Error(`${file.name}: ${data.error || 'upload failed'} Nothing was sent.`);
                }
                links.push(attachmentMarkdown(data));
            }
            queued.length = 0;
            say('');
            return links.join('\n\n');
        } finally {
            uploading = false;
            render();
        }
    }

    // Voice: record until tapped again, then our server transcribes it.
    let recorder = null;
    let starting = false;
    const canRecord = !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);
    micButton.hidden = !canRecord;

    function insertAtCursor(text) {
        const start = textarea.selectionStart ?? textarea.value.length;
        const end = textarea.selectionEnd ?? start;
        const before = textarea.value.slice(0, start);
        const spacer = before && !/\s$/.test(before) ? ' ' : '';
        textarea.value = before + spacer + text + textarea.value.slice(end);
        textarea.dispatchEvent(new Event('input'));
        textarea.focus();
    }

    async function transcribe(blob) {
        say('Transcribing…');
        const body = new FormData();
        const type = blob.type || 'audio/webm';
        const ext = type.includes('ogg') ? 'ogg' : type.includes('mp4') ? 'mp4' : 'webm';
        body.append('file', blob, `speech.${ext}`);
        try {
            const response = await fetch('/speech/transcribe', {method: 'POST', body});
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(data.error || 'Voice input failed.');
            if (data.text) insertAtCursor(data.text);
            say(data.text ? '' : 'No speech was heard.');
        } catch (error) {
            say(error instanceof TypeError ? 'Network error: nothing was transcribed.' : error.message);
        }
    }

    micButton.addEventListener('click', async () => {
        if (starting) return;
        if (recorder) {
            if (recorder.state === 'recording') recorder.stop();
            return;
        }
        starting = true;
        let stream;
        try {
            stream = await navigator.mediaDevices.getUserMedia({audio: true});
        } catch (error) {
            starting = false;
            say('Microphone blocked: allow it for this site to speak instead of typing.');
            return;
        }
        const parts = [];
        let current = null;
        let finished = false;
        const cleanup = () => {
            stream.getTracks().forEach(track => track.stop());
            micButton.setAttribute('aria-pressed', 'false');
            if (recorder === current) recorder = null;
        };
        try {
            current = new MediaRecorder(stream);
            recorder = current;
            current.ondataavailable = event => { if (event.data.size) parts.push(event.data); };
            current.onerror = () => {
                if (finished) return;
                finished = true;
                cleanup();
                say('Voice recording failed. Please try again.');
            };
            current.onstop = () => {
                if (finished) return;
                finished = true;
                const mimeType = current.mimeType;
                cleanup();
                const blob = new Blob(parts, {type: mimeType});
                if (blob.size > maxBytes) say('That recording is too long; try a shorter one.');
                else if (blob.size) transcribe(blob);
                else say('');
            };
            current.start();
            micButton.setAttribute('aria-pressed', 'true');
            say('Listening… tap the mic again to stop.');
        } catch (error) {
            cleanup();
            say('Voice recording could not start on this browser.');
        } finally {
            starting = false;
        }
    });

    return {
        hasFiles: () => queued.length > 0,
        firstFileName: () => (queued[0] ? queued[0].name.replace(/\.[^.]+$/, '') : ''),
        uploadAll,
        say,
    };
}
