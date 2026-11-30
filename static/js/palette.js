// Global Ctrl+K / Cmd+K command palette across every page (loaded in layout.html).
// Opens a native <dialog id="command-palette" class="command-palette">, lazily
// fetches /api/palette/items (with short in-memory cache and graceful fallback
// to static actions), and supports full keyboard navigation and focus return.

(function () {
    const CACHE_TTL_MS = 30 * 1000;
    let cachedPayload = null;
    let cachedAt = 0;

    function navigateTo(url) {
        if (typeof window !== 'undefined' && window.location) {
            window.location.href = url;
        }
    }

    function openChatControlsIfMobile() {
        if (typeof window !== 'undefined' && window.innerWidth <= 768 && typeof openDrawer === 'function') {
            openDrawer('controls');
        }
    }

    function buildStaticActions(chatConfig, hooks) {
        const h = hooks || {};
        const actions = [
            {
                id: 'action:new-chat',
                group: 'Actions',
                label: 'New chat',
                subtitle: 'Start a new conversation',
                keywords: 'home start create conversation',
                run: () => (h.navigate || navigateTo)('/'),
            },
            {
                id: 'action:rooms',
                group: 'Actions',
                label: 'Rooms',
                subtitle: 'Browse and search all rooms',
                keywords: 'browse list chats',
                run: () => (h.navigate || navigateTo)('/browse'),
            },
            {
                id: 'action:activities',
                group: 'Actions',
                label: 'Activities',
                subtitle: 'Interactive games, lessons, and tools',
                keywords: 'play games lessons',
                run: () => (h.navigate || navigateTo)('/activities'),
            },
            {
                id: 'action:verify',
                group: 'Actions',
                label: 'Verify a transcript',
                subtitle: 'Check a JSON download offline in this browser',
                keywords: 'merkle chain hash proof audit',
                run: () => (h.navigate || navigateTo)('/verify'),
            },
            {
                id: 'action:theme',
                group: 'Actions',
                label: 'Toggle dark/light theme',
                subtitle: 'Switch color appearance',
                keywords: 'appearance dark light mode color',
                run: () => {
                    if (typeof h.toggleTheme === 'function') {
                        h.toggleTheme();
                    } else if (typeof toggleTheme === 'function') {
                        toggleTheme();
                    }
                },
            },
        ];

        if (chatConfig && typeof chatConfig === 'object') {
            actions.push(
                {
                    id: 'action:room-search',
                    group: 'Actions',
                    label: 'Search in room',
                    subtitle: 'Find messages in this chat',
                    keywords: 'find filter messages ctrl+f',
                    run: () => {
                        if (typeof h.searchInRoom === 'function') return h.searchInRoom();
                        if (typeof window !== 'undefined' && typeof window.openRoomSearch === 'function') {
                            return window.openRoomSearch();
                        }
                        const btn = document.getElementById('room-search-btn') || document.querySelector('[data-room-search-toggle]');
                        if (btn) btn.click();
                        const input = document.getElementById('room-search-input') || document.querySelector('.room-search-bar input');
                        if (input) input.focus();
                    },
                },
                {
                    id: 'action:room-files',
                    group: 'Actions',
                    label: 'Room files',
                    subtitle: 'Browse, preview, and reuse uploaded files',
                    keywords: 'attachments uploads preview artifacts',
                    run: () => {
                        if (typeof h.openFilesDrawer === 'function') return h.openFilesDrawer();
                        if (typeof window !== 'undefined' && typeof window.openFilesDrawer === 'function') {
                            return window.openFilesDrawer();
                        }
                    },
                },
                {
                    id: 'action:room-brief',
                    group: 'Actions',
                    label: 'Room brief',
                    subtitle: 'View or edit room instructions and context',
                    keywords: 'system prompt notes context instructions',
                    run: () => {
                        if (typeof h.openRoomBrief === 'function') return h.openRoomBrief();
                        if (typeof window !== 'undefined' && typeof window.openBriefEditor === 'function') {
                            return window.openBriefEditor();
                        }
                        if (typeof window !== 'undefined' && typeof window.openRoomBrief === 'function') {
                            return window.openRoomBrief();
                        }
                        openChatControlsIfMobile();
                        const details = document.getElementById('room-brief-details');
                        if (details) details.open = true;
                        const btn = document.getElementById('room-brief-pill') || document.getElementById('room-brief-btn') || document.querySelector('.room-brief-pill');
                        if (btn && !btn.hidden && typeof btn.click === 'function') btn.click();
                        const area = document.querySelector('.room-brief-section textarea, #room-brief-input');
                        if (area) {
                            area.scrollIntoView({behavior: 'smooth', block: 'center'});
                            area.focus();
                        }
                    },
                },
                {
                    id: 'action:verify-chain',
                    group: 'Actions',
                    label: 'Verify chain',
                    subtitle: 'Check this room transcript Merkle proofs',
                    keywords: 'provenance merkle sha256 transcript',
                    run: () => {
                        if (typeof h.openVerifyChainModal === 'function') return h.openVerifyChainModal();
                        if (typeof window !== 'undefined' && typeof window.openVerifyChainModal === 'function') {
                            return window.openVerifyChainModal();
                        }
                    },
                },
                {
                    id: 'action:compare-models',
                    group: 'Actions',
                    label: 'Compare models',
                    subtitle: 'Choose 1–3 models in the composer',
                    keywords: 'choose switch model picker multi model benchmark side by side',
                    run: () => {
                        if (typeof h.openCompareModels === 'function') return h.openCompareModels();
                        if (typeof window !== 'undefined' && typeof window.openModelChooser === 'function') {
                            return window.openModelChooser();
                        }
                        if (typeof window !== 'undefined' && typeof window.toggleComparePicker === 'function') {
                            return window.toggleComparePicker();
                        }
                        if (typeof window !== 'undefined' && typeof window.openCompareModels === 'function') {
                            return window.openCompareModels();
                        }
                        const select = document.getElementById('model-select');
                        if (select && typeof select.focus === 'function') select.focus();
                    },
                }
            );

            if (chatConfig.mayRemove) {
                actions.push({
                    id: 'action:share-link',
                    group: 'Actions',
                    label: 'Share link',
                    subtitle: 'Manage read-only share link for this room',
                    keywords: 'publish public link snapshot',
                    run: () => {
                        if (typeof h.openShareLink === 'function') return h.openShareLink();
                        if (typeof window !== 'undefined' && typeof window.openSharePanel === 'function') {
                            return window.openSharePanel();
                        }
                        if (typeof window !== 'undefined' && typeof window.openShareDialog === 'function') {
                            return window.openShareDialog();
                        }
                        openChatControlsIfMobile();
                        const details = document.getElementById('room-share-details');
                        if (details) details.open = true;
                        const section = document.getElementById('room-share-section') || document.querySelector('.room-share-section');
                        if (section && typeof section.scrollIntoView === 'function') {
                            section.scrollIntoView({behavior: 'smooth', block: 'center'});
                        }
                        const activeBtn = document.getElementById('room-share-copy-btn');
                        const createBtn = document.getElementById('room-share-create-btn');
                        const activeWrap = document.getElementById('room-share-active');
                        const targetBtn = (activeWrap && !activeWrap.hidden && activeBtn) ? activeBtn : (createBtn || (section && section.querySelector('button')));
                        if (targetBtn && typeof targetBtn.focus === 'function') targetBtn.focus();
                    },
                });
            }
        } else if (typeof window !== 'undefined' && window.HOME_CONFIG) {
            actions.push({
                id: 'action:compare-models',
                group: 'Actions',
                label: 'Compare models',
                subtitle: 'Choose 1–3 models in the composer',
                keywords: 'choose switch model picker multi model benchmark side by side',
                run: () => {
                    if (typeof h.openCompareModels === 'function') return h.openCompareModels();
                    if (typeof window.openModelChooser === 'function') return window.openModelChooser();
                    if (typeof window.toggleComparePicker === 'function') return window.toggleComparePicker();
                    const select = document.getElementById('composer-model');
                    if (select && typeof select.focus === 'function') select.focus();
                },
            });
        }

        return actions;
    }

    function normalizeRoomItem(room, groupName, navigate) {
        if (!room || typeof room !== 'object') return null;
        const name = String(room.name || '');
        const title = String(room.title || name || '');
        if (!name && !title) return null;
        const url = typeof room.url === 'string' && room.url.startsWith('/')
            ? room.url
            : '/chat/' + encodeURIComponent(name);
        const subParts = [];
        if (room.title && room.name && room.title !== room.name) subParts.push(room.name);
        if (room.is_private) subParts.push('Solo');
        return {
            id: groupName.toLowerCase().replace(/\s+/g, '-') + ':' + (name || title),
            group: groupName,
            label: title,
            subtitle: subParts.join(' · '),
            keywords: [name, title, room.is_private ? 'solo private' : 'public'].join(' '),
            url,
            run: () => (navigate || navigateTo)(url),
        };
    }

    function normalizeActivityItem(act, navigate) {
        if (!act || typeof act !== 'object') return null;
        const title = String(act.title || act.name || act.id || '');
        if (!title) return null;
        const url = typeof act.url === 'string' && act.url.startsWith('/')
            ? act.url
            : '/activities?q=' + encodeURIComponent(title);
        const subParts = [];
        if (act.kind) subParts.push(act.kind);
        if (act.description) subParts.push(act.description);
        return {
            id: 'activity:' + String(act.id || act.path || title),
            group: 'Activities',
            label: title,
            subtitle: subParts.join(' · '),
            keywords: [title, act.name || '', act.kind || '', act.description || '', act.path || ''].join(' '),
            url,
            run: () => (navigate || navigateTo)(url),
        };
    }

    function normalizePalettePayload(payload, chatConfig, hooks) {
        const nav = (hooks && hooks.navigate) || navigateTo;
        const groups = [
            {name: 'Actions', items: buildStaticActions(chatConfig, hooks)},
        ];
        if (payload && typeof payload === 'object') {
            const yoursRaw = Array.isArray(payload.your_rooms)
                ? payload.your_rooms
                : (Array.isArray(payload.yourRooms) ? payload.yourRooms : []);
            const publicRaw = Array.isArray(payload.public_rooms)
                ? payload.public_rooms
                : (Array.isArray(payload.publicRooms) ? payload.publicRooms : []);
            const activitiesRaw = Array.isArray(payload.activities) ? payload.activities : [];

            const yours = yoursRaw.map((r) => normalizeRoomItem(r, 'Your rooms', nav)).filter(Boolean);
            const pub = publicRaw.map((r) => normalizeRoomItem(r, 'Public rooms', nav)).filter(Boolean);
            const acts = activitiesRaw.map((a) => normalizeActivityItem(a, nav)).filter(Boolean);

            if (yours.length) groups.push({name: 'Your rooms', items: yours});
            if (pub.length) groups.push({name: 'Public rooms', items: pub});
            if (acts.length) groups.push({name: 'Activities', items: acts});
        }
        return groups;
    }

    function scoreItem(item, terms) {
        const label = String(item.label || '').toLowerCase();
        const hay = [
            label,
            String(item.subtitle || '').toLowerCase(),
            String(item.keywords || '').toLowerCase(),
            String(item.group || '').toLowerCase(),
        ].join(' ');
        let score = 0;
        for (const term of terms) {
            const idx = hay.indexOf(term);
            if (idx === -1) return -1;
            if (label.startsWith(term)) score += 100;
            else if (label.includes(term)) score += 50;
            else score += 10;
        }
        return score;
    }

    function filterPaletteItems(groups, query) {
        const terms = String(query || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
        const filteredGroups = [];
        const flat = [];

        for (const group of groups) {
            let matched;
            if (!terms.length) {
                matched = group.items.slice();
            } else {
                const scored = [];
                for (let i = 0; i < group.items.length; i++) {
                    const s = scoreItem(group.items[i], terms);
                    if (s >= 0) scored.push({item: group.items[i], score: s, order: i});
                }
                scored.sort((a, b) => (b.score - a.score) || (a.order - b.order));
                matched = scored.map((entry) => entry.item);
            }
            if (matched.length) {
                filteredGroups.push({name: group.name, items: matched});
                for (const item of matched) flat.push(item);
            }
        }
        return {groups: filteredGroups, flat};
    }

    // Pure keyboard state machine for easy unit testing and clean DOM wiring.
    function createPaletteState(groups) {
        let currentGroups = groups || [];
        let query = '';
        let activeIndex = 0;
        let view = filterPaletteItems(currentGroups, query);

        function recompute() {
            view = filterPaletteItems(currentGroups, query);
            if (!view.flat.length) {
                activeIndex = -1;
            } else if (activeIndex < 0 || activeIndex >= view.flat.length) {
                activeIndex = 0;
            }
        }

        recompute();
        return {
            setGroups(nextGroups) {
                currentGroups = nextGroups || [];
                recompute();
                return view;
            },
            setQuery(nextQuery) {
                query = String(nextQuery || '');
                activeIndex = 0;
                recompute();
                return view;
            },
            move(delta) {
                if (!view.flat.length) {
                    activeIndex = -1;
                    return activeIndex;
                }
                activeIndex = (activeIndex + delta + view.flat.length) % view.flat.length;
                return activeIndex;
            },
            setActive(idx) {
                if (idx >= 0 && idx < view.flat.length) activeIndex = idx;
                return activeIndex;
            },
            getActiveIndex() {
                return activeIndex;
            },
            getActiveItem() {
                return activeIndex >= 0 && activeIndex < view.flat.length ? view.flat[activeIndex] : null;
            },
            getView() {
                return view;
            },
        };
    }

    async function fetchPaletteItems(forceRefresh) {
        const now = Date.now();
        if (!forceRefresh && cachedPayload && (now - cachedAt) < CACHE_TTL_MS) {
            return cachedPayload;
        }
        try {
            const response = await fetch('/api/palette/items', {credentials: 'same-origin'});
            if (!response.ok) return cachedPayload;
            const data = await response.json();
            cachedPayload = data;
            cachedAt = Date.now();
            return data;
        } catch (error) {
            return cachedPayload;
        }
    }

    function openCommandPalette() {
        if (typeof document === 'undefined') return null;
        const existing = document.getElementById('command-palette');
        if (existing && existing.open) {
            const input = existing.querySelector('.palette-input');
            if (input) input.focus();
            return existing;
        }

        const opener = document.activeElement;
        if (existing) existing.remove();

        const dialog = document.createElement('dialog');
        dialog.id = 'command-palette';
        dialog.className = 'command-palette';
        dialog.setAttribute('aria-label', 'Command palette');

        const panel = document.createElement('div');
        panel.className = 'palette-panel';

        const header = document.createElement('div');
        header.className = 'palette-header';
        const input = document.createElement('input');
        input.type = 'search';
        input.className = 'palette-input';
        input.placeholder = 'Jump to a room, activity, or action…';
        input.setAttribute('aria-label', 'Filter commands, rooms, and activities');
        input.setAttribute('role', 'combobox');
        input.setAttribute('aria-expanded', 'true');
        input.setAttribute('aria-controls', 'command-palette-list');
        input.setAttribute('aria-autocomplete', 'list');
        input.autocomplete = 'off';

        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'icon-btn palette-close';
        closeBtn.setAttribute('aria-label', 'Close command palette');
        closeBtn.textContent = '×';
        header.append(input, closeBtn);

        const list = document.createElement('div');
        list.id = 'command-palette-list';
        list.className = 'palette-list';
        list.setAttribute('role', 'listbox');
        list.setAttribute('aria-label', 'Palette results');

        const footer = document.createElement('div');
        footer.className = 'palette-footer';
        footer.textContent = '↑↓ Navigate · Enter Open · Esc Close';

        panel.append(header, list, footer);
        dialog.appendChild(panel);

        const chatConfig = typeof window !== 'undefined' ? window.CHAT_CONFIG : null;
        const state = createPaletteState(normalizePalettePayload(cachedPayload, chatConfig));

        let closed = false;
        const closePalette = (restoreFocus) => {
            if (closed) return;
            closed = true;
            if (dialog.open && typeof dialog.close === 'function') dialog.close();
            dialog.remove();
            if (restoreFocus && opener && opener !== document.body && opener.isConnected && typeof opener.focus === 'function') {
                opener.focus();
            }
        };

        const runItem = (item) => {
            if (!item) return;
            closePalette(false);
            if (typeof item.run === 'function') {
                item.run();
            }
        };

        const renderList = () => {
            const view = state.getView();
            const activeIdx = state.getActiveIndex();
            list.replaceChildren();
            if (!view.flat.length) {
                const empty = document.createElement('p');
                empty.className = 'palette-empty';
                empty.textContent = 'No matching rooms, activities, or actions.';
                list.appendChild(empty);
                input.removeAttribute('aria-activedescendant');
                return;
            }
            let flatCursor = 0;
            for (const group of view.groups) {
                const label = document.createElement('div');
                label.className = 'palette-group-label';
                label.textContent = group.name;
                list.appendChild(label);

                for (const item of group.items) {
                    const idx = flatCursor++;
                    const optionId = 'palette-opt-' + idx;
                    const row = document.createElement('button');
                    row.type = 'button';
                    row.id = optionId;
                    row.className = 'palette-item' + (idx === activeIdx ? ' is-active' : '');
                    row.setAttribute('role', 'option');
                    row.setAttribute('aria-selected', idx === activeIdx ? 'true' : 'false');

                    const main = document.createElement('span');
                    main.className = 'palette-item-label';
                    main.textContent = item.label;
                    row.appendChild(main);

                    if (item.subtitle) {
                        const sub = document.createElement('span');
                        sub.className = 'palette-item-sub';
                        sub.textContent = item.subtitle;
                        row.appendChild(sub);
                    }

                    row.addEventListener('mouseenter', () => {
                        if (state.getActiveIndex() !== idx) {
                            state.setActive(idx);
                            syncActiveVisual();
                        }
                    });
                    row.addEventListener('click', () => runItem(item));
                    list.appendChild(row);
                }
            }
            syncActiveVisual();
        };

        const syncActiveVisual = () => {
            const activeIdx = state.getActiveIndex();
            const items = list.querySelectorAll('.palette-item');
            items.forEach((node, idx) => {
                const isActive = idx === activeIdx;
                node.classList.toggle('is-active', isActive);
                node.setAttribute('aria-selected', isActive ? 'true' : 'false');
                if (isActive) {
                    input.setAttribute('aria-activedescendant', node.id);
                    if (typeof node.scrollIntoView === 'function') {
                        node.scrollIntoView({block: 'nearest'});
                    }
                }
            });
            if (activeIdx < 0) input.removeAttribute('aria-activedescendant');
        };

        input.addEventListener('input', () => {
            state.setQuery(input.value);
            renderList();
        });

        input.addEventListener('keydown', (event) => {
            if (event.key === 'ArrowDown') {
                event.preventDefault();
                state.move(1);
                syncActiveVisual();
            } else if (event.key === 'ArrowUp') {
                event.preventDefault();
                state.move(-1);
                syncActiveVisual();
            } else if (event.key === 'Enter') {
                event.preventDefault();
                runItem(state.getActiveItem());
            }
        });

        closeBtn.addEventListener('click', () => closePalette(true));

        let backdropDown = true;
        const markDown = (event) => { backdropDown = event.target === dialog; };
        dialog.addEventListener('pointerdown', markDown);
        dialog.addEventListener('mousedown', markDown);
        dialog.addEventListener('click', (event) => {
            const ok = backdropDown;
            backdropDown = true;
            if (event.target === dialog && ok) closePalette(true);
        });
        dialog.addEventListener('cancel', () => queueMicrotask(() => closePalette(true)));
        dialog.addEventListener('close', () => closePalette(true));

        document.body.appendChild(dialog);
        renderList();
        if (typeof dialog.showModal === 'function') {
            dialog.showModal();
        } else {
            dialog.setAttribute('open', '');
        }
        input.focus();

        // Lazily hydrate rooms & activities from /api/palette/items without blocking open.
        fetchPaletteItems(false).then((payload) => {
            if (closed || !payload) return;
            state.setGroups(normalizePalettePayload(payload, chatConfig));
            renderList();
        });

        return dialog;
    }

    if (typeof document !== 'undefined') {
        document.addEventListener('keydown', (event) => {
            if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key && event.key.toLowerCase() === 'k') {
                event.preventDefault();
                const openDialog = document.getElementById('command-palette');
                if (openDialog && openDialog.open) {
                    openDialog.close();
                } else {
                    openCommandPalette();
                }
            }
        });
    }

    const exportsObj = {
        buildStaticActions,
        createPaletteState,
        filterPaletteItems,
        normalizePalettePayload,
        openCommandPalette,
    };

    if (typeof window !== 'undefined') {
        window.openCommandPalette = openCommandPalette;
        window.paletteHelpers = exportsObj;
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = exportsObj;
    }
})();
