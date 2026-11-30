// Text to speech: streaming playback, sentence glow, auto-play queue & toggles.
// Part of chat.html's script, split by concern; files load in order &
// share globals (see templates/chat.html). Config comes from CHAT_CONFIG.

// Bounded TTS audio cache: evict oldest entry and revoke any Blob URL past limit.
const MAX_AUDIO_CACHE = 25;
let pendingManualTTSCancel = null;

function setAudioCache(key, entry) {
    if (Object.hasOwn(audioCache, key)) {
        const existing = audioCache[key];
        if (existing && existing.blobUrl && existing.blobUrl !== (entry && entry.blobUrl)) {
            URL.revokeObjectURL(existing.blobUrl);
        }
        delete audioCache[key];
    }
    audioCache[key] = entry;
    const keys = Object.keys(audioCache);
    while (keys.length > MAX_AUDIO_CACHE) {
        const oldest = keys.shift();
        const evicted = audioCache[oldest];
        if (evicted && evicted.blobUrl) {
            URL.revokeObjectURL(evicted.blobUrl);
        }
        delete audioCache[oldest];
    }
}

// Attach one-shot Blob URL revocation to an Audio element.
function trackAudioBlobUrl(audio, url) {
    if (!audio || !url) return;
    let revoked = false;
    const revoke = () => {
        if (revoked) return;
        revoked = true;
        URL.revokeObjectURL(url);
    };
    audio._revokeUrl = revoke;
    audio.addEventListener('ended', revoke, { once: true });
    audio.addEventListener('error', revoke, { once: true });
}

// Cancel any in-flight or playing queued auto-play TTS item and settle its promise.
function cancelQueuedPlayback() {
    if (currentQueuedCancel) {
        const cancel = currentQueuedCancel;
        currentQueuedCancel = null;
        cancel();
    }
}

// Streaming TTS function - plays audio as chunks arrive using MediaSource API
// Returns a promise that resolves with { audio, blob, blobUrl, streamed }
async function fetchTTSStreaming(cleanText, model, voice, signal) {
    const mseMime = AUDIO_FORMAT.mseMime;
    const canStream = mseMime && window.MediaSource && MediaSource.isTypeSupported(mseMime);
    const requestFormat = AUDIO_FORMAT.format;

    console.log(`TTS streaming: canStream=${canStream}, format=${requestFormat}, mseMime=${mseMime}`);

    const response = await fetch(TTS_API_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            model: model,
            voice: voice,
            input: cleanText,
            response_format: requestFormat
        }),
        signal
    });

    if (!response.ok) {
        throw new Error(`HTTP error! status: ${response.status}`);
    }

    // If MSE isn't available, fall back to full buffered download
    if (!canStream) {
        console.warn(`No streaming support for ${requestFormat}, using full buffer`);
        const audioBlob = await response.blob();
        if (signal && signal.aborted) {
            throw new DOMException('Aborted', 'AbortError');
        }
        const audioUrl = URL.createObjectURL(audioBlob);
        const audio = new Audio(audioUrl);
        audio.playbackRate = 0.9;
        trackAudioBlobUrl(audio, audioUrl);
        return { audio, blob: audioBlob, blobUrl: audioUrl, streamed: false };
    }

    // Use MediaSource API for true streaming
    const mediaSource = new MediaSource();
    const audioUrl = URL.createObjectURL(mediaSource);
    let mediaUrlRevoked = false;
    const revokeMediaUrl = () => {
        if (!mediaUrlRevoked) {
            mediaUrlRevoked = true;
            URL.revokeObjectURL(audioUrl);
        }
    };
    const audio = new Audio(audioUrl);
    audio.playbackRate = 0.9;
    audio._revokeUrl = revokeMediaUrl;
    let autoStarted = false;
    audio.addEventListener('play', () => { autoStarted = true; }, { once: true });
    console.log(`TTS streaming: MediaSource created, readyState=${mediaSource.readyState}`);

    // Collect all chunks for download later
    const chunks = [];

    // Create a promise that resolves when streaming is complete
    const streamingComplete = new Promise((resolve, reject) => {
        let settled = false;
        const fail = (err) => {
            if (settled) return;
            settled = true;
            revokeMediaUrl();
            reject(err);
        };
        const finish = (val) => {
            if (settled) return;
            settled = true;
            resolve(val);
        };

        if (signal) {
            signal.addEventListener('abort', () => {
                fail(new DOMException('Aborted', 'AbortError'));
            }, { once: true });
        }

        mediaSource.addEventListener('sourceopen', async () => {
            revokeMediaUrl();
            if (signal && signal.aborted) {
                fail(new DOMException('Aborted', 'AbortError'));
                return;
            }
            console.log("TTS streaming: sourceopen fired");
            let sourceBuffer;
            try {
                sourceBuffer = mediaSource.addSourceBuffer(mseMime);
                sourceBuffer.mode = 'sequence';
            } catch (e) {
                console.error("Failed to create SourceBuffer:", e);
                fail(e);
                return;
            }

            const reader = response.body.getReader();
            if (signal) {
                signal.addEventListener('abort', () => {
                    reader.cancel().catch(() => {});
                }, { once: true });
            }
            let totalBytes = 0;

            // Queue for appending buffers (SourceBuffer can only append one at a time)
            const appendQueue = [];
            let appending = false;
            let queueError = null;

            function processQueue() {
                if (queueError || appending || appendQueue.length === 0) return;
                appending = true;
                const chunk = appendQueue.shift();
                try {
                    sourceBuffer.appendBuffer(chunk);
                } catch (e) {
                    console.error("appendBuffer error:", e);
                    appending = false;
                    appendQueue.length = 0;
                    queueError = e;
                    fail(e);
                }
            }

            sourceBuffer.addEventListener('updateend', () => {
                appending = false;
                processQueue();
            });

            try {
                while (true) {
                    if (signal && signal.aborted) {
                        reader.cancel().catch(() => {});
                        throw new DOMException('Aborted', 'AbortError');
                    }
                    if (queueError) throw queueError;
                    const { done: readerDone, value } = await reader.read();
                    if (readerDone) break;
                    if (signal && signal.aborted) {
                        reader.cancel().catch(() => {});
                        throw new DOMException('Aborted', 'AbortError');
                    }
                    if (queueError) throw queueError;

                    chunks.push(value);
                    totalBytes += value.byteLength;

                    // Queue the chunk for appending (use slice to avoid shared ArrayBuffer issues)
                    appendQueue.push(value.slice().buffer);
                    processQueue();

                    // Auto-play once when we have initial data (~1KB); never unpause after user pauses
                    if (!autoStarted && totalBytes > 1024 && audio.paused && !(signal && signal.aborted)) {
                        autoStarted = true;
                        console.log("TTS streaming: starting playback at", totalBytes, "bytes");
                        audio.play().catch(e => console.warn("Auto-play blocked:", e.message));
                    }
                }

                // Wait for all queued appends to finish (or bail on error/abort)
                await new Promise((res, rej) => {
                    const check = () => {
                        if (queueError) {
                            rej(queueError);
                        } else if (signal && signal.aborted) {
                            appendQueue.length = 0;
                            rej(new DOMException('Aborted', 'AbortError'));
                        } else if (!appending && appendQueue.length === 0) {
                            res();
                        } else {
                            setTimeout(check, 50);
                        }
                    };
                    check();
                });

                if (mediaSource.readyState === 'open') {
                    mediaSource.endOfStream();
                }

                console.log(`TTS streaming complete: ${totalBytes} bytes`);

                // Build blob for download/caching
                const audioBlob = new Blob(chunks, { type: mseMime });
                finish({ blob: audioBlob });

            } catch (error) {
                console.error("Streaming read error:", error);
                appendQueue.length = 0;
                if (mediaSource.readyState === 'open') {
                    try { mediaSource.endOfStream('network'); } catch (e) { /* ignore */ }
                }
                fail(error);
            }
        });

        mediaSource.addEventListener('error', (e) => {
            console.error("MediaSource error:", e);
            fail(new Error("MediaSource error"));
        });
    });

    // Return immediately with audio element - streaming happens in background
    return {
        audio,
        blobUrl: audioUrl,
        streamed: true,
        streamingComplete // Promise that resolves with { blob } when done
    };
}

// ---- Per-sentence glow synced to TTS audio via exact server timestamps ----
// The speech service (tts-1-f5) returns each sentence's start/end in ms — it
// synthesizes one audio chunk per sentence, so the timing is exact, not guessed.
// We wrap the rendered message into sentence spans and light the active one by
// comparing audio.currentTime to those boundaries. No Web Audio / RMS heuristics.

// What Play reads: a reply's human words, never its code, math, tables, tool
// lines (delegate & friends), folds (thinking, tool detail) or buttons
// (fox, 2026-10-31: it read code & delegation aloud). The glow walks the
// same nodes, so spoken & lit sentences stay in step.
const UNSPOKEN = "pre, code, kbd, samp, table, button, details, .message-tools, " +
    ".code-block-button-container, .followups, .message-header, .message-part[data-label], script, style, .katex";

function speakableNodes(container, skip) {
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, {
        acceptNode(node) {
            if (skip && skip.contains(node)) return NodeFilter.FILTER_REJECT;
            const parent = node.parentElement;
            if (parent && parent.closest(UNSPOKEN)) return NodeFilter.FILTER_REJECT;
            return NodeFilter.FILTER_ACCEPT;
        }
    });
    const nodes = [];
    let t;
    while ((t = walker.nextNode())) { if (t.nodeValue && t.nodeValue.trim()) nodes.push(t); }
    return nodes;
}

// The same rule for raw markdown, when the reply is not on the page.
function speakableMarkdown(text) {
    return String(text || "")
        .replace(/```[\s\S]*?(```|$)/g, " ")          // fenced code (even unclosed)
        .replace(/`[^`\n]*`/g, " ")                      // inline code
        .replace(MATH_SPANS, " ")                          // math (5-messages.js)
        .replace(/^\s*\|.*\|\s*$/gm, " ")              // table rows
        .replace(/!\[[^\]]*\]\([^)]*\)/g, " ")       // images
        .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1")      // links: their words
        .replace(/https?:\/\/\S+/g, " ")                // bare URLs
        .replace(/<[^>]+>/g, " ");                         // HTML
}

// A reply's speakable text: from its rendered content when on the page
// (same nodes the glow lights), else from its markdown.
function speakableText(text, messageId) {
    const wrapper = messageId !== undefined && document.getElementById("message-" + messageId);
    const container = wrapper && wrapper.querySelector(".message-content");
    if (container) {
        const nodes = speakableNodes(container, glowHeader(container));
        return nodes.map((n) => n.nodeValue).join(" ");
    }
    return speakableMarkdown(text);
}

// chat_message inlines "<p><strong>[name](link):</strong></p>" as the first
// paragraph: the sender, not something to read or light.
function glowHeader(container) {
    const first = container.firstElementChild;
    if (first && first.tagName === 'P' &&
        first.children.length === 1 &&
        first.firstElementChild &&
        first.firstElementChild.tagName === 'STRONG' &&
        first.textContent.trim().endsWith(':')) {
        return first;
    }
    return null;
}

function wrapSentencesForGlow(container) {
    if (!container) return;
    // Skip only if the previous wrap survives. innerHTML overwrites (streaming
    // chunks, message_updated, edit/save) wipe the spans but the dataset flag
    // lives on the container itself — without this spans-present check, manual
    // replay after a re-render finds the flag set, skips wrapping, and the
    // glow no-ops because querySelectorAll('.tts-sentence') comes back empty.
    if (container.dataset.glowWrapped === '1' && container.querySelector('.tts-sentence')) return;
    // chat_message (non-streaming) inlines the sender header into message-content
    // as "<p><strong>[name](link):</strong></p>" — message_chunk uses a separate
    // .message-header div. If we wrap the header as sentence 0, manual Play
    // highlights the sender name instead of the actual first sentence. Detect
    // the pattern (top-level <p> with one <strong> child, text ending in ":")
    // and exclude it from the walk.
    const nodes = speakableNodes(container, glowHeader(container));
    if (!nodes.length) return;
    const full = nodes.map(function (x) { return x.nodeValue; }).join('');
    const parts = full.match(/[^.!?]+[.!?]*\s*/g) || [full];
    const ranges = [];
    let start = 0;
    for (let i = 0; i < parts.length; i++) {
        ranges.push([start, start + parts[i].length]);
        start += parts[i].length;
    }
    function sentAt(pos) {
        for (let s = 0; s < ranges.length; s++) { if (pos < ranges[s][1]) return s; }
        return ranges.length - 1;
    }
    let off = 0;
    nodes.forEach(function (node) {
        const text = node.nodeValue;
        const frag = document.createDocumentFragment();
        let i = 0;
        while (i < text.length) {
            const si = sentAt(off + i);
            let j = i + 1;
            while (j < text.length && sentAt(off + j) === si) j++;
            const span = document.createElement('span');
            span.className = 'tts-sentence';
            span.dataset.si = si;
            span.textContent = text.slice(i, j);
            frag.appendChild(span);
            i = j;
        }
        off += text.length;
        node.parentNode.replaceChild(frag, node);
    });
    container.dataset.glowWrapped = '1';
    container._glowSentenceCount = parts.length;
}

// Light the spoken sentence using exact server timing. `sentences` is the
// array from the speech service: [{index, text, start_ms, end_ms}, ...].
// Without it (non-F5 models), we no-op rather than guess.
function attachSentenceGlow(audio, playButton, sentences) {
    if (!audio || !playButton) return;
    // Allow an initially-empty array: under SSE it grows as sentences arrive,
    // and the tick reads its length live. Undefined (non-F5) still no-ops.
    if (!Array.isArray(sentences)) return;
    // A card's summary has its own Play: the glow lights a whole reply.
    if (playButton.dataset.noGlow) return;
    const wrapper = playButton.closest('.message-wrapper');
    const container = wrapper && wrapper.querySelector('.message-content');
    if (!container) return;
    wrapSentencesForGlow(container);
    const spans = container.querySelectorAll('.tts-sentence');
    const domCount = container._glowSentenceCount || 0;
    if (!spans.length || domCount <= 0) return;

    let active = -1;
    function setActive(idx) {
        if (idx === active) return;
        active = idx;
        spans.forEach(function (s) {
            s.classList.toggle('tts-reading', parseInt(s.dataset.si, 10) === idx);
        });
    }
    function clear() { spans.forEach(function (s) { s.classList.remove('tts-reading'); }); }

    // The rendered message and the synthesized text usually split into the same
    // sentence count; when they don't, map server index onto DOM spans by ratio.
    function domIndexFor(serverIdx) {
        const sc = sentences.length || 1;
        if (domCount === sc) return serverIdx;
        return Math.min(domCount - 1, Math.floor(serverIdx * domCount / sc));
    }

    function tick() {
        if (audio.paused || audio.ended) return;
        const ms = audio.currentTime * 1000;
        let si = 0;
        for (let i = 0; i < sentences.length; i++) {
            if (ms >= sentences[i].start_ms) si = i; else break;
        }
        setActive(domIndexFor(si));
        requestAnimationFrame(tick);
    }
    setActive(0);
    audio.addEventListener('play', function () { requestAnimationFrame(tick); });
    audio.addEventListener('ended', clear);
    audio.addEventListener('pause', function () { if (audio.ended) clear(); });
    if (!audio.paused) requestAnimationFrame(tick);
}

// Decode a base64 string to a Uint8Array.
function b64ToBytes(b64) {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes;
}

// Parse a fetch byte stream as Server-Sent Events, yielding {event, data}.
async function* sseEvents(reader) {
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf = (buf + decoder.decode(value, { stream: true })).replace(/\r\n/g, "\n");
        let nl;
        while ((nl = buf.indexOf("\n\n")) >= 0) {
            const block = buf.slice(0, nl);
            buf = buf.slice(nl + 2);
            let ev = "message", data = "";
            block.split("\n").forEach((line) => {
                if (line.startsWith("event:")) ev = line.slice(6).trim();
                else if (line.startsWith("data:")) data += line.slice(5).trim();
            });
            yield { event: ev, data: data };
        }
    }
}

// Stream TTS over SSE (tts-1-f5 only). Each event carries one sentence's mp3
// plus exact timing. Audio feeds an MSE SourceBuffer (sequence mode) so playback
// starts after sentence 0; `sentences` grows live to drive the glow. Returns
// { audio, sentences, blobUrl, streamingComplete } — streamingComplete resolves
// with the full { blob } once every sentence has arrived.
async function fetchTTSStreamingSSE(cleanText, model, voice, signal) {
    const mseMime = "audio/mpeg";
    const canStream = window.MediaSource && MediaSource.isTypeSupported(mseMime);
    const response = await fetch(TTS_API_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: model, voice: voice, input: cleanText, sse: true }),
        signal
    });
    if (!response.ok) throw new Error(`TTS SSE request failed: ${response.status}`);

    const sentences = []; // grows as events arrive; shared with the glow
    const chunks = [];     // mp3 bytes per sentence, for the final blob
    const reader = response.body.getReader();
    if (signal) {
        signal.addEventListener("abort", () => {
            reader.cancel().catch(() => {});
        }, { once: true });
    }

    // No MSE for mp3 (e.g. Firefox/Safari): collect all, then play one blob.
    if (!canStream) {
        for await (const e of sseEvents(reader)) {
            if (signal && signal.aborted) {
                reader.cancel().catch(() => {});
                throw new DOMException("Aborted", "AbortError");
            }
            if (e.event !== "sentence") continue;
            const o = JSON.parse(e.data);
            sentences.push({ index: o.index, text: o.text, start_ms: o.start_ms, end_ms: o.end_ms });
            chunks.push(b64ToBytes(o.audio_b64));
        }
        if (signal && signal.aborted) throw new DOMException("Aborted", "AbortError");
        const blob = new Blob(chunks, { type: mseMime });
        const blobUrl = URL.createObjectURL(blob);
        const audio = new Audio(blobUrl);
        audio.playbackRate = 0.9;
        trackAudioBlobUrl(audio, blobUrl);
        return { audio, sentences, blobUrl, streamingComplete: Promise.resolve({ blob }) };
    }

    const mediaSource = new MediaSource();
    const blobUrl = URL.createObjectURL(mediaSource);
    let mediaUrlRevoked = false;
    const revokeMediaUrl = () => {
        if (!mediaUrlRevoked) {
            mediaUrlRevoked = true;
            URL.revokeObjectURL(blobUrl);
        }
    };
    const audio = new Audio(blobUrl);
    audio.playbackRate = 0.9;
    audio._revokeUrl = revokeMediaUrl;
    let autoStarted = false;
    audio.addEventListener("play", () => { autoStarted = true; }, { once: true });

    const streamingComplete = new Promise((resolve, reject) => {
        let settled = false;
        const fail = (err) => {
            if (settled) return;
            settled = true;
            revokeMediaUrl();
            reject(err);
        };
        const finish = (val) => {
            if (settled) return;
            settled = true;
            resolve(val);
        };

        if (signal) {
            signal.addEventListener("abort", () => {
                fail(new DOMException("Aborted", "AbortError"));
            }, { once: true });
        }

        mediaSource.addEventListener("sourceopen", async () => {
            revokeMediaUrl();
            if (signal && signal.aborted) {
                fail(new DOMException("Aborted", "AbortError"));
                return;
            }
            let sourceBuffer;
            try {
                sourceBuffer = mediaSource.addSourceBuffer(mseMime);
                sourceBuffer.mode = "sequence";
            } catch (e) { fail(e); return; }
            const appendQueue = [];
            let appending = false;
            let queueError = null;
            function processQueue() {
                if (queueError || appending || appendQueue.length === 0) return;
                appending = true;
                try { sourceBuffer.appendBuffer(appendQueue.shift()); }
                catch (e) {
                    console.error("appendBuffer error:", e);
                    appending = false;
                    appendQueue.length = 0;
                    queueError = e;
                    fail(e);
                }
            }
            sourceBuffer.addEventListener("updateend", () => { appending = false; processQueue(); });
            try {
                for await (const e of sseEvents(reader)) {
                    if (signal && signal.aborted) {
                        reader.cancel().catch(() => {});
                        throw new DOMException("Aborted", "AbortError");
                    }
                    if (queueError) throw queueError;
                    if (e.event === "error") throw new Error("TTS SSE error");
                    if (e.event !== "sentence") continue;
                    const o = JSON.parse(e.data);
                    sentences.push({ index: o.index, text: o.text, start_ms: o.start_ms, end_ms: o.end_ms });
                    const bytes = b64ToBytes(o.audio_b64);
                    chunks.push(bytes);
                    appendQueue.push(bytes.slice().buffer);
                    processQueue();
                    if (!autoStarted && audio.paused && !(signal && signal.aborted)) {
                        autoStarted = true;
                        audio.play().catch(() => {});
                    }
                }
                await new Promise((res, rej) => {
                    const check = () => {
                        if (queueError) {
                            rej(queueError);
                        } else if (signal && signal.aborted) {
                            appendQueue.length = 0;
                            rej(new DOMException("Aborted", "AbortError"));
                        } else if (!appending && appendQueue.length === 0) {
                            res();
                        } else {
                            setTimeout(check, 50);
                        }
                    };
                    check();
                });
                if (mediaSource.readyState === "open") mediaSource.endOfStream();
                finish({ blob: new Blob(chunks, { type: mseMime }) });
            } catch (error) {
                appendQueue.length = 0;
                if (mediaSource.readyState === "open") { try { mediaSource.endOfStream("network"); } catch (e) { /* ignore */ } }
                fail(error);
            }
        });
        mediaSource.addEventListener("error", () => fail(new Error("MediaSource error")));
    });

    return { audio, sentences, blobUrl, streamed: true, streamingComplete };
}

// Function to read text using TTS (for manual button clicks) - now with streaming
async function speakText(text, playButton, messageId) {
    const voiceSelectValue = document.getElementById("voice-select").value;

    // Parse model and voice from the dropdown value (format: "model:voice")
    const [model, voice] = voiceSelectValue.includes(':') ? voiceSelectValue.split(':') : ['tts-1', voiceSelectValue];
    const cacheKey = `${messageId}-${voiceSelectValue}`; // Unique cache key for each message and voice

    // Clean the text to include only alphanumeric characters, spaces, and key punctuation
    const cleanText = speakableText(text, messageId).replace(/[^a-zA-Z0-9\s.,!?]/g, '');
    if (!cleanText.trim()) return;

    // Wire button + glow to THIS audio while it owns playback. While live, clicks
    // toggle pause/resume on this audio (via toggleAudioPlayback for cross-message
    // safety). When audio ends or errors, the original speakText handler is
    // restored so users can replay from cache.
    function takeOver(audio, sentences) {
        const originalClick = playButton.onclick;
        playButton.onclick = () => toggleAudioPlayback(audio, playButton);
        const restore = () => {
            playButton.textContent = "Play";
            playButton.onclick = originalClick;
        };
        audio._restoreButton = restore;
        audio.addEventListener('ended', restore, { once: true });
        audio.addEventListener('error', restore, { once: true });
        // attachSentenceGlow no-ops when sentences is undefined (non-F5 models).
        attachSentenceGlow(audio, playButton, sentences);
    }

    try {
        // Check if the audio is already cached
        if (audioCache[cacheKey]) {
            const cachedData = audioCache[cacheKey];
            // Create new audio from cached blob for replay
            const audioUrl = URL.createObjectURL(cachedData.blob);
            const audio = new Audio(audioUrl);
            audio.playbackRate = 0.9;
            trackAudioBlobUrl(audio, audioUrl);
            enableDownloadButton(messageId, playButton, cachedData.blob, voice);
            takeOver(audio, cachedData.sentences);
            toggleAudioPlayback(audio, playButton);
            return;
        }

        // Cancel any previous in-flight manual TTS fetch before starting a new one
        if (pendingManualTTSCancel) {
            const prevCancel = pendingManualTTSCancel;
            pendingManualTTSCancel = null;
            prevCancel();
        }

        // Set button to streaming state
        playButton.textContent = "Loading";
        playButton.classList.add("tts-loading");
        playButton.disabled = true;

        const controller = new AbortController();
        const signal = controller.signal;
        const cancelPending = () => {
            controller.abort();
            playButton.classList.remove("tts-loading");
            playButton.textContent = "Play";
            playButton.disabled = false;
        };
        pendingManualTTSCancel = cancelPending;

        // F5: SSE gives per-sentence timing so the glow lights live during read.
        if (model === 'tts-1-f5') {
            const result = await fetchTTSStreamingSSE(cleanText, model, voice, signal);
            if (pendingManualTTSCancel === cancelPending) pendingManualTTSCancel = null;
            const audio = result.audio;
            if (signal.aborted) {
                audio.pause();
                if (audio._revokeUrl) audio._revokeUrl();
                return;
            }
            audio._abort = () => controller.abort();
            if (!audio._revokeUrl && result.blobUrl) trackAudioBlobUrl(audio, result.blobUrl);
            playButton.classList.remove("tts-loading");
            playButton.disabled = false;
            takeOver(audio, result.sentences);
            toggleAudioPlayback(audio, playButton);
            result.streamingComplete.then(({ blob }) => {
                setAudioCache(cacheKey, { blob, sentences: result.sentences });
                enableDownloadButton(messageId, playButton, blob, voice);
            }).catch(e => {
                if (e && e.name !== 'AbortError') console.error("TTS SSE completion error:", e);
            });
            return;
        }

        // Other models: streaming playback, no glow (no per-sentence timing).
        const result = await fetchTTSStreaming(cleanText, model, voice, signal);
        if (pendingManualTTSCancel === cancelPending) pendingManualTTSCancel = null;
        const audio = result.audio;
        if (signal.aborted) {
            audio.pause();
            if (audio._revokeUrl) audio._revokeUrl();
            return;
        }
        audio._abort = () => controller.abort();
        if (!audio._revokeUrl && result.blobUrl) trackAudioBlobUrl(audio, result.blobUrl);
        playButton.classList.remove("tts-loading");
        playButton.disabled = false;
        takeOver(audio, undefined);
        toggleAudioPlayback(audio, playButton);

        // Handle streaming completion for caching and download button
        if (result.streamed && result.streamingComplete) {
            result.streamingComplete.then(({ blob }) => {
                setAudioCache(cacheKey, { blob });
                enableDownloadButton(messageId, playButton, blob, voice);
            }).catch(e => {
                if (e && e.name !== 'AbortError') console.error("Streaming completion error:", e);
            });
        } else {
            setAudioCache(cacheKey, { blob: result.blob });
            enableDownloadButton(messageId, playButton, result.blob, voice);
        }
    } catch (error) {
        if (!error || error.name !== 'AbortError') {
            console.error('Error in TTS:', error);
        }
        playButton.classList.remove("tts-loading");
        playButton.textContent = "Play"; // Reset button text on error
        playButton.disabled = false;
    }
}

// Function to read text using TTS (for queued auto-play) - now with streaming
async function speakTextQueued(text, playButton, messageId) {
    return new Promise(async (resolve, reject) => {
        const voiceSelectValue = document.getElementById("voice-select").value;

        // Parse model and voice from the dropdown value (format: "model:voice")
        const [model, voice] = voiceSelectValue.includes(':') ? voiceSelectValue.split(':') : ['tts-1', voiceSelectValue];
        const cacheKey = `${messageId}-${voiceSelectValue}`;
        const cleanText = speakableText(text, messageId).replace(/[^a-zA-Z0-9\s.,!?]/g, '');
        if (!cleanText.trim()) {
            playButton.classList.remove("tts-queued", "tts-loading");
            playButton.disabled = false;
            playButton.textContent = "Play";
            resolve();
            return;
        }

        const controller = new AbortController();
        const signal = controller.signal;
        let settled = false;
        let activeAudio = null;
        let hasOriginalClick = false;
        let originalClick = null;

        function finish(error) {
            if (settled) return;
            settled = true;
            if (currentQueuedCancel === cancel) currentQueuedCancel = null;
            playButton.classList.remove("tts-queued", "tts-loading");
            playButton.disabled = false;
            playButton.textContent = "Play";
            if (hasOriginalClick) playButton.onclick = originalClick;
            if (activeAudio) {
                if (currentQueuedAudio === activeAudio) currentQueuedAudio = null;
                if (currentAudio === activeAudio) currentAudio = null;
                if (activeAudio._revokeUrl) activeAudio._revokeUrl();
            }
            if (error) reject(error);
            else resolve();
        }

        function cancel() {
            if (settled) return;
            controller.abort();
            if (activeAudio) {
                activeAudio.onended = null;
                activeAudio.onerror = null;
                activeAudio.pause();
                try { activeAudio.currentTime = 0; } catch (e) {}
            }
            finish();
        }

        currentQueuedCancel = cancel;

        function bindLifecycle(audio) {
            activeAudio = audio;
            currentQueuedAudio = audio;
            // Save the message-level click handler so we can restore it
            // once this queued audio ends — it's how replay-from-cache works.
            originalClick = playButton.onclick;
            hasOriginalClick = true;
            // Route clicks through toggleAudioPlayback so we still pause any
            // other audio that owns currentAudio (cross-message safety).
            const toggleThisAudio = () => toggleAudioPlayback(audio, playButton);
            audio.onplay = () => {
                if (settled || signal.aborted) {
                    audio.pause();
                    return;
                }
                playButton.classList.remove("tts-queued", "tts-loading");
                playButton.disabled = false;
                playButton.textContent = "Pause";
                currentAudio = audio;
                currentAudio.playButton = playButton;
                // Click should pause/resume THIS audio while it owns playback.
                // Without this, the original onclick re-runs speakText and
                // restarts from the cached blob — sounds like a double-play.
                playButton.onclick = toggleThisAudio;
            };
            audio.onpause = () => {
                if (!audio.ended) playButton.textContent = "Play";
            };
            audio.onended = () => {
                console.log("TTS finished for:", messageId);
                finish();
            };
            audio.onerror = () => {
                console.error("TTS audio error for:", messageId);
                finish(new Error("Audio playback failed"));
            };
        }

        // Check if audio is cached
        if (audioCache[cacheKey]) {
            const cachedData = audioCache[cacheKey];
            // Create new audio from cached blob for replay
            const audioUrl = URL.createObjectURL(cachedData.blob);
            const audio = new Audio(audioUrl);
            audio.playbackRate = 0.9;
            trackAudioBlobUrl(audio, audioUrl);
            enableDownloadButton(messageId, playButton, cachedData.blob, voice);
            attachSentenceGlow(audio, playButton, cachedData.sentences);
            bindLifecycle(audio);
            audio.play().catch((err) => finish(err));
            return;
        }

        try {
            // F5 streams over SSE: audio starts after sentence 0 (gapless via MSE)
            // and the glow tracks exact per-sentence timing as events arrive.
            if (model === 'tts-1-f5') {
                const result = await fetchTTSStreamingSSE(cleanText, model, voice, signal);
                const audio = result.audio;
                if (settled || signal.aborted) {
                    audio.pause();
                    if (audio._revokeUrl) audio._revokeUrl();
                    finish();
                    return;
                }
                attachSentenceGlow(audio, playButton, result.sentences);
                bindLifecycle(audio);
                // Cache the full clip + final sentence timing once streaming finishes.
                result.streamingComplete.then(({ blob }) => {
                    setAudioCache(cacheKey, { blob, sentences: result.sentences });
                    enableDownloadButton(messageId, playButton, blob, voice);
                }).catch(e => {
                    if (e && e.name !== 'AbortError') console.error("TTS SSE completion error:", e);
                });
                if (audio.paused && !settled && !signal.aborted) audio.play().catch((err) => finish(err));
                return;
            }

            // Other models: streaming playback, no glow (no server timing).
            const result = await fetchTTSStreaming(cleanText, model, voice, signal);
            const audio = result.audio;
            if (settled || signal.aborted) {
                audio.pause();
                if (audio._revokeUrl) audio._revokeUrl();
                finish();
                return;
            }
            bindLifecycle(audio);

            // Handle streaming completion for caching
            if (result.streamed && result.streamingComplete) {
                result.streamingComplete.then(({ blob }) => {
                    // Cache the blob for replay
                    setAudioCache(cacheKey, { blob });
                    enableDownloadButton(messageId, playButton, blob, voice);
                }).catch(e => {
                    if (e && e.name !== 'AbortError') console.error("Streaming completion error:", e);
                });
            } else {
                // Non-streamed fallback - cache immediately
                setAudioCache(cacheKey, { blob: result.blob });
                enableDownloadButton(messageId, playButton, result.blob, voice);
            }

            // Audio should auto-play from streaming, but ensure it starts
            if (audio.paused && !settled && !signal.aborted) {
                audio.play().catch((err) => finish(err));
            }
        } catch (error) {
            if (settled || signal.aborted || (error && error.name === 'AbortError')) {
                finish();
            } else {
                finish(error);
            }
        }
    });
}

// Function to add TTS to queue
function queueTTS(text, playButton, messageId) {
    ttsQueue.push({ text, playButton, messageId });
    console.log("Added to TTS queue:", messageId, "Queue length:", ttsQueue.length);
    // Immediately show "Queued" so users see TTS is incoming even before fetch starts.
    playButton.classList.remove("tts-loading");
    playButton.classList.add("tts-queued");
    playButton.disabled = true;
    playButton.textContent = "Queued";
    processNextTTS();
}

let ttsRunId = 0;

// Function to process the next TTS in queue
function processNextTTS() {
    if (isPlayingTTS || ttsQueue.length === 0) {
        return;
    }

    const runId = ++ttsRunId;
    isPlayingTTS = true;
    const { text, playButton, messageId } = ttsQueue.shift();
    currentQueuedMessageId = messageId;
    console.log("Processing TTS from queue:", messageId);

    // Swap "Queued" indicator for active "Loading" spinner while we fetch audio.
    playButton.classList.remove("tts-queued");
    playButton.classList.add("tts-loading");
    playButton.disabled = true;
    playButton.textContent = "Loading";

    // Use non-blocking async processing
    speakTextQueued(text, playButton, messageId)
        .then(() => {
            console.log("TTS completed successfully for:", messageId);
        })
        .catch((error) => {
            console.error("TTS error:", error);
        })
        .finally(() => {
            if (runId !== ttsRunId) return;
            isPlayingTTS = false;
            currentQueuedMessageId = null;
            // Schedule next item with minimal delay to prevent blocking
            if (ttsQueue.length > 0) setTimeout(processNextTTS, 10);
        });
}

// Toggle buttons name what a tap does & carry data-on; CSS colours it.
function setToggle(id, on, onWords, offWords) {
    const button = document.getElementById(id);
    button.dataset.on = String(on);
    button.textContent = on ? onWords : offWords;
}

function updateThinkingDisplay() {
    setToggle("thinking-btn", enableThinking, "Disable thinking", "Enable thinking");
}

// Toggle thinking mode. On by default; persisted in localStorage.
function toggleThinking() {
    enableThinking = !enableThinking;
    storeValue('enableThinking', enableThinking.toString());
    updateThinkingDisplay();
}

function updateBareDisplay() {
    setToggle("bare-btn", bareReplies, "Full replies (tools)", "Bare replies");
}

// Bare replies: no tools, system prompt or follow-ups. Off by default.
function toggleBare() {
    bareReplies = !bareReplies;
    storeValue('bareReplies', bareReplies.toString());
    updateBareDisplay();
}

function updateDoneChimeDisplay() {
    setToggle("done-chime-btn", doneChime, "Mute the done chime", "Chime when a reply is done");
}

function toggleDoneChime() {
    doneChime = !doneChime;
    storeValue('doneChime', doneChime.toString());
    updateDoneChimeDisplay();
    if (doneChime) playDoneChime();  // a sample, & unlocks audio on this click
}

// The done chime: two soft notes made here (Web Audio), no sound file.
let chimeAudio = null;
function playDoneChime() {
    try {
        chimeAudio = chimeAudio || new (window.AudioContext || window.webkitAudioContext)();
        if (chimeAudio.state === "suspended") chimeAudio.resume();
        const start = chimeAudio.currentTime + 0.02;
        [[659.25, 0], [880, 0.14]].forEach(([freq, at]) => {
            const tone = chimeAudio.createOscillator();
            const level = chimeAudio.createGain();
            tone.type = "sine";
            tone.frequency.value = freq;
            level.gain.setValueAtTime(0.0001, start + at);
            level.gain.exponentialRampToValueAtTime(0.09, start + at + 0.02);
            level.gain.exponentialRampToValueAtTime(0.0001, start + at + 0.6);
            tone.connect(level).connect(chimeAudio.destination);
            tone.start(start + at);
            tone.stop(start + at + 0.65);
        });
    } catch (e) {
        // No audio here (or not allowed yet): a chime is never essential.
    }
}

function updateAutoPlayTTSDisplay() {
    setToggle("auto-play-tts-btn", autoPlayTTS, "Stop reading replies aloud", "Read replies aloud");
    if (!autoPlayTTS) {
        // Clear queue when turning off
        ttsQueue = [];
        isPlayingTTS = false;
    }
}

// Function to toggle auto-play TTS
function toggleAutoPlayTTS() {
    autoPlayTTS = !autoPlayTTS;
    console.log("Auto-play TTS toggled to:", autoPlayTTS);
    
    // Save to localStorage
    storeValue('autoPlayTTS', autoPlayTTS.toString());
    
    // If turning off, clear the queue and stop/cancel current audio
    if (!autoPlayTTS) {
        console.log("Clearing TTS queue, had", ttsQueue.length, "items");
        // Reset any buttons that were showing the Queued/Loading indicator.
        ttsQueue.forEach((item) => {
            if (item.playButton) {
                item.playButton.classList.remove("tts-queued", "tts-loading");
                item.playButton.disabled = false;
                item.playButton.textContent = "Play";
            }
        });
        ttsQueue = [];
        cancelQueuedPlayback();
        isPlayingTTS = false;

        // Stop any in-flight manual TTS fetch
        if (pendingManualTTSCancel) {
            const cancelManual = pendingManualTTSCancel;
            pendingManualTTSCancel = null;
            cancelManual();
        }

        // Stop any currently playing audio
        if (currentAudio) {
            const stopped = currentAudio;
            currentAudio = null;
            if (stopped._abort) stopped._abort();
            stopped.pause();
            try { stopped.currentTime = 0; } catch (e) {}
            if (stopped._restoreButton) stopped._restoreButton();
            else if (stopped.playButton) stopped.playButton.textContent = "Play";
            if (stopped._revokeUrl) stopped._revokeUrl();
        }

        // Stop any currently playing queued TTS audio
        if (currentQueuedAudio) {
            const stoppedQueued = currentQueuedAudio;
            currentQueuedAudio = null;
            stoppedQueued.pause();
            try { stoppedQueued.currentTime = 0; } catch (e) {}
            if (stoppedQueued._revokeUrl) stoppedQueued._revokeUrl();
        }
        currentQueuedMessageId = null;
    }

    updateAutoPlayTTSDisplay();
}

// Function to toggle audio playback
function toggleAudioPlayback(audio, playButton) {
    if (pendingManualTTSCancel) {
        const cancelManual = pendingManualTTSCancel;
        pendingManualTTSCancel = null;
        cancelManual();
    }

    if (currentAudio && currentAudio !== audio) {
        const previous = currentAudio;
        if (previous === currentQueuedAudio) {
            cancelQueuedPlayback();
        } else {
            if (previous._abort) previous._abort();
            previous.pause();
            try { previous.currentTime = 0; } catch (e) {}
            if (previous._restoreButton) previous._restoreButton();
            else if (previous.playButton) previous.playButton.textContent = "Play";
            if (previous._revokeUrl) previous._revokeUrl();
        }
    }

    if (audio.paused) {
        playButton.textContent = "Pause";
        const playPromise = audio.play();
        if (playPromise && typeof playPromise.catch === "function") {
            playPromise.catch(() => {
                playButton.textContent = "Play";
                if (currentAudio === audio) currentAudio = null;
            });
        }
    } else {
        audio.pause();
        playButton.textContent = "Play";
    }

    currentAudio = audio;
    currentAudio.playButton = playButton;

    // A listener, not onended: queued audio's lifecycle owns onended &
    // resolves our auto-play queue from it.
    if (!audio._toggleEndedBound) {
        audio._toggleEndedBound = true;
        audio.addEventListener("ended", () => { playButton.textContent = "Play"; });
    }
}
