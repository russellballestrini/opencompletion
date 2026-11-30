// Image descriptions from a vision model (hover or tap an image).
// Part of chat.html's script, split by concern; files load in order &
// share globals (see templates/chat.html). Config comes from CHAT_CONFIG.

// Check vision availability on load
async function initVisionCapability() {
    try {
        const response = await fetch('/vision');
        const data = await response.json();
        visionAvailable = data.available;
        visionModel = data.default;
        if (visionAvailable) {
            console.log(`Vision available: ${visionModel}`);
            setupImageHoverDescriptions();
        }
    } catch (e) {
        console.warn('Vision check failed:', e);
    }
}

// Generate a hash over the full string (length + two 32-bit hashes) for caching
function hashString(str) {
    const s = String(str || '');
    let h1 = 0x811c9dc5;
    let h2 = 0x9e3779b1;
    for (let i = 0; i < s.length; i++) {
        const c = s.charCodeAt(i);
        h1 = Math.imul(h1 ^ c, 0x01000193);
        h2 = Math.imul(h2 ^ c, 0x85ebca6b);
    }
    return `${s.length}:${(h1 >>> 0).toString(36)}:${(h2 >>> 0).toString(36)}`;
}

// Check if URL is a same-origin image URL (fetched directly, never via CORS proxy)
function isSameOriginImageUrl(src) {
    if (!src) return false;
    if (src.startsWith('data:')) return false;
    try {
        const url = new URL(src, window.location.href);
        return (url.protocol === 'http:' || url.protocol === 'https:') && url.origin === window.location.origin;
    } catch {
        return false;
    }
}

// Check if URL is a cross-origin external image URL
function isExternalImageUrl(src) {
    if (!src) return false;
    if (src.startsWith('data:')) return false;
    try {
        const url = new URL(src, window.location.href);
        return (url.protocol === 'http:' || url.protocol === 'https:') && url.origin !== window.location.origin;
    } catch {
        return false;
    }
}

const MAX_IMAGE_BASE64_CACHE = 25;
function cacheImageBase64(key, value) {
    if (imageBase64Cache.has(key)) imageBase64Cache.delete(key);
    imageBase64Cache.set(key, value);
    while (imageBase64Cache.size > MAX_IMAGE_BASE64_CACHE) {
        const oldestKey = imageBase64Cache.keys().next().value;
        imageBase64Cache.delete(oldestKey);
    }
}

// Fetch image (directly if same-origin, via CORS proxy if cross-origin) and convert to base64
async function fetchImageAsBase64(imageUrl) {
    const cacheKey = hashString(imageUrl);
    if (imageBase64Cache.has(cacheKey)) {
        return imageBase64Cache.get(cacheKey);
    }

    try {
        // Fetch same-origin images directly so private-room URLs never leak to the CORS proxy.
        const fetchUrl = isSameOriginImageUrl(imageUrl)
            ? imageUrl
            : `${CORS_PROXY_URL}?uri_target=${encodeURIComponent(imageUrl)}`;
        const response = await fetch(fetchUrl);

        if (!response.ok) {
            if (response.status === 403) {
                console.warn(`Image blocked by robots.txt: ${imageUrl}`);
                return null;
            }
            throw new Error(`HTTP ${response.status}`);
        }

        const blob = await response.blob();

        // Verify it's actually an image
        if (!blob.type.startsWith('image/')) {
            console.warn(`Not an image: ${imageUrl} (${blob.type})`);
            return null;
        }

        // Convert to base64
        return new Promise((resolve) => {
            const reader = new FileReader();
            reader.onloadend = () => {
                const base64 = reader.result;
                cacheImageBase64(cacheKey, base64);
                resolve(base64);
            };
            reader.onerror = () => resolve(null);
            reader.readAsDataURL(blob);
        });
    } catch (e) {
        console.warn(`Failed to fetch image: ${imageUrl}`, e);
        return null;
    }
}

// Get base64 image data (handles base64, same-origin, and external URLs)
async function getImageBase64(imgSrc) {
    if (imgSrc.startsWith('data:image')) {
        return imgSrc;
    }
    if (isSameOriginImageUrl(imgSrc) || isExternalImageUrl(imgSrc)) {
        return await fetchImageAsBase64(imgSrc);
    }
    return null;
}

// Fetch description for an image
async function getImageDescription(imgSrc) {
    const cacheKey = hashString(imgSrc);
    if (imageDescriptionCache.has(cacheKey)) {
        return imageDescriptionCache.get(cacheKey);
    }

    // Get base64 version of image (fetch if external)
    const base64Image = await getImageBase64(imgSrc);
    if (!base64Image) {
        return null;
    }

    try {
        const response = await fetch('/vision/describe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ image: base64Image })
        });
        const data = await response.json();
        if (data.description) {
            imageDescriptionCache.set(cacheKey, data.description);
            return data.description;
        }
    } catch (e) {
        console.warn('Failed to get image description:', e);
    }
    return null;
}

// Setup hover handlers for images in chat
function setupImageHoverDescriptions() {
    const messagesContainer = document.getElementById('chat');
    if (!messagesContainer) return;

    // Delegated: mouseover for pointers, click so a tap works on touch screens
    const describeImage = async (e) => {
        if (!visionAvailable) return;

        // Check if target is an image
        const img = e.target;
        if (img.tagName !== 'IMG') return;
        if (!img.src) return;

        // Handle base64, same-origin, and external URLs
        const isBase64 = img.src.startsWith('data:image');
        const isSameOrigin = isSameOriginImageUrl(img.src);
        const isExternal = isExternalImageUrl(img.src);
        if (!isBase64 && !isSameOrigin && !isExternal) return;

        if (img.dataset.visionProcessing || img.dataset.visionDone) return;

        // Mark as processing to avoid duplicate requests
        const hadTitle = img.hasAttribute('title');
        const previousTitle = img.getAttribute('title');
        img.dataset.visionProcessing = 'true';
        img.style.cursor = 'wait';
        img.title = (isExternal || isSameOrigin) ? 'Fetching image...' : 'Generating description...';

        const description = await getImageDescription(img.src);
        if (description) {
            img.title = description;
            img.alt = description;
            img.dataset.visionDone = 'true';
        } else if (hadTitle) {
            img.setAttribute('title', previousTitle);
        } else {
            img.removeAttribute('title');
        }

        img.style.cursor = '';
        delete img.dataset.visionProcessing;
    };
    messagesContainer.addEventListener('mouseover', describeImage);
    messagesContainer.addEventListener('click', describeImage);
}
