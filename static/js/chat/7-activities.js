// Room background & activities.
// Part of chat.html's script, split by concern; files load in order &
// share globals (see templates/chat.html). Config comes from CHAT_CONFIG.

// Socket event for setting the chat background
socket.on("set_background", (data) => {
    // Use setTimeout to ensure background updates don't get blocked by TTS
    setTimeout(() => {
        const chat = document.getElementById("chat");
        chat.style.backgroundImage = `url('data:image/png;base64,${data.image_data}')`;
        chat.style.backgroundRepeat = "no-repeat";
        chat.style.backgroundPosition = "right center";
        chat.style.backgroundSize = "auto"; // Ensures the image is not stretched
        console.log("Background image updated");
    }, 0);
});

// Activity management functions
// `quiet`: our own load of the list as a page opens. Its failure is
// logged, never shown: nobody asked for it. A click on Refresh says so.
function refreshActivityList(quiet) {
    fetch('/api/activities')
        .then(response => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return response.json();
        })
        .then(data => {
            const activitySelect = document.getElementById('activity-select');
            // Keep the placeholder option at index 0
            while (activitySelect.options.length > 1) {
                activitySelect.remove(1);
            }
            data.activities.forEach(activity => {
                const option = document.createElement('option');
                option.value = activity;
                option.textContent = activity;
                activitySelect.appendChild(option);
            });
        })
        .catch(error => {
            console.error('Error fetching activities:', error);
            if (quiet !== true) toast('Failed to fetch activities', {error: true});
        });
}

function loadSelectedActivity() {
    const selectedActivity = document.getElementById('activity-select').value;
    if (!selectedActivity) {
        toast('Please choose an activity');
        return;
    }
    closeDrawer();
    socket.emit("chat_message", {
        "username": username,
        "message": `/activity ${selectedActivity}`,
        "model": document.getElementById("model-select").value,
        "room_name": room_name
    });
}

async function cancelActivity() {
    if (await askConfirm({title: 'Cancel the running activity?', body: 'Its progress in this room is deleted.', confirmLabel: 'Cancel activity', danger: true})) {
        socket.emit("chat_message", {
            "username": username,
            "message": "/activity cancel",
            "model": document.getElementById("model-select").value,
            "room_name": room_name
        });
    }
}

// Socket event for activity status updates
socket.on("activity_status", (data) => {
    document.getElementById('current-activity-info').hidden = !data.active;
    document.getElementById('activity-list-section').hidden = !!data.active;
    if (data.active) {
        document.getElementById('current-activity-name').textContent = data.activity_name || 'Unknown';
    }
});

// A multiple-choice question's choices as buttons under it (ids & texts
// only; our server holds the answer & grades). One pick sends its id; a
// pick-every-one-that-fits question toggles ids, then Send sends them.
// The question already lists them, so typing an id works too.
function clearActivityChoices() {
    document.querySelectorAll(".activity-choices").forEach((row) => row.remove());
}

function sendActivityAnswer(text) {
    clearActivityChoices();
    sendQuickMessage(text);
}

socket.on("activity_choices", (data) => {
    if (!data || !(data.choices || []).length) return;
    let question = data.message_id != null ? document.getElementById("message-" + data.message_id) : null;
    if (!question) {
        const systemMessages = [...document.querySelectorAll('#chat .message-wrapper[id^="message-"]')]
            .filter((el) => /^message-\d+$/.test(el.id) && (
                el.dataset.username === "System"
                || (el.querySelector(".message-content strong") || {}).textContent === "System:"
            ));
        question = systemMessages[systemMessages.length - 1];
    }
    if (!question) return;
    clearActivityChoices();
    const row = document.createElement("div");
    row.className = "followups activity-choices";
    row.setAttribute("role", "group");
    row.setAttribute("aria-label", data.multiple ? "Pick every one that fits" : "Pick one");
    const picked = new Set();
    data.choices.forEach((choice) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "followup-chip";
        button.textContent = `${choice.id}: ${choice.text}`;
        if (data.multiple) {
            button.setAttribute("aria-pressed", "false");
            button.onclick = () => {
                const on = !picked.has(choice.id);
                if (on) picked.add(choice.id); else picked.delete(choice.id);
                button.setAttribute("aria-pressed", String(on));
                send.disabled = !picked.size;
            };
        } else {
            button.onclick = () => sendActivityAnswer(choice.id);
        }
        row.appendChild(button);
    });
    const send = document.createElement("button");
    if (data.multiple) {
        send.type = "button";
        send.className = "btn activity-choices-send";
        send.textContent = "Send";
        send.disabled = true;
        send.onclick = () => sendActivityAnswer(
            data.choices.map((c) => c.id).filter((id) => picked.has(id)).join(", "));
        row.appendChild(send);
    }
    question.appendChild(row);
    if (!userHasScrolledUp) {
        document.getElementById("chat").scrollTop = document.getElementById("chat").scrollHeight;
    }
});

// A later message (an answer typed instead, someone else's turn) moves our
// activity past these choices.
socket.on("chat_message", (data) => {
    if (!data || data.username !== "System") clearActivityChoices();
});

// Request current activity status whenever we join (initial join & reconnect)
socket.on("joined", () => {
    socket.emit("get_activity_status", {"room_name": room_name});
});

// Load activities on page load
document.addEventListener('DOMContentLoaded', () => {
    refreshActivityList(true);
});
