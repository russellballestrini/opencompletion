"""AWS Bedrock's Claude models, streamed: the one kind of chat model we
reach with no OpenAI-compatible endpoint. A model id holding
`anthropic.claude` is asked here (dispatch_message, app.py's chat_claude).

No Flask, database or socket: app.py hands in the room's history & what
tells us to stop, & sends the words this yields. boto3 is imported only
when a reply is asked for, so a server that never uses Bedrock never
loads it. Credentials & region come from our AWS environment or profile
(`app.py --profile <name>`); no key of ours is read here."""

import json
import os
import threading

# Only when nothing names a region: where this path always asked before.
DEFAULT_REGION = "us-west-2"
MAX_TOKENS = 4096

_clients = {}
_clients_lock = threading.Lock()


def models():
    """Model ids configured in OPENCOMPLETION_BEDROCK_MODELS (comma separated)."""
    named = os.environ.get("OPENCOMPLETION_BEDROCK_MODELS", "")
    return [name.strip() for name in named.split(",") if name.strip()]


def allowed(model):
    """True for a model id we may ask Bedrock for: one named in
    OPENCOMPLETION_BEDROCK_MODELS (comma separated; unset = none). A model
    id comes from whoever posts a message, & what we send Bedrock is
    asked under our AWS credentials, so never any id that merely looks
    like one of its Claude models."""
    return str(model) in set(models())


def text_of(content):
    """A turn's words: a vision turn's text parts, never its images."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part["text"]) if part.get("text") is not None else ""
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def messages(chat_history):
    """Our room's history as Bedrock's Claude takes it: people's & models'
    words only (no system or tool turns, no images), never two turns
    running from one role (their words are joined), & starting on a user
    turn (Bedrock refuses a conversation beginning with assistant)."""
    grouped = []
    for turn in chat_history:
        role, words = turn.get("role"), text_of(turn.get("content"))
        if role not in ("user", "assistant") or not words:
            continue
        if grouped and grouped[-1]["role"] == role:
            grouped[-1]["content"] += " " + words
        else:
            grouped.append({"role": role, "content": words})
    while grouped and grouped[0]["role"] != "user":
        grouped.pop(0)
    return grouped


def client(profile=None):
    """A bedrock-runtime client for `profile` (else our default
    credentials), in AWS_REGION, else the region boto3 finds itself
    (AWS_DEFAULT_REGION, the profile's), else DEFAULT_REGION."""
    import boto3

    env_region = os.environ.get("AWS_REGION")
    env_default_region = os.environ.get("AWS_DEFAULT_REGION")
    env_profile = os.environ.get("AWS_PROFILE") if not profile else None
    cache_key = (profile, env_profile, env_region, env_default_region)
    with _clients_lock:
        cached = _clients.get(cache_key)
        if cached is not None and cached[0] is boto3:
            return cached[1]
    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    region = env_region or session.region_name or DEFAULT_REGION
    cli = session.client("bedrock-runtime", region_name=region)
    with _clients_lock:
        _clients[cache_key] = (boto3, cli)
    return cli


def system_prompt(chat_history):
    """Any `role == "system"` messages in `chat_history`, joined by a blank
    line for Bedrock's top-level `system` field (empty string when none)."""
    parts = []
    for turn in chat_history or []:
        if not isinstance(turn, dict) or turn.get("role") != "system":
            continue
        words = text_of(turn.get("content")).strip()
        if words:
            parts.append(words)
    return "\n\n".join(parts)


def request(model_name, chat_history):
    payload = {
        "messages": messages(chat_history),
        "max_tokens": MAX_TOKENS,
        "temperature": 0,
        "stop_sequences": ["\n\nHuman:"],
        "anthropic_version": "bedrock-2023-05-31",
    }
    sys_text = system_prompt(chat_history)
    if sys_text:
        payload["system"] = sys_text
    return {
        "modelId": model_name,
        "contentType": "application/json",
        "accept": "*/*",
        "body": json.dumps(payload).encode(),
    }


def stream(model_name, chat_history, profile=None, stopped=lambda: False):
    """Ask model_name & yield its answer's words as they arrive. `stopped`
    is asked before each event: once true we hang up, so Bedrock stops
    generating too. Whatever boto3 raises is the caller's to report."""
    body = client(profile).invoke_model_with_response_stream(
        **request(model_name, chat_history)
    )["body"]
    try:
        for event in body:
            if stopped():
                return
            if "chunk" not in event:
                continue
            data = json.loads(event["chunk"]["bytes"].decode())
            if data.get("type") != "content_block_delta":
                continue
            delta = data.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                yield delta["text"]
    finally:
        close = getattr(body, "close", None)
        if callable(close):
            close()
