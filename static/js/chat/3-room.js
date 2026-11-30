// Joining our room: model & voice pickers, users, sending, room list.
// Part of chat.html's script, split by concern; files load in order &
// share globals (see templates/chat.html). Config comes from CHAT_CONFIG.

// Function to sanitize the username
function sanitizeUsername(username) {
    // Split the username on commas and take the first part.
    // The backend denormalizes the user list in the room table via csv.
    return username.split(',')[0].trim();
}

// A message that is one fenced code block & nothing else copies as its code,
// without the fences (fox, 2026-11-08). Two blocks, words around one, or an
// unclosed fence (still streaming) copy as written: null.
function soleCodeBlockText(content) {
    const m = /^(`{3,}|~{3,})[^\n]*\n([\s\S]*?)\n?\1[ \t]*$/.exec((content || '').trim());
    if (!m) return null;
    const fence = new RegExp('^' + m[1][0] + '{' + m[1].length + ',}[ \\t]*$', 'm');
    return fence.test(m[2]) ? null : m[2];
}

// Function to copy message content to clipboard
// `button` is passed in: window.event is gone by the time the promise settles.
function copyMessageContent(content, button) {
    const code = soleCodeBlockText(content);
    navigator.clipboard.writeText(code === null ? content : code).then(() => {
        if (!button) return;
        const originalText = button.textContent;
        button.textContent = 'Copied!';
        setTimeout(() => {
            button.textContent = originalText;
        }, 2000);
    }).catch(err => {
        console.error('Error copying text: ', err);
    });
}

// Function to sync dropdowns and save to localStorage
function syncDropdownsAndQueryString() {
    const modelSelectDesktop = document.getElementById("model-select");
    const voiceSelectDesktop = document.getElementById("voice-select");
    // Get current values
    const currentModel = modelSelectDesktop.value;
    const currentVoice = voiceSelectDesktop.value;

    // Sync dropdowns
    modelSelectDesktop.value = currentModel;
    voiceSelectDesktop.value = currentVoice;

    // Save to localStorage for persistence
    storeValue('selectedModel', currentModel);
    storeValue('selectedVoice', currentVoice);
}

// Our composer grew & took height from the messages: at our newest message
// (or within 40px of it) before, we stay there; scrolled up, nothing moves.
// `scrollTopBefore` is where the messages were scrolled before the change,
// when our caller knows (measuring a textarea lets a browser move it).
// True when it pinned us to the bottom.
let chatPaneHeight = null;
function keepNewestInView(scrollTopBefore) {
    const chat = document.getElementById("chat");
    const before = chatPaneHeight;
    chatPaneHeight = chat.clientHeight;
    // First look, or more room: a browser keeps the bottom itself.
    if (before === null || chatPaneHeight >= before) return false;
    const top = scrollTopBefore === undefined ? chat.scrollTop : scrollTopBefore;
    if (chat.scrollHeight - top - before > 40) return false;
    chat.scrollTop = chat.scrollHeight;
    return true;
}

document.addEventListener('DOMContentLoaded', (event) => {
    const chatContainer = document.getElementById("chat");
    const modelSelectDesktop = document.getElementById("model-select");
    const voiceSelectDesktop = document.getElementById("voice-select");
    
    // Initialize auto-play TTS button state from localStorage
    updateAutoPlayTTSDisplay();

    // Initialize thinking button state from localStorage
    updateThinkingDisplay();
    updateBareDisplay();
    updateDoneChimeDisplay();
    updateCompareButtonDisplay();
    initRoomBrief();
    initShareControls();

    // Check for vision model availability (enables image hover descriptions)
    initVisionCapability();

    // Function to populate the model dropdown
    function populateModelDropdown(models) {
        chatModels.done();
        // Clear options starting from index 1 (preserve "None" at index 0)
        while (modelSelectDesktop.options.length > 1) {
            modelSelectDesktop.remove(1);
        }
        // Append new model options
        models.forEach(modelId => {
            const option = document.createElement('option');
            option.value = modelId;
            option.textContent = modelId;
            modelSelectDesktop.appendChild(option);
        });
        // Restore from localStorage (check if value exists in options)
        const storedModel = storedValue('selectedModel') || "None";
        const validOptions = Array.from(modelSelectDesktop.options).map(o => o.value);
        const modelToSelect = validOptions.includes(storedModel) ? storedModel : "None";
        modelSelectDesktop.value = modelToSelect;
        if (compareModels.length === 0 && modelToSelect !== "None") {
            compareModels = [modelToSelect];
        }
        renderCompareBar();
    }

    // Memoization with localStorage (1-minute cache)
    const cacheKey = 'modelList';
    const cacheExpirationKey = 'modelListExpiration';
    const cacheDuration = 60 * 1000; // 1 minute in milliseconds

    const cachedData = storedValue(cacheKey);
    const cachedExpiration = storedValue(cacheExpirationKey);

    let cachedModels = null;
    if (cachedData && cachedExpiration && Date.now() < parseInt(cachedExpiration)) {
        try { cachedModels = JSON.parse(cachedData); } catch (e) {}
    }
    if (Array.isArray(cachedModels)) {
        // A list fetched in the last minute (unreadable: fetched again)
        populateModelDropdown(cachedModels);
    } else {
        // Fetch from backend and update cache. Until it answers the picker
        // says it is loading (utils.js modelsLoading) & Send waits for it.
        chatModels = modelsLoading(modelSelectDesktop);
        fetch('/models')
            .then(response => {
                if (!response.ok) throw new Error(`HTTP ${response.status}`);
                return response.json();
            })
            .then(data => {
                const models = Array.isArray(data && data.models) ? data.models : [];
                populateModelDropdown(models);
                // Store in localStorage with expiration only when non-empty
                if (models.length > 0) {
                    storeValue(cacheKey, JSON.stringify(models));
                    storeValue(cacheExpirationKey, Date.now() + cacheDuration);
                }
            })
            .catch(error => {
                // No list: people only, & the picker says so.
                chatModels.done();
                console.error("Error fetching models:", error);
            });
    }

    // Voices: the same list, saved choice & default as our home page (utils.js)
    loadVoices(voiceSelectDesktop);

    // Scrolled up from our newest message: stop following the stream & offer ↓.
    const scrollBottomButton = document.getElementById('scroll-bottom-button');
    chatContainer.addEventListener('scroll', () => {
        const distanceFromBottom = chatContainer.scrollHeight - chatContainer.scrollTop - chatContainer.clientHeight;
        userHasScrolledUp = distanceFromBottom > 5;
        scrollBottomButton.hidden = distanceFromBottom < 120;
    });
    scrollBottomButton.addEventListener('click', () => {
        chatContainer.scrollTo({top: chatContainer.scrollHeight, behavior: 'smooth'});
        userHasScrolledUp = false;
    });

    // Whatever takes height from our messages (a long draft, attached
    // files, a phone's keyboard) keeps our newest message in view.
    keepNewestInView();
    new ResizeObserver(() => keepNewestInView()).observe(chatContainer);

    // NOTE: Model and voice restoration happens in populateModelDropdown() and
    // fillVoiceSelect() (utils.js) AFTER the async fetch completes. Don't set values
    // here or call syncDropdownsAndQueryString() - that would overwrite localStorage
    // with empty values before the dropdowns are populated.

    // Persist model & voice choices. Clicking or pressing Space/Enter/Arrow on
    // #model-select opens the unified Models chooser (pick 0–3 models, with
    // live filtering); programmatic/assistive `change` events stay in sync.
    modelSelectDesktop.addEventListener("change", () => {
        const val = modelSelectDesktop.value;
        compareModels = val && val !== "None" ? [val] : [];
        syncDropdownsAndQueryString();
        renderCompareBar();
    });
    modelSelectDesktop.addEventListener("mousedown", (event) => {
        if (event.button !== 0 || modelSelectDesktop.disabled) return;
        event.preventDefault();
        toggleComparePicker();
    });
    modelSelectDesktop.addEventListener("keydown", (event) => {
        if (modelSelectDesktop.disabled) return;
        if (event.key === " " || event.key === "Enter" || event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            toggleComparePicker();
        } else if (event.key === "Escape" && comparePickerOpen) {
            event.preventDefault();
            closeComparePicker();
        }
    });
    const messageInput = document.getElementById("message");
    if (messageInput) {
        messageInput.addEventListener("focus", () => {
            if (comparePickerOpen) closeComparePicker();
        });
    }
    document.addEventListener("mousedown", (event) => {
        if (!comparePickerOpen) return;
        const form = document.getElementById("message-form");
        if (form && !form.contains(event.target)) {
            closeComparePicker();
        }
    });
    voiceSelectDesktop.addEventListener("change", syncDropdownsAndQueryString);
});

// Join our room: on every connection, the first & each reconnect (a new
// connection is in no room until it asks). Our server answers with the
// room as it stands, so whatever we missed while away is put right
// (5-messages.js: previous_messages). Once per connection, however often
// we are asked.
let joinedConnection = null;
function joinRoom() {
    if (!socket.connected || joinedConnection === (socket.id || true)) return;
    joinedConnection = socket.id || true;
    socket.emit("join", {"username": sanitizeUsername(username), "room_name": room_name});
}
socket.on("connect", joinRoom);
socket.on("disconnect", () => { joinedConnection = null; });

// Called by chat.html once every chat script has loaded, so no event can
// arrive before its handler. A socket that connected already (it never
// should: base.html makes it with autoConnect off) joins now all the same.
// A guest with no name yet is asked first: we join once they have one.
function startChat() {
    if (needsGuestName) return askGuestName();
    if (socket.connected) joinRoom();
    else socket.connect();
}

// Our name step (templates/_name_step.html) takes our composer's place:
// nobody can send before they have a name, & a room is only heard once
// joined. Starting an activity waits too (it posts under a name). A
// message our home page handed over stays in sessionStorage until `joined`.
function askGuestName() {
    const step = document.getElementById("name-step");
    const waiting = [document.getElementById("message-form"), document.getElementById("activity-controls")];
    // No step on this page (it should be there for every guest): join as
    // "guest" sooner than leave someone on a page that can do nothing.
    if (!step) return joinAs("guest");
    const input = document.getElementById("guest-name");
    waiting.forEach(el => { if (el) el.hidden = true; });
    step.hidden = false;
    input.focus();
    step.addEventListener("submit", (event) => {
        event.preventDefault();
        if (!needsGuestName) return;
        step.hidden = true;
        waiting.forEach(el => { if (el) el.hidden = false; });
        joinAs(guestNameFrom(input.value));
        document.getElementById("message").focus();
    });
}

function joinAs(name) {
    username = name;
    needsGuestName = false;
    try { localStorage.setItem(GUEST_USERNAME_KEY, username); } catch (e) {}
    startChat();
}

// We hear our room now: remember it for our home page's "Your chats" and
// send the first message our home page handed over, if it was for here.
socket.on("joined", () => {
    if (!CHAT_CONFIG.isPrivate) rememberRecentChat(room_name);
    const pending = takePendingMessage(room_name);
    if (!pending || !pending.message) return;
    socket.emit("chat_message", {
        "username": username,
        "message": pending.message,
        "model": pending.model || "None",
        "room_name": room_name,
        "enable_thinking": enableThinking,
        "bare": bareReplies
    });
});

// The server decides our posting name: a signed-in display name, or a
// guest name that does not impersonate an account or a model.
socket.on("your_username", (data) => {
    if (data.username && data.username !== username) {
        username = data.username;
        if (!CHAT_CONFIG.signedIn) {
            try { localStorage.setItem(GUEST_USERNAME_KEY, username); } catch (e) {}
        }
    }
});

socket.on("access_denied", () => {
    forgetRecentChat(room_name);
    const chat = document.getElementById("chat");
    chat.textContent = "This is a solo chat. Sign in as its owner to open it.";
});

// Function to update the active and inactive user lists in the DOM
function updateUserLists(activeUsers, inactiveUsers) {
    const activeUserListElement = document.getElementById("active-users");
    const inactiveUserListElement = document.getElementById("inactive-users");

    activeUserListElement.innerHTML = ''; // Clear the current list
    inactiveUserListElement.innerHTML = ''; // Clear the current list
    // A heading over nobody says nothing: each list shows with its heading
    // only while it has someone in it.
    document.getElementById("active-users-list").hidden = !activeUsers.length;
    document.getElementById("inactive-users-list").hidden = !inactiveUsers.length;

    // Populate the list with active users (desktop)
    activeUsers.forEach(user => {
        const userItem = document.createElement("li");
        // If it's the logged-in user, make it clickable to profile
        if (user === username) {
            const userLink = document.createElement("a");
            userLink.href = "/profile";
            userLink.textContent = user;
            userLink.style.color = "var(--text-primary)";
            userLink.style.textDecoration = "none";
            userItem.appendChild(userLink);
        } else {
            userItem.textContent = user;
        }
        activeUserListElement.appendChild(userItem);
    });

    // Populate the list with inactive users (desktop)
    inactiveUsers.forEach(user => {
        const userItem = document.createElement("li");
        // If it's the logged-in user, make it clickable to profile
        if (user === username) {
            const userLink = document.createElement("a");
            userLink.href = "/profile";
            userLink.textContent = user;
            userLink.style.color = "var(--text-secondary)";
            userLink.style.textDecoration = "none";
            userItem.appendChild(userLink);
        } else {
            userItem.textContent = user;
        }
        inactiveUserListElement.appendChild(userItem);
    });

}

// Update user lists whenever the event is received
// Who came & went, folded into one quiet line at the bottom of the chat
// instead of a line per join (fox, 2026-11-01: trash piled up). A person
// who leaves & comes back within a minute (a refresh) cancels out; our own
// joins never show (Active users lists everyone).
const PRESENCE_SETTLE_MS = 60000;
let presenceLine = null;
const presenceShown = new Map();  // username -> what the line says they did
const presenceLast = new Map();   // username -> {action, at}, for refreshes

socket.on("presence", (data) => {
    if (!data || !data.username || data.username === username) return;
    const chat = document.getElementById("chat");
    // Anything said since starts a new line; the old one stays where it was.
    if (presenceLine && presenceLine !== chat.lastElementChild) {
        presenceLine = null;
        presenceShown.clear();
    }
    const now = Date.now();
    const last = presenceLast.get(data.username);
    presenceLast.set(data.username, {action: data.action, at: now});
    const refresh = last && last.action !== data.action && now - last.at < PRESENCE_SETTLE_MS;
    if (refresh && presenceShown.has(data.username)) presenceShown.delete(data.username);
    else presenceShown.set(data.username, data.action);
    if (!presenceShown.size) {
        if (presenceLine) presenceLine.remove();
        presenceLine = null;
        return;
    }
    if (!presenceLine) {
        presenceLine = document.createElement("div");
        presenceLine.className = "presence-line";
        chat.appendChild(presenceLine);
    }
    presenceLine.textContent = [...presenceShown].map(([name, action]) => `${name} ${action}`).join(" · ");
});

// The conversation's size, in the room controls (not a chat line).
socket.on("room_stats", (data) => {
    const stat = document.getElementById("room-token-estimate");
    if (!stat || !data || !Number.isFinite(data.tokens)) return;
    // The room's total, & what the next reply sends of its model's window:
    // a reply reads only the latest messages, so the total is no fullness.
    let text = `Conversation: about ${data.tokens.toLocaleString()} tokens`;
    if (Number.isFinite(data.next) && Number.isFinite(data.window)) {
        text += ` · next reply sends about ${data.next.toLocaleString()} of ${data.window.toLocaleString()}`;
    }
    stat.textContent = text;
    stat.hidden = false;
});

socket.on("active_users", (data) => {
    updateUserLists(data.active_users, data.inactive_users);
});

// Auto-grow textarea as user types (attached before keepDraft so a restored
// multi-line draft sizes the box immediately on its synthetic input event).
const messageBox = document.getElementById("message");
messageBox.addEventListener("input", function() {
    const chat = document.getElementById("chat");
    const scrolledTo = chat.scrollTop;
    // Reset height to auto to get the correct scrollHeight
    this.style.height = 'auto';
    // Set height to scrollHeight to fit content
    this.style.height = this.scrollHeight + 'px';
    // A taller draft never covers our newest message; someone reading
    // further up stays where they were.
    if (!keepNewestInView(scrolledTo)) chat.scrollTop = scrolledTo;
});

// Attach & speak (static/js/composer.js), in our message box.
const chatTools = composerTools(document.getElementById("message-form"), messageBox);
// This room's unsent words, kept apart from home's & every other room's.
const chatDraft = keepDraft(messageBox, "room:" + room_name);
// Enter or Send again while files upload must not send them twice.
let uploadingFiles = false;
// Our model picker while its list loads (set where the list is fetched);
// a Send in that window waits for it, once.
let chatModels = {loading: () => false, done() {}, wait: () => Promise.resolve(true)};
let waitingForModels = false;

// Function to handle sending the message. Attached files upload first & go
// as links below the text; if one fails, nothing is sent.
async function sendMessage() {
    const messageTextarea = document.getElementById("message");
    let model = document.getElementById("model-select").value;
    // A Send faster than our model list waits for it; a list that never
    // comes sends with the model picked before, never silently with none.
    if (chatModels.loading()) {
        if (waitingForModels) return;
        waitingForModels = true;
        const loaded = await chatModels.wait();
        waitingForModels = false;
        model = loaded ? document.getElementById("model-select").value : savedModel();
        if (!model) {
            chatTools.say(MODELS_NOT_LOADED);
            return;
        }
    }
    const message = messageTextarea.value;
    let messageToSend = message.trim();
    if (uploadingFiles) return;
    if (chatTools.hasFiles()) {
        uploadingFiles = true;
        try {
            const links = await chatTools.uploadAll(room_name);
            messageToSend = [messageToSend, links].filter(Boolean).join("\n\n");
        } catch (error) {
            chatTools.say(error.message);
            return;
        } finally {
            uploadingFiles = false;
        }
    }

    if (messageToSend !== "") {  // Ensure we're not sending empty messages
        const payload = {
            "username": username,
            "message": messageToSend,
            "model": model,  // Pass model as a separate attribute
            "room_name": room_name,
            "enable_thinking": enableThinking,  // false => ask model to skip chain-of-thought
            "bare": bareReplies  // true => the conversation alone, no tools
        };
        if (compareModels.length >= 2) {
            payload.models = compareModels.slice(0, 3);
            payload.model = payload.models[0];
        }
        if (comparePickerOpen) closeComparePicker();
        socket.emit("chat_message", payload);
        chatDraft.clear();
        messageTextarea.value = "";
        // Reset textarea height after sending
        messageTextarea.style.height = 'auto';
        keepNewestInView();
    }
}

// Direct quick-send for follow-up chips and multiple-choice buttons: emits
// the chosen text without overwriting the composer draft or uploading queued files.
async function sendQuickMessage(text) {
    const messageToSend = String(text || "").trim();
    if (!messageToSend) return;
    let model = document.getElementById("model-select").value;
    if (chatModels.loading()) {
        if (waitingForModels) return;
        waitingForModels = true;
        const loaded = await chatModels.wait();
        waitingForModels = false;
        model = loaded ? document.getElementById("model-select").value : savedModel();
        if (!model) {
            chatTools.say(MODELS_NOT_LOADED);
            return;
        }
    }
    const payload = {
        "username": username,
        "message": messageToSend,
        "model": model,
        "room_name": room_name,
        "enable_thinking": enableThinking,
        "bare": bareReplies
    };
    if (compareModels.length >= 2) {
        payload.models = compareModels.slice(0, 3);
        payload.model = payload.models[0];
    }
    socket.emit("chat_message", payload);
}

// Our Stop button shows while a reply streams in this room (the server
// counts them) & ends them all; what they wrote so far stays.
// When the last reply streaming here ends after a wait (15s or more), or
// while this tab is in the background, a soft chime says it is done.
let streamingSince = null;
const CHIME_AFTER_MS = 15000;
socket.on("replies_streaming", (data) => {
    const count = data && data.count;
    // Every reply here has ended (stopped or finished on its own): a stop
    // waiting on them is done, & a note that one seemed lost is moot.
    if (!count && stopping) endStopping("Stopped.");
    else if (!count) stopStatus("");
    document.getElementById("stop-button").hidden = !count;
    if (count && streamingSince === null) streamingSince = Date.now();
    if (!count && streamingSince !== null) {
        const took = Date.now() - streamingSince;
        streamingSince = null;
        if (doneChime && (took >= CHIME_AFTER_MS || document.hidden)) playDoneChime();
    }
});

// Stopping takes our server a second or three. From the click, in the
// same frame: Stop spins & reads "Stopping…" (busy & disabled, so a second
// press sends nothing), each streaming reply dims with a "stopping…" note
// (#chat.replies-stopping), & a polite status says it. It ends when every
// reply here has ended (replies_streaming 0), or at once when our server
// answers that nothing was left (stop_received 0). With no end within
// stopConfirmMs (a dropped socket, a lost stop) Stop comes back, with a
// quiet note, to be pressed again: never stuck on "Stopping…".
let stopping = null;  // {timer, received} while a stop waits on our server
let stopConfirmMs = 8000;  // tests/functional/test_stop_ui.py shortens it

function stopStatus(text, note) {
    const status = document.getElementById("stop-status");
    status.textContent = text;
    status.classList.toggle("is-note", Boolean(note));
}

function showStopping(on) {
    const button = document.getElementById("stop-button");
    button.disabled = on;
    button.setAttribute("aria-busy", String(on));
    button.setAttribute("aria-label", on ? "Stopping…" : "Stop the reply");
    document.getElementById("chat").classList.toggle("replies-stopping", on);
}

function stopReplies() {
    if (stopping) return;
    showStopping(true);
    const replies = document.querySelectorAll("#chat .message-wrapper[data-streaming]").length;
    stopStatus(replies > 1 ? `Stopping ${replies} replies…` : "Stopping the reply…");
    stopping = {received: false, timer: setTimeout(stopUnconfirmed, stopConfirmMs)};
    socket.emit("stop_replies", {"room_name": room_name});
}

function endStopping(said, note) {
    if (!stopping) return;
    clearTimeout(stopping.timer);
    stopping = null;
    showStopping(false);
    stopStatus(said, note);
}

function stopUnconfirmed() {
    endStopping(stopping.received
        ? "Our server has the stop, but a reply has not ended yet. Press Stop again if it keeps going."
        : "Stop may not have reached our server. Press Stop to try again.", true);
}

socket.on("stop_received", (data) => {
    if (!stopping) return;
    stopping.received = true;
    if (!(data && data.count)) {
        endStopping("Stopped.");
        document.getElementById("stop-button").hidden = true;
    }
});

// Function to handle deleting a message
function deleteMessage(messageId, room_name) {
    socket.emit("delete_message", {"message_id": messageId, "room_name": room_name});
}

// Undo a delete: the message returns for everyone in the room.
function restoreMessage(messageId, room_name) {
    socket.emit("restore_message", {"message_id": messageId, "room_name": room_name});
}

// Event listener for form submission to send a message
document.getElementById("message-form").addEventListener("submit", (e) => {
    e.preventDefault();
    sendMessage();
});

// Event listener for the Enter key press in the textarea to send a message
document.getElementById("message").addEventListener("keydown", function(e) {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendMessage();
    }
});

// Socket event for updating the room title
socket.on("update_room_title", (data) => {
    document.title = data.title; // Update the window's title
    document.getElementById("chat-title").textContent = data.title;
    if (!CHAT_CONFIG.isPrivate) rememberRecentChat(room_name, data.title);
    // Every row showing this room, a guest's (no id, from this browser's
    // history) as much as a signed-in one's (chat-actions.js).
    if (data.title) showRoomTitle({name: room_name}, data.title);
});

// A new or retitled room, live in our sidebar (_app_sidebar.html). Rows
// come from chatListItem() in utils.js, the same markup the server renders.
socket.on('update_room_list', function(updatedRoom) {
    // A room sits in one list (yours, else public); rename every row of
    // it all the same, found by its name: a guest's rows (this browser's
    // history) may carry no id.
    const rows = document.querySelectorAll(`#app-sidebar li[data-room-name="${CSS.escape(updatedRoom.name)}"]`);
    if (rows.length) {
        if (updatedRoom.title) {
            showRoomTitle(updatedRoom, updatedRoom.title);
            retitleRecentChat(updatedRoom.name, updatedRoom.title);
        }
    } else if (updatedRoom.is_new) {
        const list = document.getElementById(updatedRoom.is_private ? 'your-chats' : 'public-chats');
        if (!list) return;
        // A solo room's news reaches only its owner, who may do anything
        // with it; a public one offers what anyone may do.
        const room = {
            ...updatedRoom,
            canRetitle: updatedRoom.is_private || updatedRoom.anyone_may_retitle === true,
            canRemove: Boolean(updatedRoom.is_private),
        };
        list.prepend(chatListItem(room, updatedRoom.is_private ? '🔒' : '', 'solo'));
        if (updatedRoom.is_private) document.getElementById('your-chats-empty').hidden = true;
    }
});

// Helper function to enable and wire download button
function enableDownloadButton(messageId, playButton, audioSource, voice) {
    const messageWrapper = playButton.closest('.message-wrapper');
    if (!messageWrapper) return;

    const downloadButton = messageWrapper.querySelector('.tts-download-button');
    // Use == instead of === because dataset values are strings, messageId might be number
    if (downloadButton && downloadButton.dataset.messageId == messageId) {
        if (downloadButton._downloadUrl && downloadButton._downloadUrl !== audioSource) {
            URL.revokeObjectURL(downloadButton._downloadUrl);
            downloadButton._downloadUrl = null;
        }
        downloadButton.style.display = "inline-block";
        if (typeof Blob !== "undefined" && audioSource instanceof Blob) {
            downloadButton.onclick = () => {
                const url = URL.createObjectURL(audioSource);
                const link = document.createElement('a');
                link.href = url;
                link.download = `tts-${messageId}-${voice}.${AUDIO_FORMAT.format}`;
                link.click();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
            };
        } else {
            downloadButton._downloadUrl = audioSource;
            downloadButton.onclick = () => {
                const link = document.createElement('a');
                link.href = audioSource;
                link.download = `tts-${messageId}-${voice}.${AUDIO_FORMAT.format}`;
                link.click();
            };
        }
    }
}

// =========================================================================
// Unified Model Chooser: pick 0 (people only), 1, or 2-3 models to compare
// =========================================================================

let compareFilterText = '';

function availableCompareModels() {
    const select = document.getElementById('model-select');
    if (!select) return [];
    return Array.from(select.options)
        .filter((opt) => !opt.disabled && opt.value && opt.value !== 'None')
        .map((opt) => opt.value);
}

function syncModelSelectFromSelection(persist) {
    const select = document.getElementById('model-select');
    if (!select) return;
    const desired = compareModels.length > 0 ? compareModels[0] : 'None';
    if (!select.disabled) {
        const hasOption = Array.from(select.options).some((opt) => opt.value === desired);
        if (hasOption && select.value !== desired) {
            select.value = desired;
        }
        if (persist) {
            storeValue('selectedModel', select.value);
        }
    }
    select.setAttribute('aria-expanded', String(comparePickerOpen));
    const pick = select.closest('.composer-pick-model');
    if (pick) {
        if (compareModels.length >= 2) {
            pick.dataset.compareExtra = `+${compareModels.length - 1}`;
        } else {
            delete pick.dataset.compareExtra;
        }
    }
}

function updateCompareButtonDisplay() {
    syncModelSelectFromSelection(false);
}

function closeComparePicker(clearSelection) {
    comparePickerOpen = false;
    compareFilterText = '';
    if (clearSelection) {
        compareModels = [];
        syncModelSelectFromSelection(true);
    }
    renderCompareBar();
}

function stopCompareMode() {
    comparePickerOpen = false;
    compareFilterText = '';
    // Keep the primary model so exiting compare returns cleanly to single-model chat.
    compareModels = compareModels.length > 0 ? [compareModels[0]] : [];
    syncModelSelectFromSelection(true);
    renderCompareBar();
}

function setPeopleOnly() {
    compareModels = [];
    syncModelSelectFromSelection(true);
    renderCompareBar();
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
        const idx = compareModels.indexOf(modelId);
        if (idx >= 0) compareModels.splice(idx, 1);
        syncModelSelectFromSelection(true);
        renderCompareBar();
    });
    chip.appendChild(removeBtn);
    return chip;
}

function renderComparePills(listEl, available) {
    listEl.textContent = '';
    if (available.length === 0) {
        const empty = document.createElement('span');
        empty.className = 'form-hint';
        empty.textContent = 'Models are still loading…';
        listEl.appendChild(empty);
        return;
    }
    const query = compareFilterText.trim().toLowerCase();
    const filtered = query
        ? available.filter((id) => id.toLowerCase().includes(query))
        : available;

    // Include "People only" first when no filter hides it.
    if (!query || 'people only no model none'.includes(query)) {
        const noneSelected = compareModels.length === 0;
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
        nonePill.addEventListener('click', () => {
            setPeopleOnly();
        });
        listEl.appendChild(nonePill);
    }

    if (filtered.length === 0 && query) {
        const empty = document.createElement('span');
        empty.className = 'form-hint';
        empty.textContent = `No models match "${compareFilterText.trim()}".`;
        listEl.appendChild(empty);
        return;
    }

    filtered.forEach((modelId) => {
        const selected = compareModels.includes(modelId);
        const pill = document.createElement('button');
        pill.type = 'button';
        pill.className = selected ? 'compare-model-pill is-selected' : 'compare-model-pill';
        pill.setAttribute('aria-pressed', String(selected));
        if (selected) {
            const check = document.createElement('span');
            check.className = 'compare-pill-check';
            check.setAttribute('aria-hidden', 'true');
            check.textContent = '✓';
            pill.appendChild(check);
        }
        const label = document.createElement('span');
        label.textContent = modelId;
        pill.appendChild(label);
        pill.addEventListener('click', () => {
            const idx = compareModels.indexOf(modelId);
            if (idx >= 0) {
                compareModels.splice(idx, 1);
            } else if (compareModels.length >= 3) {
                toast('Pick up to 3 models at a time.');
                return;
            } else {
                compareModels.push(modelId);
            }
            syncModelSelectFromSelection(true);
            renderCompareBar();
        });
        listEl.appendChild(pill);
    });
}

function renderCompareBar() {
    const bar = document.getElementById('compare-models-bar');
    if (!bar) return;
    const available = availableCompareModels();
    if (available.length > 0) {
        compareModels = compareModels.filter((m) => available.includes(m)).slice(0, 3);
    }

    syncModelSelectFromSelection(false);

    // Collapsed + 0 or 1 model: composer's #model-select already shows it cleanly.
    if (!comparePickerOpen && compareModels.length < 2) {
        bar.hidden = true;
        bar.className = 'compare-models-bar';
        bar.textContent = '';
        return;
    }

    // Collapsed + 2-3 models selected: compact active compare strip above composer.
    if (!comparePickerOpen) {
        bar.hidden = false;
        bar.className = 'compare-models-bar is-summary';
        bar.textContent = '';

        const head = document.createElement('div');
        head.className = 'compare-models-head';

        const badge = document.createElement('span');
        badge.className = 'compare-summary-label';
        badge.textContent = `Comparing ${compareModels.length} models`;
        head.appendChild(badge);

        const actions = document.createElement('div');
        actions.className = 'compare-summary-actions';

        const editBtn = document.createElement('button');
        editBtn.type = 'button';
        editBtn.className = 'compare-bar-action';
        editBtn.textContent = 'Edit';
        editBtn.title = 'Choose models';
        editBtn.addEventListener('click', () => {
            comparePickerOpen = true;
            renderCompareBar();
        });
        actions.appendChild(editBtn);

        const stopBtn = document.createElement('button');
        stopBtn.type = 'button';
        stopBtn.className = 'compare-bar-action compare-bar-stop';
        stopBtn.textContent = 'Stop';
        stopBtn.title = `Stop comparing (keep ${compareModels[0]})`;
        stopBtn.setAttribute('aria-label', 'Stop comparing models');
        stopBtn.addEventListener('click', stopCompareMode);
        actions.appendChild(stopBtn);

        head.appendChild(actions);
        bar.appendChild(head);

        const chips = document.createElement('div');
        chips.className = 'compare-selected-strip';
        compareModels.forEach((m) => chips.appendChild(buildSelectedChip(m)));
        bar.appendChild(chips);

        keepNewestInView();
        return;
    }

    // Expanded unified Models chooser panel.
    const filterHadFocus = document.activeElement && document.activeElement.id === 'compare-filter-input';
    const filterSelStart = filterHadFocus ? document.activeElement.selectionStart : null;
    const filterSelEnd = filterHadFocus ? document.activeElement.selectionEnd : null;

    bar.hidden = false;
    bar.className = 'compare-models-bar is-expanded';
    bar.textContent = '';

    const head = document.createElement('div');
    head.className = 'compare-models-head';

    const label = document.createElement('span');
    label.className = 'compare-models-label';
    if (compareModels.length === 0) {
        label.textContent = 'Models · People only (pick 1–3)';
    } else if (compareModels.length === 1) {
        label.textContent = 'Models · 1 selected (add up to 2 to compare)';
    } else {
        label.textContent = `Models · Comparing ${compareModels.length}/3`;
    }
    head.appendChild(label);

    const headActions = document.createElement('div');
    headActions.className = 'compare-head-actions';

    if (compareModels.length >= 2) {
        const singleBtn = document.createElement('button');
        singleBtn.type = 'button';
        singleBtn.className = 'compare-bar-action compare-bar-stop';
        singleBtn.textContent = 'Clear';
        singleBtn.title = 'Clear selection (people only)';
        singleBtn.addEventListener('click', setPeopleOnly);
        headActions.appendChild(singleBtn);
    }

    const doneBtn = document.createElement('button');
    doneBtn.type = 'button';
    doneBtn.className = 'compare-bar-action compare-bar-done';
    doneBtn.textContent = 'Done';
    doneBtn.title = 'Close model chooser and keep current selection';
    doneBtn.addEventListener('click', () => closeComparePicker(false));
    headActions.appendChild(doneBtn);

    head.appendChild(headActions);
    bar.appendChild(head);

    const list = document.createElement('div');
    list.className = 'compare-models-list';
    list.setAttribute('role', 'group');
    list.setAttribute('aria-label', 'Choose 1 to 3 models');

    // Keep selected models pinned first so they stay visible while picking.
    const orderedAvailable = available.slice().sort((a, b) => {
        const ia = compareModels.indexOf(a);
        const ib = compareModels.indexOf(b);
        if (ia >= 0 && ib >= 0) return ia - ib;
        if (ia >= 0) return -1;
        if (ib >= 0) return 1;
        return 0;
    });

    if (available.length > 8) {
        const filterInput = document.createElement('input');
        filterInput.type = 'search';
        filterInput.id = 'compare-filter-input';
        filterInput.className = 'compare-filter-input';
        filterInput.placeholder = `Filter ${available.length} models…`;
        filterInput.setAttribute('aria-label', 'Filter models');
        filterInput.value = compareFilterText;
        filterInput.addEventListener('input', () => {
            compareFilterText = filterInput.value;
            renderComparePills(list, orderedAvailable);
        });
        filterInput.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') {
                event.preventDefault();
                closeComparePicker(false);
            }
        });
        bar.appendChild(filterInput);
        if (filterHadFocus) {
            requestAnimationFrame(() => {
                filterInput.focus();
                if (filterSelStart !== null && filterSelEnd !== null) {
                    try { filterInput.setSelectionRange(filterSelStart, filterSelEnd); } catch (e) {}
                }
            });
        }
    }

    renderComparePills(list, orderedAvailable);
    bar.appendChild(list);
    keepNewestInView();
}

function openModelChooser() {
    if (!comparePickerOpen) {
        comparePickerOpen = true;
        if (compareModels.length === 0) {
            const current = document.getElementById('model-select')?.value;
            if (current && current !== 'None' && availableCompareModels().includes(current)) {
                compareModels = [current];
            }
        }
        renderCompareBar();
    }
    if (window.innerWidth <= 768 && typeof closeDrawer === 'function') {
        closeDrawer();
    }
    const filter = document.getElementById('compare-filter-input');
    if (filter) filter.focus();
}

function toggleComparePicker() {
    if (comparePickerOpen) {
        closeComparePicker(false);
        return;
    }
    openModelChooser();
}

window.openModelChooser = openModelChooser;
window.toggleComparePicker = toggleComparePicker;
window.closeComparePicker = closeComparePicker;
window.stopCompareMode = stopCompareMode;
window.renderCompareBar = renderCompareBar;

// =========================================================================
// Room Brief: per-room custom instructions shared with everyone in the room
// =========================================================================

function syncRoomBriefUI(text) {
    roomBriefText = String(text || '');
    const input = document.getElementById('room-brief-input');
    if (input && input.value !== roomBriefText) {
        input.value = roomBriefText;
    }
    const hasBrief = Boolean(roomBriefText.trim());
    const pill = document.getElementById('room-brief-pill');
    if (pill) {
        pill.hidden = !hasBrief;
    }
    const badge = document.getElementById('room-brief-badge');
    if (badge) {
        badge.hidden = !hasBrief;
    }
}

function initRoomBrief() {
    const guidanceEl = document.getElementById('room-base-guidance');
    const guidanceText = (window.CHAT_CONFIG && window.CHAT_CONFIG.baseGuidance) || '';
    if (guidanceEl) {
        if (guidanceText) {
            guidanceEl.textContent = guidanceText;
        } else {
            const fold = guidanceEl.closest('details');
            if (fold) fold.hidden = true;
        }
    }
    syncRoomBriefUI(roomBriefText);
    const canEdit = Boolean(window.CHAT_CONFIG && window.CHAT_CONFIG.canEditBrief);
    const input = document.getElementById('room-brief-input');
    const actions = document.getElementById('room-brief-actions');
    if (input) input.disabled = !canEdit;
    if (actions) actions.hidden = !canEdit;
}

async function saveRoomBrief() {
    if (!window.CHAT_CONFIG || !CHAT_CONFIG.roomId || !CHAT_CONFIG.canEditBrief) return;
    const input = document.getElementById('room-brief-input');
    const saveBtn = document.getElementById('room-brief-save-btn');
    const clearBtn = document.getElementById('room-brief-clear-btn');
    if (!input) return;
    const instructions = input.value;
    if (saveBtn) saveBtn.disabled = true;
    if (clearBtn) clearBtn.disabled = true;
    try {
        const response = await fetch(`/api/rooms/${CHAT_CONFIG.roomId}/instructions`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ instructions }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            toast(data.error || 'Could not save room brief.', { error: true });
            return;
        }
        const saved = data.instructions !== undefined ? data.instructions : instructions;
        syncRoomBriefUI(saved);
        toast(roomBriefText.trim() ? 'Room brief saved' : 'Room brief cleared');
    } catch (error) {
        toast('Could not save room brief. Please try again.', { error: true });
    } finally {
        if (saveBtn) saveBtn.disabled = false;
        if (clearBtn) clearBtn.disabled = false;
    }
}

async function clearRoomBrief() {
    if (!window.CHAT_CONFIG || !CHAT_CONFIG.roomId || !CHAT_CONFIG.canEditBrief) return;
    const input = document.getElementById('room-brief-input');
    if (!input) return;
    if (!input.value.trim() && !roomBriefText.trim()) return;
    input.value = '';
    await saveRoomBrief();
}

function openBriefEditor() {
    if (window.innerWidth <= 768 && typeof openDrawer === 'function') {
        openDrawer('controls');
    }
    const details = document.getElementById('room-brief-details');
    if (details) details.open = true;
    const section = document.getElementById('room-brief-section');
    if (section) section.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    const input = document.getElementById('room-brief-input');
    if (input && !input.disabled) input.focus();
}

socket.on('room_instructions_updated', (data) => {
    if (!data) return;
    if (data.room_name && data.room_name !== room_name) return;
    syncRoomBriefUI(data.instructions || '');
});

window.saveRoomBrief = saveRoomBrief;
window.clearRoomBrief = clearRoomBrief;
window.openBriefEditor = openBriefEditor;

// =========================================================================
// Read-Only Share Link: create, copy, rotate, and revoke unlisted links
// =========================================================================

function shareUrlFromToken(tokenOrUrl) {
    if (!tokenOrUrl) return '';
    const text = String(tokenOrUrl);
    if (/^https?:\/\//i.test(text)) return text;
    if (text.startsWith('/')) return window.location.origin + text;
    return `${window.location.origin}/s/${encodeURIComponent(text)}`;
}

function renderShareControls(token, serverUrl) {
    roomShareToken = token || null;
    const empty = document.getElementById('room-share-empty');
    const active = document.getElementById('room-share-active');
    const urlInput = document.getElementById('room-share-url');
    const badge = document.getElementById('room-share-badge');
    if (badge) badge.hidden = !roomShareToken;
    if (!empty || !active) return;
    if (roomShareToken) {
        empty.hidden = true;
        active.hidden = false;
        if (urlInput) urlInput.value = shareUrlFromToken(serverUrl || roomShareToken);
    } else {
        empty.hidden = false;
        active.hidden = true;
        if (urlInput) urlInput.value = '';
    }
}

function initShareControls() {
    renderShareControls(roomShareToken);
}

function copyShareLink(explicitUrl) {
    const input = document.getElementById('room-share-url');
    const url = explicitUrl || (input && input.value) || shareUrlFromToken(roomShareToken);
    if (!url) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(url).then(() => {
            toast('Share link copied');
        }).catch(() => {
            toast('Could not copy share link. Copy it from the box instead.', { error: true });
        });
    } else if (input) {
        input.focus();
        input.select();
        toast('Select and copy the link above.');
    }
}

async function createShareLink() {
    if (!window.CHAT_CONFIG || !CHAT_CONFIG.roomId) return;
    const btn = document.getElementById('room-share-create-btn');
    if (btn) btn.disabled = true;
    try {
        const response = await fetch(`/api/rooms/${CHAT_CONFIG.roomId}/share`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({}),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            toast(data.error || 'Could not create share link.', { error: true });
            return;
        }
        const token = data.token || data.share_token || null;
        const fullUrl = shareUrlFromToken(data.url || token);
        renderShareControls(token, data.url || token);
        copyShareLink(fullUrl);
    } catch (error) {
        toast('Could not create share link. Please try again.', { error: true });
    } finally {
        if (btn) btn.disabled = false;
    }
}

async function rotateShareLink() {
    if (!window.CHAT_CONFIG || !CHAT_CONFIG.roomId) return;
    const ok = await askConfirm({
        title: 'Rotate this share link?',
        body: 'The current link will stop working and a new read-only link will be created.',
        confirmLabel: 'Rotate link',
        danger: true,
    });
    if (!ok) return;
    const btn = document.getElementById('room-share-rotate-btn');
    if (btn) btn.disabled = true;
    try {
        const response = await fetch(`/api/rooms/${CHAT_CONFIG.roomId}/share`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ regenerate: true }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            toast(data.error || 'Could not rotate share link.', { error: true });
            return;
        }
        const token = data.token || data.share_token || null;
        const fullUrl = shareUrlFromToken(data.url || token);
        renderShareControls(token, data.url || token);
        copyShareLink(fullUrl);
    } catch (error) {
        toast('Could not rotate share link. Please try again.', { error: true });
    } finally {
        if (btn) btn.disabled = false;
    }
}

async function revokeShareLink() {
    if (!window.CHAT_CONFIG || !CHAT_CONFIG.roomId) return;
    const ok = await askConfirm({
        title: 'Revoke this share link?',
        body: 'Anyone with the current link will no longer be able to read this room.',
        confirmLabel: 'Revoke link',
        danger: true,
    });
    if (!ok) return;
    const btn = document.getElementById('room-share-revoke-btn');
    if (btn) btn.disabled = true;
    try {
        const response = await fetch(`/api/rooms/${CHAT_CONFIG.roomId}/share`, {
            method: 'DELETE',
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            toast(data.error || 'Could not revoke share link.', { error: true });
            return;
        }
        renderShareControls(null);
        toast('Share link revoked');
    } catch (error) {
        toast('Could not revoke share link. Please try again.', { error: true });
    } finally {
        if (btn) btn.disabled = false;
    }
}

function openSharePanel() {
    if (window.innerWidth <= 768 && typeof openDrawer === 'function') {
        openDrawer('controls');
    }
    const section = document.getElementById('room-share-section');
    if (!section) {
        toast('Only the room owner can manage share links.', { error: true });
        return;
    }
    const details = document.getElementById('room-share-details');
    if (details) details.open = true;
    section.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    const urlInput = document.getElementById('room-share-url');
    const createBtn = document.getElementById('room-share-create-btn');
    if (roomShareToken && urlInput) urlInput.focus();
    else if (createBtn) createBtn.focus();
}

window.createShareLink = createShareLink;
window.rotateShareLink = rotateShareLink;
window.revokeShareLink = revokeShareLink;
window.copyShareLink = copyShareLink;
window.openSharePanel = openSharePanel;
