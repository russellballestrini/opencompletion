"""Code execution through unsandbox (credentials stay server-side), plus
machine learning helpers that fix code & name artifacts."""

import os

import requests
from flask import Blueprint, jsonify, request, session

import auth
import un
from activity_utils import create_completion_skip_thinking, strip_reasoning
from routes import DEPS
from throttle import CODE_JOB_THROTTLE, CODE_THROTTLE, too_many

bp = Blueprint("code", __name__)

# The most code (or stderr) one request may hand a model of ours.
MODEL_INPUT_MAX = 60000
# Bounds for direct /api/code/execute payloads.
CODE_INPUT_MAX = 200000
LANGUAGE_MAX = 40


def model_input(*names):
    """(fields, None) for this request's JSON object with each of `names`
    as text within MODEL_INPUT_MAX, else (None, a 400)."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, (jsonify({"error": "A JSON object is required"}), 400)
    for name in names:
        value = data.get(name, "")
        if not isinstance(value, str) or len(value) > MODEL_INPUT_MAX:
            return None, (
                jsonify(
                    {"error": f"{name} must be text of {MODEL_INPUT_MAX} characters"}
                ),
                400,
            )
    return data, None


@bp.route("/api/generate-artifact-name", methods=["POST"])
def generate_artifact_name():
    """Generate a meaningful filename for an artifact using AI.

    Returns a 1-3 word filename with underscores based on what the code does.
    Respects ENABLE_CODE_GEN_FILENAMES environment variable (enabled by default).
    """
    refused = code_exec_refused()
    if refused:
        return refused

    # Check if feature is enabled (default: true)
    enabled = os.environ.get("ENABLE_CODE_GEN_FILENAMES", "true").lower() == "true"
    if not enabled:
        return jsonify({"filename": "compiled_binary"})

    data, refused = model_input("code", "language")
    if refused:
        return refused
    try:
        code = data.get("code", "")
        language = data.get("language", "")[:40]

        if not code:
            return jsonify({"filename": "compiled_binary"})

        # A model call of ours: counted with code runs.
        refused = too_many(CODE_THROTTLE, "code runs")
        if refused:
            return refused

        # Use MODEL_1 (Hermes) to generate filename
        client, model = DEPS["get_openai_client_and_model"]("MODEL_1")

        system_prompt = """You are a filename generator. Given code, generate a SHORT, descriptive filename that represents what the code does.

Rules:
- Output ONLY the filename, nothing else
- Use 1-3 words maximum
- Use lowercase with underscores between words (e.g., "fizzbuzz" or "hello_world" or "prime_checker")
- NO file extension
- NO explanations or commentary
- Be specific about what the code does

Examples:
- Code that prints "Hello World" → "hello_world"
- Code that checks for prime numbers → "prime_checker"
- Code that plays FizzBuzz → "fizzbuzz"
- Code that sorts an array → "array_sort"
- Code that calculates factorial → "factorial"
"""

        user_prompt = f"Language: {language}\n\nCode:\n{code}\n\nGenerate filename:"

        response = create_completion_skip_thinking(
            client,
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.3,
            max_tokens=20,
        )

        filename = strip_reasoning(response.choices[0].message.content.strip())

        # Clean up the filename (remove quotes, extensions, whitespace)
        filename = filename.strip("\"'")
        filename = filename.split(".")[0]  # Remove any extension
        filename = filename.replace(" ", "_")
        filename = filename.lower()

        # Validate filename (alphanumeric and underscores only)
        import re

        if not re.match(r"^[a-z0-9_]+$", filename):
            filename = "compiled_binary"

        # Ensure it's not too long (max 50 chars)
        if len(filename) > 50:
            filename = filename[:50]

        return jsonify({"filename": filename})

    except Exception as e:
        print(f"Error generating artifact name: {e}")
        return jsonify({"filename": "compiled_binary"})


def _unsandbox_error_response(e, log_label):
    """Turn an unsandbox SDK exception into a safe JSON error.

    Logs upstream HTTP status + body and raw exceptions server-side only;
    returns generic error messages (and upstream HTTP status when available)
    to clients so internal details never leak.
    """
    import traceback

    if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
        status = e.response.status_code
        body = (e.response.text or "")[:2000]
        print(f"{log_label}: HTTP {status} from unsandbox: {body}")
        traceback.print_exc()
        out_status = status if 400 <= status < 600 else 502
        return (
            jsonify(
                {
                    "error": "Code execution upstream error",
                    "upstream_status": status,
                }
            ),
            out_status,
        )

    print(f"{log_label}: {e}")
    traceback.print_exc()
    return jsonify({"error": "Code execution service error"}), 500


# Jobs a browser session started; status & cancel answer only for these.
# Bounded so a long session cannot grow its cookie without limit.
MAX_TRACKED_JOBS = 50


def code_exec_refused():
    """A (response, status) when this caller may not run code, else None.

    Guests run code by default (free code execution for anyone);
    OPENCOMPLETION_GUEST_CODE_EXEC=off keeps runs to signed-in people, since
    each run spends this server's unsandbox account.
    """
    if auth.get_current_user():
        return None
    if os.environ.get("OPENCOMPLETION_GUEST_CODE_EXEC", "").strip().lower() not in (
        "0",
        "off",
        "false",
        "no",
    ):
        return None
    return jsonify({"error": "Sign in to run code"}), 401


def remember_job(job_id):
    jobs = [j for j in session.get("code_jobs", []) if j != job_id]
    session["code_jobs"] = (jobs + [job_id])[-MAX_TRACKED_JOBS:]


def owns_job(job_id):
    return job_id in session.get("code_jobs", [])


# unsandbox API proxy endpoints - keeps API keys server-side
# Code runs per client. OPENCOMPLETION_CODE_LIMIT, "count/seconds".


@bp.route("/api/code/execute", methods=["POST"])
def proxy_code_execute():
    """Proxy code execution requests to unsandbox API.

    Keeps UNSANDBOX_PUBLIC_KEY and UNSANDBOX_SECRET_KEY secure on the server side.
    Uses official unsandbox Python SDK for authentication and execution.
    Supports artifacts parameter for compiled binaries, images, etc.
    """
    try:
        refused = code_exec_refused()
        if refused:
            return refused

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "A JSON object is required"}), 400

        # Check if credentials are configured
        public_key = os.environ.get("UNSANDBOX_PUBLIC_KEY")
        secret_key = os.environ.get("UNSANDBOX_SECRET_KEY")
        if not public_key or not secret_key:
            return jsonify({"error": "Code execution not configured"}), 503

        # Extract and validate parameters from request
        language = data.get("language")
        code = data.get("code")

        if not isinstance(language, str) or not isinstance(code, str):
            return jsonify({"error": "Language and code must be strings"}), 400
        language = language.strip()
        if not language or not code.strip():
            return jsonify({"error": "Language and code are required"}), 400
        if len(language) > LANGUAGE_MAX:
            return (
                jsonify(
                    {"error": f"Language must be at most {LANGUAGE_MAX} characters"}
                ),
                400,
            )
        if len(code) > CODE_INPUT_MAX:
            return (
                jsonify({"error": f"Code must be at most {CODE_INPUT_MAX} characters"}),
                400,
            )

        # Each run spends our unsandbox account.
        refused = too_many(CODE_THROTTLE, "code runs")
        if refused:
            return refused

        # Build request body with all supported parameters
        request_body = {
            "language": language,
            "code": code,
            "return_artifact": True,
        }

        # Use SDK's internal _make_request for full parameter support
        result = un._make_request(
            "POST", "/execute", public_key, secret_key, request_body
        )

        # Return job_id from response, remembered as this session's job
        job_id = result.get("job_id")
        if job_id:
            remember_job(job_id)
        return jsonify({"job_id": job_id}), 200

    except Exception as e:
        return _unsandbox_error_response(e, "Error proxying code execution")


@bp.route("/api/code/jobs/<job_id>", methods=["GET"])
def proxy_job_status(job_id):
    """Proxy job status requests to unsandbox API using SDK."""
    try:
        refused = code_exec_refused()
        if refused:
            return refused

        # Check if credentials are configured
        if not os.environ.get("UNSANDBOX_PUBLIC_KEY") or not os.environ.get(
            "UNSANDBOX_SECRET_KEY"
        ):
            return jsonify({"error": "Code execution not configured"}), 503

        refused = too_many(CODE_JOB_THROTTLE, "code job checks")
        if refused:
            return refused

        # Only the session that started a job may read or cancel it; any
        # other id answers like an unknown one.
        if not owns_job(job_id):
            return jsonify({"error": "Job not found"}), 404

        # Use SDK's get_job method
        result = un.get_job(job_id)

        # SDK returns job status dict
        return jsonify(result), 200

    except Exception as e:
        return _unsandbox_error_response(e, "Error fetching job status")


@bp.route("/api/code/jobs/<job_id>", methods=["DELETE"])
def proxy_job_cancel(job_id):
    """Proxy job cancellation requests to unsandbox API using SDK."""
    try:
        refused = code_exec_refused()
        if refused:
            return refused

        # Check if credentials are configured
        if not os.environ.get("UNSANDBOX_PUBLIC_KEY") or not os.environ.get(
            "UNSANDBOX_SECRET_KEY"
        ):
            return jsonify({"error": "Code execution not configured"}), 503

        refused = too_many(CODE_JOB_THROTTLE, "code job checks")
        if refused:
            return refused

        # Only the session that started a job may read or cancel it; any
        # other id answers like an unknown one.
        if not owns_job(job_id):
            return jsonify({"error": "Job not found"}), 404

        # Use SDK's cancel_job method
        result = un.cancel_job(job_id)

        # SDK returns success status
        return jsonify(result), 200

    except Exception as e:
        return _unsandbox_error_response(e, "Error cancelling job")


@bp.route("/api/fix-code", methods=["POST"])
def fix_code():
    """Auto-fix code errors by asking AI to fix issues based on stderr output.

    Accepts code, language, stderr, and attempt number.
    Returns fixed code block or error message.
    """
    refused = code_exec_refused()
    if refused:
        return refused

    data, refused = model_input("code", "stderr", "language")
    if refused:
        return refused
    try:
        code = data.get("code", "")
        language = data.get("language", "")[:40]
        stderr = data.get("stderr", "")
        exit_code = data.get("exit_code", 1)
        if not isinstance(exit_code, int):
            exit_code = 1
        attempt = data.get("attempt", 1)

        if not code or not language:
            return jsonify({"error": "Code and language are required"}), 400

        # A model call of ours: counted with code runs.
        refused = too_many(CODE_THROTTLE, "code runs")
        if refused:
            return refused

        # Try MODEL_3 (Qwen Coder) first for better code fixing, fall back to MODEL_1 (Hermes)
        try:
            client, model = DEPS["get_openai_client_and_model"]("MODEL_3")
            print(f"[INFO] Using MODEL_3 for code fixing: {model}")
        except Exception as e:
            print(f"[WARN] MODEL_3 not available, falling back to MODEL_1: {e}")
            client, model = DEPS["get_openai_client_and_model"]("MODEL_1")
            print(f"[INFO] Using MODEL_1 for code fixing: {model}")

        system_prompt = f"""You are an expert {language} programmer and debugger. Your task is to fix code that has errors.

CRITICAL RULES:
- Output ONLY the fixed code, nothing else
- NO explanations, NO comments about what you changed
- NO markdown code fences (```), just the raw code
- Preserve the original code structure and logic as much as possible
- Fix ONLY the errors reported in stderr
- If the error mentions missing imports/includes, add them at the top
- If the error is a syntax error, fix the syntax
- Keep the same variable names and overall approach

The code should be immediately executable without any modifications."""

        user_prompt = f"""The following {language} code has errors:

```{language}
{code}
```

Error output (exit code {exit_code}):
```
{stderr}
```

Fix the code (output ONLY the corrected code, no explanations):"""

        response = create_completion_skip_thinking(
            client,
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,  # Low temperature for consistent fixes
            max_tokens=2000,
        )

        fixed_code = strip_reasoning(response.choices[0].message.content.strip())

        # Clean up any markdown code fences that might have slipped through
        if fixed_code.startswith("```"):
            lines = fixed_code.split("\n")
            # Remove first line if it's a fence
            if lines[0].startswith("```"):
                lines = lines[1:]
            # Remove last line if it's a fence
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            fixed_code = "\n".join(lines)

        return jsonify({"success": True, "fixed_code": fixed_code, "attempt": attempt})

    except Exception as e:
        # Our log keeps why; a model server's error may name its address.
        print(f"Error fixing code: {e}")
        return jsonify({"error": "Failed to fix code"}), 500
