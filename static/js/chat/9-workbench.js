// Room workbench dialogs: Room Files drawer with safe artifact previews,
// and inline Verify Chain dialog powered by static/js/verify.js.
// Every dialog mounts directly on document.body (never inside #chat) and
// closes on Escape, backdrop click, or the close button, returning focus
// to whichever element opened it.

(function () {
    const PREVIEW_MAX_BYTES = 512 * 1024; // 512 KB cap for text/CSV/HTML/SVG previews
    const CSV_MAX_ROWS = 500;
    const VERIFY_INITIAL_ROWS = 25;

    const IMAGE_EXTENSIONS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.avif', '.bmp']);
    const AUDIO_EXTENSIONS = new Set(['.mp3', '.ogg', '.wav', '.m4a', '.flac', '.aac']);
    const VIDEO_EXTENSIONS = new Set(['.mp4', '.webm', '.mov', '.ogv']);
    const HTML_SVG_EXTENSIONS = new Set(['.html', '.htm', '.svg']);
    const TEXT_CODE_EXTENSIONS = new Set([
        '.py', '.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.md', '.markdown',
        '.txt', '.json', '.jsonl', '.yaml', '.yml', '.sh', '.bash', '.zsh',
        '.css', '.sql', '.toml', '.ini', '.cfg', '.xml', '.tsv', '.log',
        '.diff', '.patch', '.c', '.h', '.cpp', '.hpp', '.go', '.rs', '.rb',
        '.java', '.kt', '.swift', '.php', '.r', '.tex', '.rst',
    ]);

    function formatFileSize(bytes) {
        const n = Number(bytes);
        if (!Number.isFinite(n) || n < 0) return '';
        if (typeof formatSize === 'function') return formatSize(n);
        if (n < 1024) return n + ' B';
        if (n < 1024 * 1024) return Math.round(n / 1024) + ' KB';
        return (n / (1024 * 1024)).toFixed(1) + ' MB';
    }

    function fileExtension(filename) {
        const clean = String(filename || '').split('?')[0].split('#')[0];
        const dot = clean.lastIndexOf('.');
        return dot >= 0 ? clean.slice(dot).toLowerCase() : '';
    }

    // Only same-origin relative URLs (starting with a single /) may be loaded
    // in preview elements or download links.
    function safeRelativeUrl(url) {
        const raw = String(url || '').trim();
        if (!raw || !raw.startsWith('/') || raw.startsWith('//') || raw.includes('\\')) {
            return '';
        }
        return raw;
    }

    function classifyPreviewKind(filename, mimeType) {
        const mime = String(mimeType || '').split(';')[0].trim().toLowerCase();
        const ext = fileExtension(filename);
        // HTML and SVG must ALWAYS use the strict sandboxed iframe, never <img>.
        if (mime === 'text/html' || mime === 'image/svg+xml' || HTML_SVG_EXTENSIONS.has(ext)) {
            return 'sandboxed-html';
        }
        if (mime.startsWith('image/') || IMAGE_EXTENSIONS.has(ext)) {
            return 'image';
        }
        if (mime.startsWith('audio/') || AUDIO_EXTENSIONS.has(ext)) {
            return 'audio';
        }
        if (mime.startsWith('video/') || VIDEO_EXTENSIONS.has(ext)) {
            return 'video';
        }
        if (mime === 'application/pdf' || ext === '.pdf') {
            return 'pdf';
        }
        if (mime === 'text/csv' || ext === '.csv') {
            return 'csv';
        }
        if (
            mime.startsWith('text/') ||
            mime === 'application/json' ||
            mime === 'application/xml' ||
            mime === 'application/javascript' ||
            mime === 'application/x-yaml' ||
            TEXT_CODE_EXTENSIONS.has(ext)
        ) {
            return 'text';
        }
        return 'download';
    }

    // RFC 4180 CSV parser: handles quoted fields, doubled quotes, and embedded
    // newlines without regex catastrophic backtracking.
    function parseCsvRows(text, maxRows) {
        const limit = Number.isInteger(maxRows) && maxRows > 0 ? maxRows : CSV_MAX_ROWS;
        const input = String(text || '').replace(/^\uFEFF/, '');
        const rows = [];
        let row = [];
        let field = '';
        let inQuotes = false;
        let truncated = false;

        for (let i = 0; i < input.length; i++) {
            const ch = input[i];
            if (inQuotes) {
                if (ch === '"') {
                    if (input[i + 1] === '"') {
                        field += '"';
                        i++;
                    } else {
                        inQuotes = false;
                    }
                } else {
                    field += ch;
                }
            } else if (ch === '"' && field === '') {
                inQuotes = true;
            } else if (ch === ',') {
                row.push(field);
                field = '';
            } else if (ch === '\r' || ch === '\n') {
                if (ch === '\r' && input[i + 1] === '\n') i++;
                row.push(field);
                field = '';
                rows.push(row);
                row = [];
                if (rows.length >= limit) {
                    if (i + 1 < input.length) truncated = true;
                    break;
                }
            } else {
                field += ch;
            }
        }
        if (!truncated && (field !== '' || row.length > 0)) {
            row.push(field);
            rows.push(row);
        }
        return {rows, truncated};
    }

    function notify(message, opts) {
        if (typeof toast === 'function') {
            toast(message, opts);
        }
    }

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    // Native <dialog> mounted directly on document.body (outside #chat).
    // Handles backdrop click, Escape, close button, and focus restoration.
    function openWorkbenchDialog(id, titleText) {
        const opener = document.activeElement;
        let dialog = document.getElementById(id);
        if (dialog) {
            if (dialog.open && typeof dialog.close === 'function') dialog.close();
            dialog.remove();
        }
        dialog = document.createElement('dialog');
        dialog.id = id;
        dialog.className = 'workbench-dialog';
        const titleId = id + '-title';
        dialog.setAttribute('aria-labelledby', titleId);

        const card = el('div', 'workbench-dialog-card');
        const header = el('div', 'workbench-dialog-head');
        const heading = el('h2', 'workbench-dialog-title', titleText);
        heading.id = titleId;
        const closeBtn = el('button', 'icon-btn workbench-dialog-close', '×');
        closeBtn.type = 'button';
        closeBtn.setAttribute('aria-label', 'Close');
        header.append(heading, closeBtn);

        const body = el('div', 'workbench-dialog-body');
        card.append(header, body);
        dialog.appendChild(card);

        let closed = false;
        const close = () => {
            if (closed) return;
            closed = true;
            if (dialog.open && typeof dialog.close === 'function') dialog.close();
            dialog.remove();
            if (opener && opener !== document.body && opener.isConnected && typeof opener.focus === 'function') {
                opener.focus();
            }
        };

        closeBtn.addEventListener('click', close);
        let backdropDown = true;
        const markDown = (event) => { backdropDown = event.target === dialog; };
        dialog.addEventListener('pointerdown', markDown);
        dialog.addEventListener('mousedown', markDown);
        dialog.addEventListener('click', (event) => {
            const ok = backdropDown;
            backdropDown = true;
            if (event.target === dialog && ok) close();
        });
        dialog.addEventListener('cancel', () => queueMicrotask(close));
        dialog.addEventListener('close', close);

        document.body.appendChild(dialog);
        if (typeof dialog.showModal === 'function') {
            dialog.showModal();
        } else {
            dialog.setAttribute('open', '');
        }
        closeBtn.focus();
        return {dialog, body, heading, close};
    }

    async function fetchTextCapped(url, fetchImpl) {
        const doFetch = fetchImpl || window.fetch.bind(window);
        const response = await doFetch(url, {credentials: 'same-origin'});
        if (!response.ok) throw new Error('Could not load file (HTTP ' + response.status + ').');
        let text;
        let truncated = false;
        if (response.body && typeof response.body.getReader === 'function') {
            const reader = response.body.getReader();
            const chunks = [];
            let received = 0;
            while (true) {
                const step = await reader.read();
                if (step.done) break;
                const value = step.value;
                if (received + value.byteLength > PREVIEW_MAX_BYTES) {
                    chunks.push(value.subarray(0, PREVIEW_MAX_BYTES - received));
                    truncated = true;
                    try { await reader.cancel(); } catch (e) {}
                    break;
                }
                chunks.push(value);
                received += value.byteLength;
            }
            const merged = new Uint8Array(chunks.reduce((sum, c) => sum + c.byteLength, 0));
            let offset = 0;
            for (const c of chunks) {
                merged.set(c, offset);
                offset += c.byteLength;
            }
            text = new TextDecoder('utf-8', {fatal: false}).decode(merged);
        } else {
            const raw = await response.text();
            if (raw.length > PREVIEW_MAX_BYTES) {
                text = raw.slice(0, PREVIEW_MAX_BYTES);
                truncated = true;
            } else {
                text = raw;
            }
        }
        return {text, truncated};
    }

    // Renders a safe preview for `file` ({filename, url, mime_type, size}) into `container`.
    // Must only be called with a container inside a <dialog> outside #chat.
    async function renderFilePreview(container, file, fetchImpl) {
        container.replaceChildren();
        const url = safeRelativeUrl(file && file.url);
        const filename = String((file && file.filename) || 'file');
        const mimeType = String((file && file.mime_type) || '');
        if (!url) {
            container.appendChild(el('p', 'muted', 'Cannot preview this file URL.'));
            return;
        }
        const kind = classifyPreviewKind(filename, mimeType);

        const head = el('div', 'file-preview-head');
        head.appendChild(el('strong', 'file-preview-name', filename));
        const downloadLink = el('a', 'btn btn-secondary btn-sm', 'Download');
        downloadLink.href = url;
        downloadLink.setAttribute('download', filename);
        head.appendChild(downloadLink);
        container.appendChild(head);

        if (kind === 'image') {
            const img = document.createElement('img');
            img.className = 'file-preview-media';
            img.src = url;
            img.alt = filename;
            container.appendChild(img);
            return;
        }
        if (kind === 'audio') {
            const audio = document.createElement('audio');
            audio.className = 'file-preview-media';
            audio.controls = true;
            audio.src = url;
            container.appendChild(audio);
            return;
        }
        if (kind === 'video') {
            const video = document.createElement('video');
            video.className = 'file-preview-media';
            video.controls = true;
            video.src = url;
            container.appendChild(video);
            return;
        }
        if (kind === 'pdf') {
            const actions = el('div', 'file-preview-actions');
            const openPdf = el('a', 'btn btn-secondary', 'Open PDF');
            openPdf.href = url;
            openPdf.target = '_blank';
            openPdf.rel = 'noopener noreferrer';
            actions.appendChild(openPdf);
            container.appendChild(actions);

            const obj = document.createElement('object');
            obj.className = 'file-preview-pdf';
            obj.type = 'application/pdf';
            obj.data = url;
            const fallback = el('p', 'muted', 'PDF preview is not supported in this browser. ');
            const fallbackLink = el('a', '', 'Open PDF');
            fallbackLink.href = url;
            fallbackLink.target = '_blank';
            fallbackLink.rel = 'noopener noreferrer';
            fallback.appendChild(fallbackLink);
            obj.appendChild(fallback);
            container.appendChild(obj);
            return;
        }
        if (kind === 'download') {
            const info = el('p', 'muted', 'Inline preview is not available for this file type' + (mimeType ? ' (' + mimeType + ')' : '') + '. Use Download to open it locally.');
            container.appendChild(info);
            return;
        }

        const loading = el('p', 'muted', 'Loading preview…');
        container.appendChild(loading);
        let loaded;
        try {
            loaded = await fetchTextCapped(url, fetchImpl);
        } catch (error) {
            loading.textContent = (error && error.message) || 'Failed to load file preview.';
            return;
        }
        loading.remove();

        if (kind === 'csv') {
            const parsed = parseCsvRows(loaded.text, CSV_MAX_ROWS);
            if (!parsed.rows.length) {
                container.appendChild(el('p', 'muted', 'This CSV file is empty.'));
                return;
            }
            const wrap = el('div', 'file-preview-table-wrap');
            const table = el('table', 'file-preview-table');
            const thead = document.createElement('thead');
            const headRow = document.createElement('tr');
            for (const cell of parsed.rows[0]) {
                headRow.appendChild(el('th', '', cell));
            }
            thead.appendChild(headRow);
            table.appendChild(thead);

            const tbody = document.createElement('tbody');
            for (let r = 1; r < parsed.rows.length; r++) {
                const tr = document.createElement('tr');
                for (const cell of parsed.rows[r]) {
                    tr.appendChild(el('td', '', cell));
                }
                tbody.appendChild(tr);
            }
            table.appendChild(tbody);
            wrap.appendChild(table);
            container.appendChild(wrap);
            if (parsed.truncated || loaded.truncated) {
                container.appendChild(el('p', 'muted file-preview-note', 'Showing the first ' + parsed.rows.length + ' rows (preview capped at 512 KB). Download for the full table.'));
            }
            return;
        }

        if (kind === 'sandboxed-html') {
            const note = el('p', 'muted file-preview-note', 'Shown inside an isolated sandbox (scripts and origin access disabled).');
            const iframe = document.createElement('iframe');
            iframe.className = 'file-preview-frame';
            // STRICT empty sandbox: no allow-scripts, no allow-same-origin.
            iframe.setAttribute('sandbox', '');
            iframe.setAttribute('referrerpolicy', 'no-referrer');
            iframe.title = 'Sandboxed preview of ' + filename;
            iframe.srcdoc = loaded.text;
            container.append(note, iframe);
            if (loaded.truncated) {
                container.appendChild(el('p', 'muted file-preview-note', 'Preview truncated at 512 KB.'));
            }
            return;
        }

        // Plain text / JSON / code: strictly textContent inside <pre><code>.
        const pre = el('pre', 'file-preview-code');
        const code = document.createElement('code');
        code.textContent = loaded.text;
        pre.appendChild(code);
        container.appendChild(pre);
        if (loaded.truncated) {
            container.appendChild(el('p', 'muted file-preview-note', 'Preview truncated at 512 KB. Download for the full file.'));
        }
    }

    function useAttachmentInSandbox(file, closeDialog) {
        const url = safeRelativeUrl(file && file.url);
        const filename = String((file && file.filename) || 'file');
        const snippet = 'Please inspect `' + filename + '` (' + url + ') in the code sandbox.';
        const box = document.getElementById('message');
        if (box) {
            box.value = box.value.trim() ? box.value.replace(/\s*$/, '\n') + snippet : snippet;
            box.dispatchEvent(new Event('input', {bubbles: true}));
            if (typeof closeDialog === 'function') closeDialog();
            box.focus();
            notify('Added file reference to your message.');
            return;
        }
        if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            navigator.clipboard.writeText(snippet)
                .then(() => notify('Copied file reference to clipboard.'))
                .catch(() => notify('Could not copy file reference.', {error: true}));
        } else {
            notify('File URL: ' + url);
        }
    }

    function openFilePreviewModal(file) {
        const filename = String((file && file.filename) || 'File preview');
        const modal = openWorkbenchDialog('file-preview-dialog', filename);
        const box = el('div', 'file-preview-box');
        modal.body.appendChild(box);
        renderFilePreview(box, file);
        return modal;
    }

    async function openFilesDrawer(roomNameOverride) {
        const room = roomNameOverride || (window.CHAT_CONFIG && window.CHAT_CONFIG.roomName) || '';
        if (!room) {
            notify('Open a room to view its files.', {error: true});
            return null;
        }
        const modal = openWorkbenchDialog('files-dialog', 'Room files');
        const status = el('p', 'muted', 'Loading files…');
        const list = el('ul', 'files-list');
        const previewBox = el('div', 'file-preview-box');
        previewBox.hidden = true;
        modal.body.append(status, list, previewBox);

        try {
            const response = await fetch('/api/rooms/' + encodeURIComponent(room) + '/attachments', {
                credentials: 'same-origin',
            });
            if (!response.ok) throw new Error('Could not load room files (HTTP ' + response.status + ').');
            const payload = await response.json();
            const items = Array.isArray(payload)
                ? payload
                : (Array.isArray(payload && payload.attachments) ? payload.attachments : (Array.isArray(payload && payload.files) ? payload.files : []));
            status.remove();
            if (!items.length) {
                modal.body.insertBefore(el('p', 'muted', 'No files have been uploaded in this room yet.'), list);
                return modal;
            }

            items.forEach((item) => {
                const li = el('li', 'files-list-item');
                const meta = el('div', 'files-list-meta');
                meta.appendChild(el('span', 'files-list-name', item.filename || 'file'));
                const details = [];
                if (item.size !== undefined && item.size !== null) details.push(formatFileSize(item.size));
                const uploader = item.uploaded_by || item.username;
                if (uploader) details.push('by ' + uploader);
                if (item.mime_type) details.push(item.mime_type);
                if (details.length) meta.appendChild(el('span', 'files-list-sub', details.join(' · ')));

                const actions = el('div', 'files-list-actions');
                const url = safeRelativeUrl(item.url);
                if (url) {
                    const dl = el('a', 'btn btn-secondary btn-sm', 'Download');
                    dl.href = url;
                    dl.setAttribute('download', item.filename || 'file');
                    actions.appendChild(dl);
                }

                const previewBtn = el('button', 'btn btn-secondary btn-sm', 'Preview');
                previewBtn.type = 'button';
                previewBtn.addEventListener('click', () => {
                    previewBox.hidden = false;
                    renderFilePreview(previewBox, item);
                    if (typeof previewBox.scrollIntoView === 'function') {
                        previewBox.scrollIntoView({behavior: 'smooth', block: 'nearest'});
                    }
                });
                actions.appendChild(previewBtn);

                const sandboxBtn = el('button', 'btn btn-secondary btn-sm', 'Use in sandbox');
                sandboxBtn.type = 'button';
                sandboxBtn.addEventListener('click', () => useAttachmentInSandbox(item, modal.close));
                actions.appendChild(sandboxBtn);

                li.append(meta, actions);
                list.appendChild(li);
            });
        } catch (error) {
            status.textContent = (error && error.message) || 'Could not load room files.';
            status.className = 'alert alert-error';
        }
        return modal;
    }

    function renderVerifyReport(container, report, downloadUrl, chainUrl) {
        container.replaceChildren();
        const badgeMap = {
            verified: {label: 'Verified', cls: 'is-verified'},
            partial: {label: 'Unchained (partial)', cls: 'is-unchained'},
            unproven: {label: 'Unchained', cls: 'is-unchained'},
            failed: {label: 'Mismatch', cls: 'is-failed'},
        };
        const meta = badgeMap[report.verdict] || badgeMap.unproven;

        const summary = el('div', 'verify-summary');
        summary.appendChild(el('span', 'verify-summary-badge ' + meta.cls, meta.label));
        const verdictLine = typeof window.verdictText === 'function'
            ? window.verdictText(report)
            : (report.verified + ' of ' + report.total + ' verified');
        summary.appendChild(el('p', 'verify-summary-text', verdictLine));
        container.appendChild(summary);

        const stats = el('dl', 'verify-facts');
        const addStat = (label, valueNode) => {
            if (valueNode === null || valueNode === undefined || valueNode === '') return;
            stats.appendChild(el('dt', '', label));
            const dd = document.createElement('dd');
            if (typeof valueNode === 'string' || typeof valueNode === 'number') {
                dd.textContent = String(valueNode);
            } else {
                dd.appendChild(valueNode);
            }
            stats.appendChild(dd);
        };

        if (report.root) {
            const rootWrap = el('span', 'verify-root-wrap');
            rootWrap.appendChild(el('code', 'verify-root-code', report.root));
            const copyRoot = el('button', 'btn btn-secondary btn-sm', 'Copy root');
            copyRoot.type = 'button';
            copyRoot.addEventListener('click', () => {
                if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
                    navigator.clipboard.writeText(report.root)
                        .then(() => notify('Copied Merkle root.'))
                        .catch(() => notify('Could not copy root.', {error: true}));
                }
            });
            rootWrap.appendChild(copyRoot);
            addStat('Merkle root (merkle-v1)', rootWrap);
        }
        addStat(
            'Messages',
            report.verified + ' verified · ' + report.total + ' total' +
            (report.unchained ? ' · ' + report.unchained + ' unchained' : '') +
            (report.failed ? ' · ' + report.failed + ' failed' : '')
        );
        if (report.chain) addStat('Chain', report.chain);
        container.appendChild(stats);

        // Per-message summary list: put mismatches first so they are impossible to miss.
        const results = Array.isArray(report.results) ? report.results : [];
        if (results.length) {
            const ordered = results.map((r, idx) => Object.assign({index: idx + 1}, r));
            ordered.sort((a, b) => {
                const rank = (s) => (s === 'failed' ? 0 : s === 'unchained' ? 1 : 2);
                const diff = rank(a.state) - rank(b.state);
                return diff !== 0 ? diff : a.index - b.index;
            });

            const rowsList = el('ol', 'verify-rows');
            const stateLabels = {verified: 'Verified', failed: 'Mismatch', unchained: 'Unchained'};
            let expanded = false;

            const drawRows = () => {
                rowsList.replaceChildren();
                const shown = expanded ? ordered : ordered.slice(0, VERIFY_INITIAL_ROWS);
                shown.forEach((r) => {
                    const li = el('li', 'verify-row is-' + r.state);
                    const head = el('div', 'verify-row-head');
                    head.append(
                        el('span', 'verify-row-who', '#' + r.index + ' ' + (r.username || 'someone')),
                        el('span', 'badge verify-row-badge', stateLabels[r.state] || r.state)
                    );
                    li.appendChild(head);
                    const words = String(r.content === null || r.content === undefined ? '' : r.content);
                    li.appendChild(el('p', 'verify-row-snippet', words.length > 120 ? words.slice(0, 120) + '…' : words));
                    if (r.state !== 'verified') {
                        li.appendChild(el('p', 'verify-row-why', r.state === 'failed' ? 'Mismatch: ' + r.why + '.' : 'Not chained: no proof recorded for this message.'));
                    }
                    rowsList.appendChild(li);
                });
            };
            drawRows();
            container.appendChild(rowsList);

            if (ordered.length > VERIFY_INITIAL_ROWS) {
                const moreBtn = el('button', 'btn btn-secondary btn-sm', 'Show all ' + ordered.length + ' messages');
                moreBtn.type = 'button';
                moreBtn.addEventListener('click', () => {
                    expanded = !expanded;
                    moreBtn.textContent = expanded ? 'Show fewer messages' : 'Show all ' + ordered.length + ' messages';
                    drawRows();
                });
                container.appendChild(moreBtn);
            }
        }

        const footer = el('div', 'verify-dialog-links');
        const safeDl = safeRelativeUrl(downloadUrl);
        if (safeDl) {
            const rawLink = el('a', 'btn btn-secondary btn-sm', 'Download raw JSON');
            rawLink.href = safeDl;
            rawLink.setAttribute('download', '');
            footer.appendChild(rawLink);
        }
        const rawChain = safeRelativeUrl(chainUrl || (report && report.lines));
        if (rawChain) {
            const chainLink = el('a', 'btn btn-secondary btn-sm', 'View chain.jsonl');
            chainLink.href = rawChain;
            chainLink.target = '_blank';
            chainLink.rel = 'noopener noreferrer';
            footer.appendChild(chainLink);
        }
        const offlineLink = el('a', 'btn btn-secondary btn-sm', 'Independent offline verifier (/verify)');
        offlineLink.href = '/verify';
        offlineLink.target = '_blank';
        offlineLink.rel = 'noopener noreferrer';
        footer.appendChild(offlineLink);
        container.appendChild(footer);
    }

    async function openVerifyChainModal(downloadUrl, chainUrl) {
        const room = (window.CHAT_CONFIG && window.CHAT_CONFIG.roomName) || '';
        const url = safeRelativeUrl(downloadUrl || (room ? '/download_chat_history?room_name=' + encodeURIComponent(room) : ''));
        if (!url) {
            notify('No transcript URL is available for verification.', {error: true});
            return null;
        }
        const modal = openWorkbenchDialog('verify-dialog', 'Verify transcript chain');
        const status = el('p', 'muted', 'Fetching transcript and checking SHA-256 Merkle proofs in your browser…');
        modal.body.appendChild(status);

        try {
            if (typeof window.verifyTranscriptObject !== 'function') {
                throw new Error('Verifier script is not loaded on this page.');
            }
            const response = await fetch(url, {credentials: 'same-origin'});
            if (!response.ok) throw new Error('Could not download transcript (HTTP ' + response.status + ').');
            const data = await response.json();
            const report = await window.verifyTranscriptObject(data);
            renderVerifyReport(modal.body, report, url, chainUrl);
        } catch (error) {
            modal.body.replaceChildren();
            modal.body.appendChild(el('p', 'alert alert-error', (error && error.message) || 'Verification failed.'));
            const fallback = el('div', 'verify-dialog-links');
            const offline = el('a', 'btn btn-secondary btn-sm', 'Open /verify');
            offline.href = '/verify';
            offline.target = '_blank';
            offline.rel = 'noopener noreferrer';
            fallback.appendChild(offline);
            modal.body.appendChild(fallback);
        }
        return modal;
    }

    const exportsObj = {
        PREVIEW_MAX_BYTES,
        CSV_MAX_ROWS,
        classifyPreviewKind,
        formatFileSize,
        openFilePreviewModal,
        openFilesDrawer,
        openVerifyChainModal,
        parseCsvRows,
        renderFilePreview,
        renderVerifyReport,
        safeRelativeUrl,
    };

    if (typeof window !== 'undefined') {
        window.openFilesDrawer = openFilesDrawer;
        window.openFilePreviewModal = openFilePreviewModal;
        window.openVerifyChainModal = openVerifyChainModal;
        window.workbenchHelpers = exportsObj;
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = exportsObj;
    }
})();
