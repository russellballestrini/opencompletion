// Shared read-only room script (/s/<token>, templates/shared_room.html).
// Renders messages safely with marked + DOMPurify + KaTeX (matching chat's
// text-node math restoration), supports #msg-<id> permalinks, inline
// Merkle-chain verification, one-click fork, and safe in-dialog file previews.

(function () {
    const PREVIEW_MAX_BYTES = 512 * 1024;
    const CSV_MAX_ROWS = 500;
    const VERIFY_INITIAL_ROWS = 25;

    const CODE_SPANS = /(```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`\n]*`)/;
    const MATH_SPANS = /\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)|(?<!\\)\$(?=\S)((?:\\\$|[^$\n])+?)(?<=\S)\$(?!\d)/g;

    const SHARED_DOMPURIFY_CONFIG = {
        ADD_TAGS: ['img', 'video'],
        FORBID_TAGS: ['form', 'iframe', 'style'],
        ALLOW_DATA_ATTR: false,
        ALLOW_ARIA_ATTR: false,
        ALLOWED_ATTR: ['href', 'src', 'width', 'height', 'alt', 'title', 'controls'],
    };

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

    let purifyHookInstalled = false;
    function ensurePurifyHook(purifyLib) {
        if (purifyHookInstalled || !purifyLib || typeof purifyLib.addHook !== 'function') return;
        purifyHookInstalled = true;
        purifyLib.addHook('uponSanitizeAttribute', (node, data) => {
            if (
                data.attrName === 'class' &&
                node.nodeName === 'CODE' &&
                /^language-[\w+#.-]+$/.test(data.attrValue)
            ) {
                data.forceKeepAttr = true;
            }
        });
    }

    function protectMath(markdown, katexLib) {
        const found = [];
        const textInput = String(markdown === null || markdown === undefined ? '' : markdown);
        const katexObj = katexLib || (typeof katex !== 'undefined' ? katex : null);
        if (!katexObj || !/[$\\]/.test(textInput)) return {text: textInput, found};
        const key = 'mathx' + Math.random().toString(36).slice(2, 10);
        const text = textInput.split(CODE_SPANS).map((part, i) => (
            i % 2
                ? part
                : part.replace(MATH_SPANS, (whole, block, bracket, paren, inline) => {
                    found.push({
                        tex: block ?? bracket ?? paren ?? inline,
                        display: block !== undefined || bracket !== undefined,
                        whole,
                    });
                    return key + 'n' + (found.length - 1) + 'x';
                })
        )).join('');
        return {text, found, key};
    }

    function restoreMath(html, math, katexLib, docObj) {
        const doc = docObj || (typeof document !== 'undefined' ? document : null);
        const katexObj = katexLib || (typeof katex !== 'undefined' ? katex : null);
        if (!doc || !math || !math.found || !math.found.length) return html;

        const template = doc.createElement('template');
        template.innerHTML = html;
        const re = new RegExp(math.key + 'n(\\d+)x', 'g');
        const rawRestore = (str) => str.replace(re, (m, idx) => {
            const span = math.found[Number(idx)];
            return span ? span.whole : m;
        });

        const showText = (typeof NodeFilter !== 'undefined' && NodeFilter.SHOW_TEXT) ? NodeFilter.SHOW_TEXT : 4;
        const accept = (typeof NodeFilter !== 'undefined' && NodeFilter.FILTER_ACCEPT) ? NodeFilter.FILTER_ACCEPT : 1;
        const skip = (typeof NodeFilter !== 'undefined' && NodeFilter.FILTER_SKIP) ? NodeFilter.FILTER_SKIP : 3;

        const walker = doc.createTreeWalker(template.content, showText, {
            acceptNode(node) {
                re.lastIndex = 0;
                return re.test(node.nodeValue) ? accept : skip;
            },
        });

        const targets = [];
        const codeTargets = [];
        let current;
        while ((current = walker.nextNode())) {
            if (current.parentElement && typeof current.parentElement.closest === 'function' && current.parentElement.closest('pre, code')) {
                codeTargets.push(current);
            } else {
                targets.push(current);
            }
        }

        for (const node of codeTargets) {
            node.nodeValue = rawRestore(node.nodeValue);
        }
        for (const el of template.content.querySelectorAll('*')) {
            for (const attr of ['href', 'src', 'alt', 'title']) {
                if (!el.hasAttribute(attr)) continue;
                const val = el.getAttribute(attr);
                re.lastIndex = 0;
                if (re.test(val)) {
                    el.setAttribute(attr, rawRestore(val));
                }
            }
        }
        for (const node of targets) {
            const text = node.nodeValue;
            const frag = doc.createDocumentFragment();
            re.lastIndex = 0;
            let last = 0;
            let match;
            while ((match = re.exec(text)) !== null) {
                if (match.index > last) {
                    frag.appendChild(doc.createTextNode(text.slice(last, match.index)));
                }
                const span = math.found[Number(match[1])];
                if (!span || !katexObj) {
                    frag.appendChild(doc.createTextNode(span ? span.whole : match[0]));
                } else {
                    try {
                        const box = doc.createElement('template');
                        box.innerHTML = katexObj.renderToString(span.tex, {
                            displayMode: span.display,
                            throwOnError: false,
                            trust: false,
                            strict: 'ignore',
                            maxSize: 10,
                            maxExpand: 100,
                        });
                        frag.appendChild(box.content);
                    } catch (e) {
                        frag.appendChild(doc.createTextNode(span.whole));
                    }
                }
                last = re.lastIndex;
            }
            if (last < text.length) {
                frag.appendChild(doc.createTextNode(text.slice(last)));
            }
            node.parentNode.replaceChild(frag, node);
        }
        return template.innerHTML;
    }

    function escapeHtml(text) {
        return String(text || '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    function renderSharedMarkdown(markdown, libs) {
        const markedLib = (libs && libs.marked) || (typeof marked !== 'undefined' ? marked : null);
        const purifyLib = (libs && libs.DOMPurify) || (typeof DOMPurify !== 'undefined' ? DOMPurify : null);
        const katexLib = (libs && libs.katex) || (typeof katex !== 'undefined' ? katex : null);
        const docObj = (libs && libs.document) || (typeof document !== 'undefined' ? document : null);

        if (!markedLib || !purifyLib) {
            return '<p>' + escapeHtml(markdown) + '</p>';
        }
        ensurePurifyHook(purifyLib);
        const math = protectMath(markdown, katexLib);
        const rawHtml = markedLib.marked(math.text, {breaks: true});
        const cleanHtml = purifyLib.sanitize(rawHtml, SHARED_DOMPURIFY_CONFIG);
        return math.found.length ? restoreMath(cleanHtml, math, katexLib, docObj) : cleanHtml;
    }

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function notify(message, opts) {
        if (typeof toast === 'function') {
            toast(message, opts);
        }
    }

    function safeRelativeUrl(url) {
        const raw = String(url || '').trim();
        if (!raw || !raw.startsWith('/') || raw.startsWith('//') || raw.includes('\\')) {
            return '';
        }
        return raw;
    }

    function formatTimestamp(createdAt) {
        if (createdAt === null || createdAt === undefined || createdAt === '') return null;
        let date;
        if (typeof createdAt === 'number') {
            date = new Date(createdAt > 1e12 ? createdAt : createdAt * 1000);
        } else if (typeof createdAt === 'string' && /^\d+(\.\d+)?$/.test(createdAt.trim())) {
            const num = Number(createdAt.trim());
            date = new Date(num > 1e12 ? num : num * 1000);
        } else {
            date = new Date(createdAt);
        }
        if (isNaN(date.getTime())) return null;
        return {
            iso: date.toISOString(),
            full: date.toLocaleString(),
            short: date.toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'}),
        };
    }

    function formatToolSummary(event) {
        if (!event || typeof event !== 'object') return String(event || '');
        const label = event.label || event.query || event.title || event.command || event.url || '';
        const name = event.tool || event.name || event.type || 'tool';
        const status = event.error ? 'failed' : (event.status || '');
        const parts = [name];
        if (label) parts.push(String(label));
        if (status && status !== 'done' && status !== 'ok') parts.push('(' + status + ')');
        return parts.join(': ');
    }

    function buildMessageElement(msg, libs) {
        const doc = (libs && libs.document) || document;
        const fromModel = Boolean(msg.from_model || msg.role === 'assistant');
        const article = doc.createElement('article');
        article.className = 'message-wrapper shared-message ' + (fromModel ? 'is-model' : 'is-person');
        if (msg.id !== undefined && msg.id !== null) {
            article.id = 'msg-' + msg.id;
        }

        const header = doc.createElement('div');
        header.className = 'shared-message-head';
        const author = doc.createElement('strong');
        author.className = 'shared-message-author';
        author.textContent = String(msg.username || (fromModel ? 'Model' : 'Participant'));
        header.appendChild(author);

        if (msg.id !== undefined && msg.id !== null) {
            const permalink = doc.createElement('a');
            permalink.className = 'message-permalink';
            permalink.href = '#msg-' + msg.id;
            permalink.textContent = 'Link';
            permalink.setAttribute('aria-label', 'Copy permalink to message ' + msg.id);
            permalink.title = 'Copy permalink to this message';
            permalink.addEventListener('click', () => {
                highlightHashTarget('#msg-' + msg.id);
                if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
                    const targetUrl = window.location.origin + window.location.pathname + '#msg-' + msg.id;
                    navigator.clipboard.writeText(targetUrl)
                        .then(() => notify('Copied message link.'))
                        .catch(() => {});
                }
            });
            header.appendChild(permalink);
        }

        const stamped = formatTimestamp(msg.created_at);
        if (stamped) {
            const timeEl = doc.createElement('time');
            timeEl.className = 'message-time';
            timeEl.dateTime = stamped.iso;
            timeEl.title = stamped.full;
            timeEl.textContent = stamped.short;
            header.appendChild(timeEl);
        }
        article.appendChild(header);

        const thinkingText = msg.thinking || msg.reasoning_content || '';
        if (thinkingText) {
            const details = doc.createElement('details');
            details.className = 'thinking-block';
            const summary = doc.createElement('summary');
            summary.textContent = 'Thinking';
            const body = doc.createElement('div');
            body.className = 'thinking-content';
            body.textContent = String(thinkingText);
            details.append(summary, body);
            article.appendChild(details);
        }

        const tools = Array.isArray(msg.tool_events)
            ? msg.tool_events
            : (Array.isArray(msg.tools) ? msg.tools : []);
        if (tools.length) {
            const list = doc.createElement('ul');
            list.className = 'message-tools';
            for (const evt of tools) {
                const li = doc.createElement('li');
                li.className = 'message-tool' + (evt && evt.error ? ' is-error' : ' is-done');
                const head = doc.createElement('div');
                head.className = 'message-tool-head';
                const label = doc.createElement('span');
                label.className = 'message-tool-label';
                label.textContent = formatToolSummary(evt);
                head.appendChild(label);
                li.appendChild(head);
                if (evt && evt.summary) {
                    const sum = doc.createElement('p');
                    sum.className = 'message-tool-summary';
                    sum.textContent = String(evt.summary);
                    li.appendChild(sum);
                }
                list.appendChild(li);
            }
            article.appendChild(list);
        }

        const content = doc.createElement('div');
        content.className = 'message-content';
        content.innerHTML = renderSharedMarkdown(msg.content || '', libs);
        if (typeof hljs !== 'undefined' && typeof hljs.highlightElement === 'function') {
            content.querySelectorAll('pre code').forEach((block) => {
                try { hljs.highlightElement(block); } catch (e) {}
            });
        }
        article.appendChild(content);
        return article;
    }

    function highlightHashTarget(hashOverride) {
        const hash = String(hashOverride || (typeof window !== 'undefined' ? window.location.hash : '') || '');
        if (!/^#msg-\d+$/.test(hash)) return null;
        const target = document.getElementById(hash.slice(1));
        document.querySelectorAll('.is-permalink-target').forEach((n) => n.classList.remove('is-permalink-target'));
        if (!target) return null;
        target.classList.add('is-permalink-target');
        if (typeof target.scrollIntoView === 'function') {
            target.scrollIntoView({behavior: 'smooth', block: 'center'});
        }
        return target;
    }

    // --- Self-contained dialogs (used when 9-workbench.js is not on this page) ---

    function openLocalDialog(id, titleText) {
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
        if (typeof dialog.showModal === 'function') dialog.showModal();
        else dialog.setAttribute('open', '');
        closeBtn.focus();
        return {dialog, body, close};
    }

    function fileExtension(filename) {
        const clean = String(filename || '').split('?')[0].split('#')[0];
        const dot = clean.lastIndexOf('.');
        return dot >= 0 ? clean.slice(dot).toLowerCase() : '';
    }

    function classifyPreviewKind(filename, mimeType) {
        if (typeof window !== 'undefined' && window.workbenchHelpers && typeof window.workbenchHelpers.classifyPreviewKind === 'function') {
            return window.workbenchHelpers.classifyPreviewKind(filename, mimeType);
        }
        const mime = String(mimeType || '').split(';')[0].trim().toLowerCase();
        const ext = fileExtension(filename);
        if (mime === 'text/html' || mime === 'image/svg+xml' || HTML_SVG_EXTENSIONS.has(ext)) return 'sandboxed-html';
        if (mime.startsWith('image/') || IMAGE_EXTENSIONS.has(ext)) return 'image';
        if (mime.startsWith('audio/') || AUDIO_EXTENSIONS.has(ext)) return 'audio';
        if (mime.startsWith('video/') || VIDEO_EXTENSIONS.has(ext)) return 'video';
        if (mime === 'application/pdf' || ext === '.pdf') return 'pdf';
        if (mime === 'text/csv' || ext === '.csv') return 'csv';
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

    function parseCsvRows(text, maxRows) {
        if (typeof window !== 'undefined' && window.workbenchHelpers && typeof window.workbenchHelpers.parseCsvRows === 'function') {
            return window.workbenchHelpers.parseCsvRows(text, maxRows);
        }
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

    async function renderSafePreview(container, file) {
        if (typeof window !== 'undefined' && window.workbenchHelpers && typeof window.workbenchHelpers.renderFilePreview === 'function') {
            return window.workbenchHelpers.renderFilePreview(container, file);
        }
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
        const dl = el('a', 'btn btn-secondary btn-sm', 'Download');
        dl.href = url;
        dl.setAttribute('download', filename);
        head.appendChild(dl);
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
            const openPdf = el('a', 'btn btn-secondary', 'Open PDF');
            openPdf.href = url;
            openPdf.target = '_blank';
            openPdf.rel = 'noopener noreferrer';
            container.appendChild(openPdf);
            const obj = document.createElement('object');
            obj.className = 'file-preview-pdf';
            obj.type = 'application/pdf';
            obj.data = url;
            container.appendChild(obj);
            return;
        }
        if (kind === 'download') {
            container.appendChild(el('p', 'muted', 'Preview is not available for this file type. Use Download to open it locally.'));
            return;
        }

        const loading = el('p', 'muted', 'Loading preview…');
        container.appendChild(loading);
        let text = '';
        let truncated = false;
        try {
            const resp = await fetch(url, {credentials: 'same-origin'});
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            const raw = await resp.text();
            if (raw.length > PREVIEW_MAX_BYTES) {
                text = raw.slice(0, PREVIEW_MAX_BYTES);
                truncated = true;
            } else {
                text = raw;
            }
        } catch (error) {
            loading.textContent = 'Failed to load file preview.';
            return;
        }
        loading.remove();

        if (kind === 'csv') {
            const parsed = parseCsvRows(text, CSV_MAX_ROWS);
            if (!parsed.rows.length) {
                container.appendChild(el('p', 'muted', 'This CSV file is empty.'));
                return;
            }
            const wrap = el('div', 'file-preview-table-wrap');
            const table = el('table', 'file-preview-table');
            const thead = document.createElement('thead');
            const headRow = document.createElement('tr');
            for (const cell of parsed.rows[0]) headRow.appendChild(el('th', '', cell));
            thead.appendChild(headRow);
            table.appendChild(thead);
            const tbody = document.createElement('tbody');
            for (let r = 1; r < parsed.rows.length; r++) {
                const tr = document.createElement('tr');
                for (const cell of parsed.rows[r]) tr.appendChild(el('td', '', cell));
                tbody.appendChild(tr);
            }
            table.appendChild(tbody);
            wrap.appendChild(table);
            container.appendChild(wrap);
            return;
        }
        if (kind === 'sandboxed-html') {
            const note = el('p', 'muted file-preview-note', 'Shown inside an isolated sandbox (scripts and origin access disabled).');
            const iframe = document.createElement('iframe');
            iframe.className = 'file-preview-frame';
            iframe.setAttribute('sandbox', '');
            iframe.setAttribute('referrerpolicy', 'no-referrer');
            iframe.title = 'Sandboxed preview of ' + filename;
            iframe.srcdoc = text;
            container.append(note, iframe);
            return;
        }
        const pre = el('pre', 'file-preview-code');
        const code = document.createElement('code');
        code.textContent = text;
        pre.appendChild(code);
        container.appendChild(pre);
        if (truncated) {
            container.appendChild(el('p', 'muted file-preview-note', 'Preview truncated at 512 KB.'));
        }
    }

    function openSharedFilePreview(file) {
        if (typeof window !== 'undefined' && typeof window.openFilePreviewModal === 'function') {
            return window.openFilePreviewModal(file);
        }
        const modal = openLocalDialog('file-preview-dialog', (file && file.filename) || 'File preview');
        const box = el('div', 'file-preview-box');
        modal.body.appendChild(box);
        renderSafePreview(box, file);
        return modal;
    }

    async function openSharedVerifyDialog(downloadUrl, chainUrl) {
        if (typeof window !== 'undefined' && typeof window.openVerifyChainModal === 'function') {
            return window.openVerifyChainModal(downloadUrl, chainUrl);
        }
        const safeUrl = safeRelativeUrl(downloadUrl);
        if (!safeUrl) {
            notify('No transcript URL is available for verification.', {error: true});
            return null;
        }
        const modal = openLocalDialog('verify-dialog', 'Verify transcript chain');
        modal.body.appendChild(el('p', 'muted', 'Fetching transcript and checking SHA-256 Merkle proofs in your browser…'));
        try {
            if (typeof window.verifyTranscriptObject !== 'function') {
                throw new Error('Verifier script is not loaded on this page.');
            }
            const response = await fetch(safeUrl, {credentials: 'same-origin'});
            if (!response.ok) throw new Error('Could not download transcript (HTTP ' + response.status + ').');
            const data = await response.json();
            const report = await window.verifyTranscriptObject(data);

            modal.body.replaceChildren();
            const badgeMap = {
                verified: {label: 'Verified', cls: 'is-verified'},
                partial: {label: 'Unchained (partial)', cls: 'is-unchained'},
                unproven: {label: 'Unchained', cls: 'is-unchained'},
                failed: {label: 'Mismatch', cls: 'is-failed'},
            };
            const meta = badgeMap[report.verdict] || badgeMap.unproven;
            const summary = el('div', 'verify-summary');
            summary.appendChild(el('span', 'verify-summary-badge ' + meta.cls, meta.label));
            const text = typeof window.verdictText === 'function'
                ? window.verdictText(report)
                : (report.verified + ' of ' + report.total + ' verified');
            summary.appendChild(el('p', 'verify-summary-text', text));
            modal.body.appendChild(summary);

            const facts = el('dl', 'verify-facts');
            if (report.root) {
                facts.appendChild(el('dt', '', 'Merkle root (merkle-v1)'));
                const dd = document.createElement('dd');
                dd.appendChild(el('code', 'verify-root-code', report.root));
                facts.appendChild(dd);
            }
            facts.appendChild(el('dt', '', 'Messages'));
            facts.appendChild(el(
                'dd',
                '',
                report.verified + ' verified · ' + report.total + ' total' +
                (report.unchained ? ' · ' + report.unchained + ' unchained' : '') +
                (report.failed ? ' · ' + report.failed + ' failed' : '')
            ));
            modal.body.appendChild(facts);

            const results = Array.isArray(report.results) ? report.results : [];
            if (results.length) {
                const ordered = results.map((r, i) => Object.assign({index: i + 1}, r));
                ordered.sort((a, b) => {
                    const rank = (s) => (s === 'failed' ? 0 : s === 'unchained' ? 1 : 2);
                    return (rank(a.state) - rank(b.state)) || (a.index - b.index);
                });
                const list = el('ol', 'verify-rows');
                const stateLabels = {verified: 'Verified', failed: 'Mismatch', unchained: 'Unchained'};
                let expanded = false;
                const draw = () => {
                    list.replaceChildren();
                    const slice = expanded ? ordered : ordered.slice(0, VERIFY_INITIAL_ROWS);
                    slice.forEach((r) => {
                        const li = el('li', 'verify-row is-' + r.state);
                        const head = el('div', 'verify-row-head');
                        head.append(
                            el('span', 'verify-row-who', '#' + r.index + ' ' + (r.username || 'someone')),
                            el('span', 'badge verify-row-badge', stateLabels[r.state] || r.state)
                        );
                        li.appendChild(head);
                        if (r.state !== 'verified') {
                            li.appendChild(el('p', 'verify-row-why', r.state === 'failed' ? 'Mismatch: ' + r.why + '.' : 'Not chained.'));
                        }
                        list.appendChild(li);
                    });
                };
                draw();
                modal.body.appendChild(list);
                if (ordered.length > VERIFY_INITIAL_ROWS) {
                    const more = el('button', 'btn btn-secondary btn-sm', 'Show all ' + ordered.length + ' messages');
                    more.type = 'button';
                    more.addEventListener('click', () => {
                        expanded = !expanded;
                        more.textContent = expanded ? 'Show fewer messages' : 'Show all ' + ordered.length + ' messages';
                        draw();
                    });
                    modal.body.appendChild(more);
                }
            }

            const links = el('div', 'verify-dialog-links');
            const dl = el('a', 'btn btn-secondary btn-sm', 'Download raw JSON');
            dl.href = safeUrl;
            dl.setAttribute('download', '');
            links.appendChild(dl);
            const offline = el('a', 'btn btn-secondary btn-sm', 'Independent offline verifier (/verify)');
            offline.href = '/verify';
            offline.target = '_blank';
            offline.rel = 'noopener noreferrer';
            links.appendChild(offline);
            modal.body.appendChild(links);
        } catch (error) {
            modal.body.replaceChildren();
            modal.body.appendChild(el('p', 'alert alert-error', (error && error.message) || 'Verification failed.'));
        }
        return modal;
    }

    function syncHighlightTheme() {
        const light = document.getElementById('highlight-theme-light');
        const dark = document.getElementById('highlight-theme-dark');
        if (!light || !dark || typeof currentTheme !== 'function') return;
        const theme = currentTheme();
        light.disabled = theme === 'dark';
        dark.disabled = theme !== 'dark';
    }

    function initSharedRoom() {
        const dataNode = document.getElementById('shared-room-data');
        if (!dataNode) return;
        let data;
        try {
            data = JSON.parse(dataNode.textContent || '{}');
        } catch (error) {
            return;
        }

        syncHighlightTheme();
        document.addEventListener('themechange', syncHighlightTheme);

        const token = String(data.token || data.share_token || '');
        const signedIn = Boolean(data.signed_in !== undefined ? data.signed_in : data.signedIn);
        const verifyBtn = document.getElementById('shared-verify-btn');
        const forkBtn = document.getElementById('shared-fork-btn');
        const downloadUrl =
            (verifyBtn && verifyBtn.dataset.downloadUrl) ||
            data.download_json_url ||
            data.download_url ||
            data.downloadUrl ||
            (token ? '/s/' + encodeURIComponent(token) + '/download?format=json' : '');
        const forkUrl =
            (forkBtn && forkBtn.dataset.forkUrl) ||
            data.fork_url ||
            (token ? '/api/share/' + encodeURIComponent(token) + '/fork' : '');
        const chainUrl = data.chain_url || data.chainUrl || null;

        // 1. Render messages safely.
        const container =
            document.getElementById('shared-messages') ||
            document.getElementById('shared-room-messages') ||
            document.querySelector('.shared-messages, .shared-room-messages');
        if (container && Array.isArray(data.messages)) {
            container.replaceChildren();
            if (!data.messages.length) {
                container.appendChild(el('p', 'muted', 'No visible messages in this shared snapshot.'));
            } else {
                const frag = document.createDocumentFragment();
                for (const msg of data.messages) {
                    frag.appendChild(buildMessageElement(msg));
                }
                container.appendChild(frag);
            }
        }

        // 2. Hash permalink scrolling.
        highlightHashTarget();
        window.addEventListener('hashchange', () => highlightHashTarget());

        // 3. Inline Verify Chain button.
        if (verifyBtn) {
            verifyBtn.addEventListener('click', () => openSharedVerifyDialog(downloadUrl, chainUrl));
        }

        // 4. Fork button.
        if (forkBtn && forkUrl) {
            forkBtn.addEventListener('click', async () => {
                forkBtn.disabled = true;
                try {
                    const response = await fetch(forkUrl, {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        credentials: 'same-origin',
                        body: JSON.stringify({private: signedIn}),
                    });
                    const body = await response.json().catch(() => ({}));
                    if (response.ok && body.room && body.room.name) {
                        window.location.href = '/chat/' + encodeURIComponent(body.room.name);
                        return;
                    }
                    notify(body.error || 'Could not fork this shared room.', {error: true});
                } catch (error) {
                    notify('Network error: nothing was forked. Please try again.', {error: true});
                }
                forkBtn.disabled = false;
            });
        }

        // 5. Wire file preview buttons on pre-rendered or JSON-provided attachments.
        const attachmentsByUrl = new Map();
        if (Array.isArray(data.attachments)) {
            for (const att of data.attachments) {
                if (att && att.url) attachmentsByUrl.set(att.url, att);
            }
        }

        document.querySelectorAll('[data-preview-url], .shared-file-preview-btn').forEach((btn) => {
            btn.addEventListener('click', () => {
                openSharedFilePreview({
                    url: btn.dataset.previewUrl || btn.dataset.url || '',
                    filename: btn.dataset.previewFilename || btn.dataset.filename || 'file',
                    mime_type: btn.dataset.previewMime || btn.dataset.mimeType || '',
                });
            });
        });

        // Enhance server-rendered .shared-file-item rows with a safe Preview button.
        document.querySelectorAll('.shared-file-item').forEach((itemEl) => {
            if (itemEl.querySelector('.shared-file-preview-btn, [data-preview-url]')) return;
            const link = itemEl.querySelector('a[href]');
            if (!link) return;
            const href = link.getAttribute('href') || '';
            const meta = attachmentsByUrl.get(href) || {
                url: href,
                filename: (link.textContent || 'file').trim(),
                mime_type: '',
            };
            const previewBtn = el('button', 'btn btn-secondary btn-sm shared-file-preview-btn', 'Preview');
            previewBtn.type = 'button';
            previewBtn.addEventListener('click', () => openSharedFilePreview(meta));
            itemEl.appendChild(previewBtn);
        });

        const filesContainer = document.getElementById('shared-room-files');
        if (filesContainer && !filesContainer.children.length && Array.isArray(data.attachments) && data.attachments.length) {
            const list = el('ul', 'files-list');
            data.attachments.forEach((att) => {
                const li = el('li', 'files-list-item');
                const meta = el('div', 'files-list-meta');
                meta.appendChild(el('span', 'files-list-name', att.filename || 'file'));
                const actions = el('div', 'files-list-actions');
                const safeUrl = safeRelativeUrl(att.url);
                if (safeUrl) {
                    const dl = el('a', 'btn btn-secondary btn-sm', 'Download');
                    dl.href = safeUrl;
                    dl.setAttribute('download', att.filename || 'file');
                    actions.appendChild(dl);
                }
                const previewBtn = el('button', 'btn btn-secondary btn-sm', 'Preview');
                previewBtn.type = 'button';
                previewBtn.addEventListener('click', () => openSharedFilePreview(att));
                actions.appendChild(previewBtn);
                li.append(meta, actions);
                list.appendChild(li);
            });
            filesContainer.appendChild(list);
        }
    }

    if (typeof document !== 'undefined') {
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', initSharedRoom);
        } else {
            initSharedRoom();
        }
    }

    const exportsObj = {
        SHARED_DOMPURIFY_CONFIG,
        buildMessageElement,
        classifyPreviewKind,
        formatTimestamp,
        initSharedRoom,
        openSharedFilePreview,
        openSharedVerifyDialog,
        parseCsvRows,
        protectMath,
        renderSafePreview,
        renderSharedMarkdown,
        restoreMath,
    };

    if (typeof window !== 'undefined') {
        window.sharedRoomHelpers = exportsObj;
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = exportsObj;
    }
})();
