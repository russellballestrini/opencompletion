// Our browser storage, read & written without throwing: a browser with
// site data blocked (or a private window) throws on localStorage itself,
// & one throw at a chat script's top stopped chat outright. A read that
// cannot answer is null, a write that cannot land is dropped.
function storedValue(key) {
    try { return localStorage.getItem(key); } catch (e) { return null; }
}

function storeValue(key, value) {
    try { localStorage.setItem(key, value); } catch (e) {}
}

/**
 * Utility functions for the OpenCompletion application
 */

/**
 * Convert a string to a URL-friendly slug
 * @param {string} str - The string to slugify
 * @returns {string} - The slugified string
 */
function slugify(str) {
    // Our server's rule for a new room name: [a-z0-9][a-z0-9_-]{0,63}
    return str.toLowerCase().replace(/\s+/g, '-').replace(/[^a-z0-9_-]+/g, '')
        .replace(/^[-_]+/, '').slice(0, 64);
}
// Public chats this browser opened, newest first: a guest's "Your chats"
// (signed-in people get theirs from the server). Names & titles only, never
// message text, and never a private room: whoever uses this browser after
// its owner signs out must not read one. Entries carry public: true; older
// unmarked ones (which may be private) are never shown. An entry also keeps
// what our chat actions menu needs: the room's id & whether anyone may
// rename it (an unowned public room: routes.rooms.may_retitle), as our
// server said when the room was recorded; our server checks again.
const RECENT_CHATS_KEY = 'recentChats';
const RECENT_CHATS_MAX = 30;

function recentChats() {
    try {
        const list = JSON.parse(localStorage.getItem(RECENT_CHATS_KEY) || '[]');
        return Array.isArray(list)
            ? list.filter(c => c && typeof c.name === 'string' && c.public === true)
            : [];
    } catch (e) {
        return [];
    }
}

// `facts` ({id, anyoneMayRetitle, mayRemove}) come from our server: a room just made
// (createChatRoom), else the open chat's own page (CHAT_CONFIG), else
// what this browser recorded before.
function rememberRecentChat(name, title, facts) {
    const previous = recentChats().find(c => c.name === name);
    const page = window.CHAT_CONFIG && window.CHAT_CONFIG.roomName === name && window.CHAT_CONFIG.roomId
        ? {id: window.CHAT_CONFIG.roomId, anyoneMayRetitle: window.CHAT_CONFIG.anyoneMayRetitle, mayRemove: window.CHAT_CONFIG.mayRemove}
        : null;
    const known = facts || page || previous || {};
    const entry = {
        name,
        title: title || (previous && previous.title) || null,
        public: true,
        id: known.id || null,
        anyoneMayRetitle: known.anyoneMayRetitle === true,
        // This browser made it, so may archive or delete it (our server checks)
        mayRemove: known.mayRemove === true,
    };
    const list = [entry, ...recentChats().filter(c => c.name !== name)].slice(0, RECENT_CHATS_MAX);
    try { localStorage.setItem(RECENT_CHATS_KEY, JSON.stringify(list)); } catch (e) {}
}

function forgetRecentChats() {
    try { localStorage.removeItem(RECENT_CHATS_KEY); } catch (e) {}
}

// A recorded room takes a new title where it sits (no reordering: a title
// changing is not us opening it).
function retitleRecentChat(name, title) {
    const list = recentChats();
    const entry = list.find(c => c.name === name);
    if (!entry || !title || entry.title === title) return;
    entry.title = title;
    try { localStorage.setItem(RECENT_CHATS_KEY, JSON.stringify(list)); } catch (e) {}
}

function forgetRecentChat(name) {
    const list = recentChats().filter(c => c.name !== name);
    try { localStorage.setItem(RECENT_CHATS_KEY, JSON.stringify(list)); } catch (e) {}
}

// One row of our sidebar's chat lists, the same markup _app_sidebar.html
// renders, built with DOM methods (a title is never HTML). `room` says
// what its viewer may do (canRetitle, canRemove: _room_actions_data.html's
// attributes); a row with nothing to offer, or no id to ask our server
// about, carries no ⋯ at all.
function chatListItem(room, tag, tagLabel) {
    const item = document.createElement('li');
    if (room.id) item.dataset.roomId = room.id;
    item.dataset.roomName = room.name;
    item.dataset.roomTitle = room.title || '';
    const canRetitle = Boolean(room.id) && room.canRetitle === true;
    const canRemove = Boolean(room.id) && room.canRemove === true;
    item.dataset.canRetitle = String(canRetitle);
    item.dataset.canRemove = String(canRemove);
    const link = document.createElement('a');
    link.href = `/chat/${encodeURIComponent(room.name)}`;
    link.title = room.title || room.name;
    const name = document.createElement('span');
    name.className = 'chat-list-name';
    name.textContent = room.title || room.name;
    link.appendChild(name);
    if (tag) {
        const badge = document.createElement('span');
        badge.className = 'chat-list-tag';
        badge.setAttribute('aria-label', tagLabel || tag);
        badge.textContent = tag;
        link.appendChild(badge);
    }
    item.appendChild(link);
    if (!canRetitle && !canRemove) return item;
    // Our chat actions menu (chat-actions.js); our server checks again.
    const actions = document.createElement('button');
    actions.type = 'button';
    actions.className = 'chat-actions-btn';
    actions.dataset.chatActions = '';
    actions.setAttribute('aria-label', 'Chat actions');
    actions.title = 'Chat actions';
    actions.textContent = '⋯';
    item.appendChild(actions);
    return item;
}

// A guest's "Your chats" come from this browser's history; `current`
// names the open chat, if any. A room listed here leaves Public rooms, so
// no room shows twice (signed in, our server does the same).
function fillGuestChats(current) {
    const list = document.getElementById('your-chats');
    if (!list || list.dataset.signedIn === 'true') return;
    const chats = recentChats();
    const publicRowsByName = new Map();
    for (const r of document.querySelectorAll('#public-chats li[data-room-name]')) {
        const key = r.dataset.roomName;
        let bucket = publicRowsByName.get(key);
        if (!bucket) { bucket = []; publicRowsByName.set(key, bucket); }
        bucket.push(r);
    }
    chats.forEach(chat => {
        // What a guest may do with a room: rename one anyone may rename,
        // archive or delete one this browser made. Our server's own row
        // for it, when this page has one, knows best.
        const matchingRows = publicRowsByName.get(chat.name) || [];
        const row = matchingRows[0];
        const item = chatListItem({
            name: chat.name,
            title: (row && row.dataset.roomTitle) || chat.title,
            id: row ? Number(row.dataset.roomId) : chat.id,
            canRetitle: row ? row.dataset.canRetitle === 'true' : chat.anyoneMayRetitle === true,
            canRemove: row ? row.dataset.canRemove === 'true' : chat.mayRemove === true,
        });
        if (chat.name === current) item.querySelector('a').setAttribute('aria-current', 'page');
        list.appendChild(item);
        matchingRows.forEach(r => r.remove());
    });
    document.getElementById('your-chats-empty').hidden = chats.length > 0;
}

// "Your chats" shows the newest few, then "Show all (N)" opens the rest in
// place (fox, 2026-11-01); the open chat always shows. Signed in, the
// opened list ends with a link to every room of yours on our Rooms page.
const YOUR_CHATS_SHOWN = 5;

function collapseYourChats() {
    const list = document.getElementById('your-chats');
    if (!list || list.dataset.collapsed) return;
    const rows = [...list.children];
    const hidden = rows.slice(YOUR_CHATS_SHOWN).filter(row => !row.querySelector('[aria-current="page"]'));
    if (!hidden.length) return;
    list.dataset.collapsed = 'true';
    hidden.forEach(row => { row.hidden = true; });
    const more = document.createElement('button');
    more.type = 'button';
    more.className = 'sidebar-more sidebar-more-toggle';
    more.setAttribute('aria-expanded', 'false');
    more.setAttribute('aria-controls', 'your-chats');
    more.textContent = `Show all (${rows.length})`;
    let all = null;
    if (list.dataset.signedIn === 'true') {
        all = document.createElement('a');
        all.className = 'sidebar-more';
        all.href = '/browse?show=mine';
        all.textContent = 'All your rooms →';
        all.hidden = true;
    }
    more.addEventListener('click', () => {
        const open = more.getAttribute('aria-expanded') !== 'true';
        hidden.forEach(row => { row.hidden = !open; });
        more.setAttribute('aria-expanded', String(open));
        more.textContent = open ? 'Show fewer' : `Show all (${rows.length})`;
        if (all) all.hidden = !open;
    });
    list.after(more);
    if (all) more.after(all);
}

// A readable, unique room name: the first words of what the room is for
// plus a random tail, within our server's rule [a-z0-9][a-z0-9_-]{0,63}.
function newRoomName(words) {
    const lead = slugify(words.split(/\s+/).slice(0, 6).join(' ')).replace(/[-_]+$/, '').slice(0, 40);
    const tail = Math.random().toString(36).slice(2, 8);
    return (lead ? `${lead}-` : 'chat-') + tail;
}

// Make a new room named after `words` (home's first message, an
// activity's title): solo (only its owner, needs sign in) or a public
// chatroom. Resolves to our server's {id, name, is_private,
// anyone_may_retitle, may_remove}.
async function createChatRoom(words, isPrivate) {
    for (let attempt = 0; attempt < 3; attempt++) {
        const name = newRoomName(words);
        const response = await fetch('/api/rooms/create', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({name, is_private: Boolean(isPrivate)}),
        });
        const data = await response.json().catch(() => ({}));
        if (response.ok) {
            if (!data.room) throw new Error('Could not start a chat');
            return data.room;
        }
        if (data.error !== 'Room name already exists') throw new Error(data.error || 'Could not start a chat');
    }
    throw new Error('Could not find a free room name. Please try again.');
}

// Our home page hands its first message to the chat page it opens (our
// Activities page its `/activity <path>` command the same way): kept in
// sessionStorage (this tab only) & sent once that room's page has joined.
const PENDING_MESSAGE_KEY = 'pendingMessage';

// False when this browser will not let us write to sessionStorage at all
// (storage blocked or full): checked before creating a room or uploading files.
function canKeepPendingMessage() {
    try {
        const probe = PENDING_MESSAGE_KEY + ':probe';
        sessionStorage.setItem(probe, '1');
        sessionStorage.removeItem(probe);
        return true;
    } catch (e) {
        return false;
    }
}

// False when this browser would not keep it (storage blocked or full).
function keepPendingMessage(room, message, model, models) {
    try {
        const payload = {room, message, model};
        if (Array.isArray(models) && models.length >= 2) {
            payload.models = models.slice(0, 3);
        }
        sessionStorage.setItem(PENDING_MESSAGE_KEY, JSON.stringify(payload));
        return true;
    } catch (e) {
        return false;
    }
}

function takePendingMessage(roomName) {
    let pending = null;
    try {
        pending = JSON.parse(sessionStorage.getItem(PENDING_MESSAGE_KEY) || 'null');
        if (pending && pending.room === roomName) {
            sessionStorage.removeItem(PENDING_MESSAGE_KEY);
            return pending;
        }
    } catch (e) {}
    return null;
}

// A model picker (home & chat) while its list is on its way: it says
// "Loading models…" & is disabled, never "People only" (a walk of our
// app, 2026-11-10: a quick Send started a silent room). done() ends that,
// list or no list. wait() resolves true once it has ended, false after
// MODELS_WAIT_MS: Send waits on it, then sends with savedModel() if any.
const MODELS_WAIT_MS = 4000;
const MODELS_NOT_LOADED = 'Our model list has not loaded yet, so no model would answer. Wait a moment & send again.';

function savedModel() {
    try { return localStorage.getItem('selectedModel'); } catch (e) { return null; }
}

function modelsLoading(select) {
    const option = document.createElement('option');
    // Its value is what the picker held before ("None"): whoever else
    // reads the picker in this window gets what they always got.
    option.value = 'None';
    option.textContent = 'Loading models…';
    select.prepend(option);
    option.selected = true;
    select.disabled = true;
    select.dataset.loading = 'true';
    let settle;
    const settled = new Promise(resolve => { settle = resolve; });
    const picker = {
        loading: () => select.dataset.loading === 'true',
        done() {
            if (!picker.loading()) return;
            option.remove();
            delete select.dataset.loading;
            select.disabled = false;
            settle(true);
        },
        wait: () => picker.loading()
            ? Promise.race([settled, new Promise(resolve => setTimeout(() => resolve(false), MODELS_WAIT_MS))])
            : Promise.resolve(true),
    };
    return picker;
}

// Voices for a voice picker (chat & home): our speech service's list
// (/speech/voices, a minute's cache), the voice picked before (localStorage
// selectedVoice), else our default, foxhop. Option values are "model:voice".
// The picker shows only when there are voices (fox, 2026-11-02: home had
// none). Play & Read replies aloud speak in it.
const DEFAULT_VOICE = 'foxhop';
const VOICES_CACHE_MS = 60 * 1000;

function defaultVoice(values) {
    const voiceOf = value => value.split(':').pop().toLowerCase();
    return values.find(v => voiceOf(v) === DEFAULT_VOICE)
        || values.find(v => voiceOf(v).includes(DEFAULT_VOICE))
        || values[0];
}

function fillVoiceSelect(select, voicesData) {
    select.innerHTML = '';
    ((voicesData && voicesData.data) || []).forEach(modelData => {
        const voices = modelData.voices || [];
        if (!voices.length) return;
        const optgroup = document.createElement('optgroup');
        optgroup.label = modelData.id;
        voices.forEach(voice => {
            const option = document.createElement('option');
            option.value = `${modelData.id}:${voice}`;
            // Its group already names the speech model: the closed picker
            // shows the voice alone, which fits a phone ("tts-…" said nothing).
            option.textContent = voice;
            optgroup.appendChild(option);
        });
        select.appendChild(optgroup);
    });
    const values = Array.from(select.options).map(o => o.value);
    let saved = null;
    try { saved = localStorage.getItem('selectedVoice'); } catch (e) {}
    const initial = values.includes(saved) ? saved : defaultVoice(values);
    if (initial) select.value = initial;
    select.hidden = values.length === 0;
}

function hasAvailableVoices(voicesData) {
    return Array.isArray(voicesData && voicesData.data)
        && voicesData.data.some(m => Array.isArray(m && m.voices) && m.voices.length > 0);
}

function loadVoices(select) {
    if (!select) return;
    try {
        const cached = localStorage.getItem('voicesList');
        const until = parseInt(localStorage.getItem('voicesListExpiration'));
        if (cached && until && Date.now() < until) {
            const parsed = JSON.parse(cached);
            if (hasAvailableVoices(parsed)) {
                fillVoiceSelect(select, parsed);
                return;
            }
        }
    } catch (e) {}
    fetch('/speech/voices')
        .then(response => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return response.json();
        })
        .then(voicesData => {
            fillVoiceSelect(select, voicesData);
            if (hasAvailableVoices(voicesData)) {
                try {
                    localStorage.setItem('voicesList', JSON.stringify(voicesData));
                    localStorage.setItem('voicesListExpiration', Date.now() + VOICES_CACHE_MS);
                } catch (e) {}
            }
        })
        .catch(() => {
            // No voices (speech down): the picker stays out of sight
            select.innerHTML = '';
            select.hidden = true;
        });
}

// Asking & telling in our page, never by a browser's own confirm,
// prompt or alert dialogs: those block the page, can't be styled & look
// foreign on a phone.
//
// One modal, on a native <dialog> (showModal: focus stays inside, Escape
// closes, a backdrop). Cancel, Escape & a tap on the backdrop all mean no.
// Focus returns to whatever held it when we were asked.
let askCount = 0;

function askDialog({title, body, label, value, confirmLabel, danger}) {
    const asksText = label !== undefined;
    const opener = document.activeElement;
    const id = `ask-${++askCount}`;
    const dialog = document.createElement('dialog');
    dialog.className = 'ask-dialog';
    dialog.setAttribute('aria-labelledby', `${id}-title`);
    const form = document.createElement('form');
    form.className = 'ask-form';
    form.method = 'dialog';
    const heading = document.createElement('h2');
    heading.className = 'ask-title';
    heading.id = `${id}-title`;
    heading.textContent = title;
    form.appendChild(heading);
    if (body) {
        const words = document.createElement('p');
        words.className = 'ask-body';
        words.id = `${id}-body`;
        words.textContent = body;
        dialog.setAttribute('aria-describedby', words.id);
        form.appendChild(words);
    }
    let input = null;
    if (asksText) {
        const group = document.createElement('div');
        group.className = 'form-group';
        const fieldLabel = document.createElement('label');
        fieldLabel.htmlFor = `${id}-input`;
        fieldLabel.textContent = label;
        input = document.createElement('input');
        input.type = 'text';
        input.className = 'form-input';
        input.id = `${id}-input`;
        input.autocomplete = 'off';
        input.value = value || '';
        group.append(fieldLabel, input);
        form.appendChild(group);
    }
    const actions = document.createElement('div');
    actions.className = 'ask-actions';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn btn-secondary';
    cancel.dataset.ask = 'cancel';
    cancel.textContent = 'Cancel';
    const confirm = document.createElement('button');
    confirm.type = 'submit';
    confirm.className = danger ? 'btn btn-danger' : 'btn';
    confirm.dataset.ask = 'confirm';
    confirm.textContent = confirmLabel || 'OK';
    actions.append(cancel, confirm);
    form.appendChild(actions);
    dialog.appendChild(form);

    return new Promise(resolve => {
        // Answered at once, by whichever of these comes first: a dialog's
        // own `close` event is a queued task, & how soon it runs is the
        // browser's business (CI's Chrome never ran it in time, 2026-11-21).
        let answered = false;
        const answer = (yes) => {
            if (answered) return;
            answered = true;
            const said = asksText ? (yes ? input.value : null) : yes;
            if (dialog.open) dialog.close();
            dialog.remove();
            if (opener && opener !== document.body && opener.isConnected) opener.focus();
            resolve(said);
        };
        cancel.addEventListener('click', () => answer(false));
        // Enter in the field, or the confirm button itself.
        form.addEventListener('submit', event => {
            event.preventDefault();
            answer(true);
        });
        // The dialog has no padding: a click on it itself is its backdrop.
        // Only dismiss when the press itself started on the backdrop (so dragging
        // text selection out of an input never closes the dialog).
        let backdropDown = true;
        const markDown = event => { backdropDown = event.target === dialog; };
        dialog.addEventListener('pointerdown', markDown);
        dialog.addEventListener('mousedown', markDown);
        dialog.addEventListener('click', event => {
            const ok = backdropDown;
            backdropDown = true;
            if (event.target === dialog && ok) answer(false);
        });
        // Escape: the browser cancels, then closes; either way it is a no.
        dialog.addEventListener('cancel', () => queueMicrotask(() => answer(false)));
        dialog.addEventListener('close', () => answer(false));
        document.body.appendChild(dialog);
        dialog.showModal();
        if (input) {
            input.focus();
            input.select();
        } else {
            // Something that can't be undone starts on Cancel, so a stray
            // Enter never deletes.
            (danger ? cancel : confirm).focus();
        }
    });
}

/**
 * Ask yes or no. Resolves true only when the person confirms.
 * @param {object} options - title, body, confirmLabel, danger (red, & focus starts on Cancel)
 * @returns {Promise<boolean>}
 */
function askConfirm({title, body, confirmLabel, danger} = {}) {
    return askDialog({title, body, confirmLabel, danger});
}

/**
 * Ask for one line of text. Resolves what was typed, or null when cancelled.
 * @param {object} options - title, label, value (what the field starts with), confirmLabel
 * @returns {Promise<string|null>}
 */
function askText({title, label, value, confirmLabel} = {}) {
    return askDialog({title, label: label || title, value, confirmLabel: confirmLabel || 'Save'});
}

/**
 * Say something without stopping anyone: a quiet line atop our page that
 * leaves by itself (errors stay longer & are announced at once).
 * @param {string} message
 * @param {object} options - error: true for a failure
 * @returns {HTMLElement} the toast
 */
function toast(message, {error = false} = {}) {
    let stack = document.getElementById('toasts');
    if (!stack) {
        stack = document.createElement('div');
        stack.id = 'toasts';
        stack.className = 'toasts';
        document.body.appendChild(stack);
    }
    const line = document.createElement('div');
    line.className = error ? 'toast is-error' : 'toast';
    line.setAttribute('role', error ? 'alert' : 'status');
    const words = document.createElement('span');
    words.className = 'toast-text';
    words.textContent = message;
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'toast-close';
    close.setAttribute('aria-label', 'Dismiss');
    close.textContent = '×';
    close.addEventListener('click', () => line.remove());
    line.append(words, close);
    stack.appendChild(line);
    setTimeout(() => line.remove(), error ? 8000 : 5000);
    return line;
}
