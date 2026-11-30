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

// Unified model chooser + compare picker shared by home & chat composers.
// Pick 0 (People only), 1 (single-model 1-click switch), or 2-3 models
// (click '+' on any pill to compare side-by-side). Syncs the underlying
// <select> and localStorage selectedModel/recentModels so every existing
// feature and keyboard/assistive flow works natively.
const RECENT_MODELS_KEY = 'recentModels';
const MAX_COMPARE_MODELS = 3;
const MAX_RECENT_MODELS = 4;

function loadRecentModels() {
    try {
        const parsed = JSON.parse(localStorage.getItem(RECENT_MODELS_KEY) || '[]');
        return Array.isArray(parsed) ? parsed.filter((m) => typeof m === 'string' && m) : [];
    } catch (e) {
        return [];
    }
}

function saveRecentModels(models) {
    if (!Array.isArray(models) || models.length === 0) return;
    const valid = models.filter((m) => typeof m === 'string' && m && m !== 'None');
    if (!valid.length) return;
    const merged = [...valid, ...loadRecentModels().filter((m) => !valid.includes(m))].slice(0, MAX_RECENT_MODELS);
    try { localStorage.setItem(RECENT_MODELS_KEY, JSON.stringify(merged)); } catch (e) {}
}

function composerModelPicker(form, select, textarea, bar, options) {
    const opts = options || {};
    const notify = typeof opts.onNotify === 'function'
        ? opts.onNotify
        : (msg) => { if (typeof toast === 'function') toast(msg); };
    const onResize = typeof opts.onResize === 'function' ? opts.onResize : () => {};
    const onSelectionChange = typeof opts.onSelectionChange === 'function' ? opts.onSelectionChange : () => {};

    let selected = [];
    let open = false;
    let filterText = '';
    let activeIdx = -1;

    function availableModels() {
        if (!select) return [];
        return Array.from(select.options)
            .filter((opt) => !opt.disabled && opt.value && opt.value !== 'None')
            .map((opt) => opt.value);
    }

    function syncSelect(persist) {
        if (!select) return;
        const desired = selected.length > 0 ? selected[0] : 'None';
        if (!select.disabled) {
            const hasOption = Array.from(select.options).some((opt) => opt.value === desired);
            if (hasOption && select.value !== desired) {
                select.value = desired;
            }
            if (persist) {
                try { localStorage.setItem('selectedModel', select.value); } catch (e) {}
            }
        }
        select.setAttribute('aria-expanded', String(open));
        const pick = select.closest('.composer-pick-model');
        if (pick) {
            if (selected.length >= 2) {
                pick.dataset.compareExtra = `+${selected.length - 1}`;
            } else {
                delete pick.dataset.compareExtra;
            }
        }
        onSelectionChange(selected.slice(), open);
    }

    function orderedModels(available) {
        const recent = loadRecentModels().filter((m) => available.includes(m));
        return available.slice().sort((a, b) => {
            const sa = selected.indexOf(a);
            const sb = selected.indexOf(b);
            if (sa >= 0 && sb >= 0) return sa - sb;
            if (sa >= 0) return -1;
            if (sb >= 0) return 1;
            const ra = recent.indexOf(a);
            const rb = recent.indexOf(b);
            if (ra >= 0 && rb >= 0) return ra - rb;
            if (ra >= 0) return -1;
            if (rb >= 0) return 1;
            return 0;
        });
    }

    function selectSingle(modelId, closeAfter) {
        selected = modelId && modelId !== 'None' ? [modelId] : [];
        if (selected.length) saveRecentModels(selected);
        if (closeAfter) {
            open = false;
            filterText = '';
            activeIdx = -1;
        }
        syncSelect(true);
        render();
        if (closeAfter && textarea && !textarea.disabled && window.innerWidth > 768) {
            textarea.focus();
        }
    }

    function toggleInCompare(modelId) {
        const idx = selected.indexOf(modelId);
        if (idx >= 0) {
            selected.splice(idx, 1);
        } else if (selected.length >= MAX_COMPARE_MODELS) {
            notify(`Pick up to ${MAX_COMPARE_MODELS} models at a time.`);
            return;
        } else {
            selected.push(modelId);
            saveRecentModels([modelId]);
        }
        syncSelect(true);
        render();
    }

    function closePicker(clearAll) {
        open = false;
        filterText = '';
        activeIdx = -1;
        if (clearAll) {
            selected = [];
            syncSelect(true);
        } else {
            syncSelect(false);
        }
        render();
    }

    function stopCompare() {
        open = false;
        filterText = '';
        activeIdx = -1;
        selected = selected.length > 0 ? [selected[0]] : [];
        syncSelect(true);
        render();
    }

    function setPeopleOnly(closeAfter) {
        selected = [];
        if (closeAfter) {
            open = false;
            filterText = '';
            activeIdx = -1;
        }
        syncSelect(true);
        render();
    }

    function openPicker() {
        if (select && select.disabled) return;
        if (!open) {
            open = true;
            activeIdx = -1;
            if (selected.length === 0 && select && select.value && select.value !== 'None') {
                if (availableModels().includes(select.value)) {
                    selected = [select.value];
                }
            }
            render();
        }
        if (window.innerWidth <= 768 && typeof closeDrawer === 'function') {
            closeDrawer();
        }
        // Auto-focus the filter box on desktop for instant type-to-filter + Enter.
        if (window.innerWidth > 768) {
            const filterEl = bar && bar.querySelector('.compare-filter-input');
            if (filterEl) filterEl.focus();
        }
    }

    function togglePicker() {
        if (open) closePicker(false);
        else openPicker();
    }

    function buildSelectedChip(modelId) {
        const chip = document.createElement('span');
        chip.className = 'compare-selected-chip';

        const name = document.createElement('span');
        name.className = 'compare-selected-name';
        name.textContent = modelId;
        chip.appendChild(name);

        const removeBtn = document.createElement('button');
        removeBtn.type = 'button';
        removeBtn.className = 'compare-selected-remove';
        removeBtn.setAttribute('aria-label', `Remove ${modelId}`);
        removeBtn.title = `Remove ${modelId}`;
        removeBtn.textContent = '×';
        removeBtn.addEventListener('click', () => {
            const idx = selected.indexOf(modelId);
            if (idx >= 0) selected.splice(idx, 1);
            syncSelect(true);
            render();
        });
        chip.appendChild(removeBtn);
        return chip;
    }

    function renderPills(listEl, ordered) {
        listEl.textContent = '';
        if (ordered.length === 0) {
            const empty = document.createElement('span');
            empty.className = 'form-hint';
            empty.textContent = 'Models are still loading…';
            listEl.appendChild(empty);
            return [];
        }
        const query = filterText.trim().toLowerCase();
        const filtered = query
            ? ordered.filter((id) => id.toLowerCase().includes(query))
            : ordered;
        const recentSet = new Set(loadRecentModels());

        if (!query || 'people only no model none'.includes(query)) {
            const noneSelected = selected.length === 0;
            const nonePill = document.createElement('button');
            nonePill.type = 'button';
            nonePill.className = noneSelected
                ? 'compare-model-pill compare-model-none is-selected'
                : 'compare-model-pill compare-model-none';
            nonePill.setAttribute('aria-pressed', String(noneSelected));
            if (noneSelected) {
                const check = document.createElement('span');
                check.className = 'compare-pill-check';
                check.setAttribute('aria-hidden', 'true');
                check.textContent = '✓';
                nonePill.appendChild(check);
            }
            const noneLabel = document.createElement('span');
            noneLabel.textContent = 'People only';
            nonePill.appendChild(noneLabel);
            nonePill.addEventListener('click', () => setPeopleOnly(true));
            listEl.appendChild(nonePill);
        }

        if (filtered.length === 0 && query) {
            const empty = document.createElement('span');
            empty.className = 'form-hint';
            empty.textContent = `No models match "${filterText.trim()}".`;
            listEl.appendChild(empty);
            return [];
        }

        if (activeIdx >= filtered.length) activeIdx = filtered.length - 1;

        filtered.forEach((modelId, idx) => {
            const isSelected = selected.includes(modelId);
            const isKbd = idx === activeIdx;

            if (isSelected) {
                const pill = document.createElement('button');
                pill.type = 'button';
                pill.className = isKbd
                    ? 'compare-model-pill is-selected is-kbd-active'
                    : 'compare-model-pill is-selected';
                pill.setAttribute('aria-pressed', 'true');
                pill.title = `Remove ${modelId}`;

                const check = document.createElement('span');
                check.className = 'compare-pill-check';
                check.setAttribute('aria-hidden', 'true');
                check.textContent = '✓';
                pill.appendChild(check);

                const label = document.createElement('span');
                label.textContent = modelId;
                pill.appendChild(label);

                const x = document.createElement('span');
                x.className = 'compare-pill-x';
                x.setAttribute('aria-hidden', 'true');
                x.textContent = '×';
                pill.appendChild(x);

                pill.addEventListener('click', () => toggleInCompare(modelId));
                listEl.appendChild(pill);
                return;
            }

            // Unselected model: split pill [ model-name | + ]
            // - Clicking name switches cleanly in 1 click (or adds if already comparing).
            // - Clicking '+' adds to compare side-by-side without closing.
            const group = document.createElement('span');
            group.className = isKbd ? 'compare-pill-group is-kbd-active' : 'compare-pill-group';

            const mainBtn = document.createElement('button');
            mainBtn.type = 'button';
            mainBtn.className = 'compare-model-pill compare-pill-main';
            mainBtn.setAttribute('aria-pressed', 'false');
            mainBtn.title = selected.length >= 2
                ? `Add ${modelId} to compare`
                : `Use ${modelId}`;

            if (!query && recentSet.has(modelId) && ordered.length > 8) {
                const dot = document.createElement('span');
                dot.className = 'compare-pill-recent';
                dot.setAttribute('aria-hidden', 'true');
                dot.title = 'Recently used';
                mainBtn.appendChild(dot);
            }
            const label = document.createElement('span');
            label.textContent = modelId;
            mainBtn.appendChild(label);

            mainBtn.addEventListener('click', () => {
                if (selected.length >= 2) {
                    toggleInCompare(modelId);
                } else {
                    selectSingle(modelId, true);
                }
            });
            group.appendChild(mainBtn);

            const addBtn = document.createElement('button');
            addBtn.type = 'button';
            addBtn.className = 'compare-pill-add';
            addBtn.textContent = '+';
            addBtn.setAttribute('aria-label', `Add ${modelId} to compare`);
            addBtn.title = `Compare with ${modelId}`;
            addBtn.addEventListener('click', () => toggleInCompare(modelId));
            group.appendChild(addBtn);

            listEl.appendChild(group);
        });

        return filtered;
    }

    function render() {
        if (!bar) return;
        const available = availableModels();
        if (available.length > 0) {
            selected = selected.filter((m) => available.includes(m)).slice(0, MAX_COMPARE_MODELS);
        }

        syncSelect(false);

        // Collapsed + 0 or 1 model: composer's native <select> displays it cleanly.
        if (!open && selected.length < 2) {
            bar.hidden = true;
            bar.className = 'compare-models-bar';
            bar.textContent = '';
            return;
        }

        // Collapsed + 2-3 models: slim active compare bar above the textarea.
        if (!open) {
            bar.hidden = false;
            bar.className = 'compare-models-bar is-summary';
            bar.textContent = '';

            const head = document.createElement('div');
            head.className = 'compare-models-head';

            const badge = document.createElement('span');
            badge.className = 'compare-summary-label';
            badge.textContent = `Comparing ${selected.length} models`;
            head.appendChild(badge);

            const actions = document.createElement('div');
            actions.className = 'compare-summary-actions';

            const editBtn = document.createElement('button');
            editBtn.type = 'button';
            editBtn.className = 'compare-bar-action';
            editBtn.textContent = 'Edit';
            editBtn.title = 'Choose models';
            editBtn.addEventListener('click', openPicker);
            actions.appendChild(editBtn);

            const stopBtn = document.createElement('button');
            stopBtn.type = 'button';
            stopBtn.className = 'compare-bar-action compare-bar-stop';
            stopBtn.textContent = 'Stop';
            stopBtn.title = `Stop comparing (keep ${selected[0]})`;
            stopBtn.setAttribute('aria-label', 'Stop comparing models');
            stopBtn.addEventListener('click', stopCompare);
            actions.appendChild(stopBtn);

            head.appendChild(actions);
            bar.appendChild(head);

            const chips = document.createElement('div');
            chips.className = 'compare-selected-strip';
            selected.forEach((m) => chips.appendChild(buildSelectedChip(m)));
            bar.appendChild(chips);

            onResize();
            return;
        }

        // Expanded unified Models chooser panel.
        const activeFilter = document.activeElement && bar.contains(document.activeElement)
            && document.activeElement.classList.contains('compare-filter-input');
        const selStart = activeFilter ? document.activeElement.selectionStart : null;
        const selEnd = activeFilter ? document.activeElement.selectionEnd : null;

        bar.hidden = false;
        bar.className = 'compare-models-bar is-expanded';
        bar.textContent = '';

        const head = document.createElement('div');
        head.className = 'compare-models-head';

        const label = document.createElement('span');
        label.className = 'compare-models-label';
        if (selected.length === 0) {
            label.textContent = 'Models · click to pick, + to compare';
        } else if (selected.length === 1) {
            label.textContent = 'Models · click to switch, + to compare';
        } else {
            label.textContent = `Comparing ${selected.length}/${MAX_COMPARE_MODELS} models`;
        }
        head.appendChild(label);

        const headActions = document.createElement('div');
        headActions.className = 'compare-head-actions';

        if (selected.length >= 2) {
            const clearBtn = document.createElement('button');
            clearBtn.type = 'button';
            clearBtn.className = 'compare-bar-action compare-bar-stop';
            clearBtn.textContent = 'Single';
            clearBtn.title = `Keep only ${selected[0]}`;
            clearBtn.addEventListener('click', () => selectSingle(selected[0], false));
            headActions.appendChild(clearBtn);
        }

        const doneBtn = document.createElement('button');
        doneBtn.type = 'button';
        doneBtn.className = 'compare-bar-action compare-bar-done';
        doneBtn.textContent = 'Done';
        doneBtn.title = 'Close model chooser and keep current selection';
        doneBtn.addEventListener('click', () => closePicker(false));
        headActions.appendChild(doneBtn);

        head.appendChild(headActions);
        bar.appendChild(head);

        const list = document.createElement('div');
        list.className = 'compare-models-list';
        list.setAttribute('role', 'group');
        list.setAttribute('aria-label', 'Choose 1 to 3 models');

        const ordered = orderedModels(available);
        let currentFiltered = ordered;

        if (available.length > 8) {
            const filterInput = document.createElement('input');
            filterInput.type = 'search';
            filterInput.className = 'compare-filter-input';
            filterInput.placeholder = window.innerWidth > 768
                ? `Filter ${available.length} models… (Enter picks, Shift+Enter compares)`
                : `Filter ${available.length} models…`;
            filterInput.setAttribute('aria-label', 'Filter models');
            filterInput.value = filterText;
            filterInput.addEventListener('input', () => {
                filterText = filterInput.value;
                activeIdx = filterText.trim() ? 0 : -1;
                currentFiltered = renderPills(list, ordered);
            });
            filterInput.addEventListener('keydown', (event) => {
                if (event.key === 'Escape') {
                    event.preventDefault();
                    closePicker(false);
                } else if (event.key === 'ArrowDown') {
                    event.preventDefault();
                    if (currentFiltered.length) {
                        activeIdx = (activeIdx + 1) % currentFiltered.length;
                        currentFiltered = renderPills(list, ordered);
                        const kbdEl = list.querySelector('.is-kbd-active');
                        if (kbdEl && typeof kbdEl.scrollIntoView === 'function') {
                            kbdEl.scrollIntoView({block: 'nearest'});
                        }
                    }
                } else if (event.key === 'ArrowUp') {
                    event.preventDefault();
                    if (currentFiltered.length) {
                        activeIdx = activeIdx <= 0 ? currentFiltered.length - 1 : activeIdx - 1;
                        currentFiltered = renderPills(list, ordered);
                        const kbdEl = list.querySelector('.is-kbd-active');
                        if (kbdEl && typeof kbdEl.scrollIntoView === 'function') {
                            kbdEl.scrollIntoView({block: 'nearest'});
                        }
                    }
                } else if (event.key === 'Enter') {
                    event.preventDefault();
                    const pickIdx = activeIdx >= 0 ? activeIdx : 0;
                    const target = currentFiltered[pickIdx];
                    if (!target) return;
                    if (event.shiftKey || selected.length >= 2) {
                        toggleInCompare(target);
                    } else {
                        selectSingle(target, true);
                    }
                }
            });
            bar.appendChild(filterInput);
            if (activeFilter) {
                requestAnimationFrame(() => {
                    filterInput.focus();
                    if (selStart !== null && selEnd !== null) {
                        try { filterInput.setSelectionRange(selStart, selEnd); } catch (e) {}
                    }
                });
            }
        }

        currentFiltered = renderPills(list, ordered);
        bar.appendChild(list);
        onResize();
    }

    // Bind native <select> click/keyboard & outside dismissal once.
    if (select && !select.dataset.unifiedPickerBound) {
        select.dataset.unifiedPickerBound = '1';
        select.addEventListener('change', () => {
            const val = select.value;
            selected = val && val !== 'None' ? [val] : [];
            if (selected.length) saveRecentModels(selected);
            syncSelect(true);
            render();
        });
        select.addEventListener('mousedown', (event) => {
            if (event.button !== 0 || select.disabled) return;
            event.preventDefault();
            togglePicker();
        });
        select.addEventListener('keydown', (event) => {
            if (select.disabled) return;
            if (event.key === ' ' || event.key === 'Enter' || event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                event.preventDefault();
                togglePicker();
            } else if (event.key === 'Escape' && open) {
                event.preventDefault();
                closePicker(false);
            }
        });
    }
    if (textarea) {
        textarea.addEventListener('focus', () => {
            if (open) closePicker(false);
        });
    }
    document.addEventListener('mousedown', (event) => {
        if (!open || !form) return;
        if (!form.contains(event.target)) {
            closePicker(false);
        }
    });

    return {
        getSelected: () => selected.slice(),
        setSelected: (list, persist) => {
            const next = [];
            (Array.isArray(list) ? list : []).forEach((m) => {
                if (typeof m === 'string' && m && m !== 'None' && !next.includes(m) && next.length < MAX_COMPARE_MODELS) {
                    next.push(m);
                }
            });
            selected = next;
            syncSelect(Boolean(persist));
            render();
        },
        syncFromOptions: () => {
            const avail = availableModels();
            if (selected.length === 0 && select && select.value && select.value !== 'None' && avail.includes(select.value)) {
                selected = [select.value];
            } else if (avail.length > 0) {
                selected = selected.filter((m) => avail.includes(m)).slice(0, MAX_COMPARE_MODELS);
            }
            render();
        },
        openPicker,
        closePicker,
        togglePicker,
        stopCompare,
        setPeopleOnly,
        isOpen: () => open,
        recordRecent: (models) => saveRecentModels(models),
        render,
    };
}
