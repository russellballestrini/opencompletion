"""unsandbox for a chat model: one-off code runs & a sandbox per chat.

    run_code        one job, no network (`zerotrust`), Linux or FreeBSD.
                    Files it writes come back as attachments in the chat.
    sandbox_shell   a command in this chat's own sandbox: an unsandbox
    sandbox_write_file  service made on first use from our golden image
                    (OPENCOMPLETION_SANDBOX_IMAGE), `semitrusted` network
                    (unsandbox's egress, never ours), kept across turns,
                    frozen when idle & unfrozen on the next call.
    delegate        a task for uncloseai-cli (`unclose -p`) in that sandbox.

Every call spends this server's unsandbox account (un.py reads
UNSANDBOX_PUBLIC_KEY & UNSANDBOX_SECRET_KEY). Idle sandboxes freeze (no
RAM, disk kept). A sandbox is destroyed only when its chat is deleted, or
once frozen & unused for OPENCOMPLETION_SANDBOX_RETENTION_DAYS (an hourly
sweep); its row stays, state "destroyed", & the chat's next sandbox call
makes it a new one. unsandbox gates destroy behind sudo: turn sudo off for
this server's key, or destroys answer 428 & the sandbox is kept & logged.

uncloseai-cli needs a model. Its sandbox never holds our model keys:
anything model-written runs there with network, so whatever it can read
it can leak. It gets MODEL_ENDPOINT_0 = our /api/sandbox/v1 & a token made
for that one sandbox, in its env vault (never a command line, a log or a
model's context). routes/sandbox_proxy.py takes the token & answers with
our own model & keys; a leaked token reaches only that, & only while the
sandbox is running.
"""

import base64
import hashlib
import json
import math
import mimetypes
import os
import re
import secrets
import shlex
import time

import gevent
from gevent.lock import BoundedSemaphore

import un
from blob_store import attachment_json, max_bytes, read_attachment, save_attachment
from models import Attachment, Message, Sandbox, db
from tools import oversight, policy

OUTPUT_CHARS = 8000
LANGUAGES_FREEBSD = ("bash", "sh", "python", "perl", "lua", "c", "cpp")
READY_TIMEOUT_S = 180
# A service unsandbox is upgrading (onto a new golden image) answers
# "Cannot unfreeze service in state: upgrading" & comes back by itself;
# we wait for it, longer than for a start (2026-10-30, demo: a delegate
# failed on that 400 right after the golden rollout).
UPGRADE_TIMEOUT_S = 600
UPGRADING = ("upgrading", "deep_upgrading")
# What unsandbox's unfreeze wakes (audit 2026-10-30): frozen, & unreachable
# (its host came back). "failed" stays an error: waking it repairs nothing.
ASLEEP = ("frozen", "unreachable")


def _keys():
    return un._resolve_credentials(None, None)


def _clip(text, limit=OUTPUT_CHARS):
    text = text or ""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n[… {len(text) - limit} characters cut …]\n{text[-half:]}"


# unsandbox answers these for a moment now & then (a pool restarting, a
# node busy); waiting on a job or a sandbox rides them out instead of
# failing a long delegate on one blip.
TRANSIENT_STATUSES = (502, 503, 504)


def _transient(error):
    import requests

    if isinstance(error, (requests.ConnectionError, requests.Timeout)):
        return True
    status = getattr(getattr(error, "response", None), "status_code", None)
    return status in TRANSIENT_STATUSES


class _Stopped(RuntimeError):
    """Raised internally when Stop is pressed while waiting on a sandbox."""


def _sleep_until(seconds, stopped=None):
    """Sleep up to `seconds` in <=1s slices, aborting promptly on Stop."""
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        if stopped and stopped():
            raise _Stopped("stopped: Stop was pressed")
        step = min(1.0, remaining)
        gevent.sleep(step)
        remaining -= step
    if stopped and stopped():
        raise _Stopped("stopped: Stop was pressed")


def _patiently(call, deadline, *args, stopped=None):
    """call(*args), retrying transient failures with backoff until deadline."""
    delay = 2
    while True:
        if stopped and stopped():
            raise _Stopped("stopped: Stop was pressed")
        try:
            return call(*args)
        except Exception as e:  # noqa: BLE001 — only transient ones are retried
            if not _transient(e) or time.time() + delay > deadline:
                raise
            print(f"[WARN] unsandbox blip ({e}); retrying in {delay}s")
            _sleep_until(delay, stopped=stopped)
            delay = min(delay * 2, 30)


def _wait_job(job_id, timeout_s):
    """A job's result once it ends: polls get_job (riding out blips) until
    it stops being pending or running, or timeout_s passes."""
    deadline = time.time() + timeout_s
    delay = 0.5
    while True:
        job = _patiently(un.get_job, deadline, job_id)
        if job.get("status") not in ("pending", "running", "queued", None):
            return job
        if time.time() > deadline:
            return {"status": "timeout", "error": f"no result within {timeout_s}s"}
        gevent.sleep(delay)
        delay = min(delay * 1.5, 5)


def _finished(result):
    """What a model reads from a finished job."""
    shaped = {
        "status": result.get("status"),
        "exit_code": result.get("exit_code"),
        "stdout": _clip(result.get("stdout")),
        "stderr": _clip(result.get("stderr")),
    }
    if result.get("error"):
        shaped["error"] = str(result["error"])[:500]
    elif result.get("status") not in ("completed", None):
        shaped["error"] = f"the run ended {result.get('status')}"
    elif result.get("exit_code") not in (0, None):
        # The job ran; the program in it failed. A run that crashed read
        # as "done" (green card) & models took it for success (2026-11-12).
        shaped["error"] = exit_error(result.get("exit_code"), result.get("stderr"))
    return shaped


def _cmd_failed(result):
    """True when a sandbox command timed out, errored, or exited non-zero."""
    return (
        result.get("status") not in ("completed", None)
        or bool(result.get("error"))
        or result.get("exit_code") not in (0, None)
    )


# How much of stderr's end an exit error quotes (the trail keeps 200 chars
# of an error; the model gets stderr whole beside it).
EXIT_ERROR_STDERR_CHARS = 160


def exit_error(code, stderr):
    """A short error naming a program's exit code & the end of its stderr:
    `exited with code 1: NameError: name 'x' is not defined`."""
    tail = " ".join(str(stderr or "").split())[-EXIT_ERROR_STDERR_CHARS:]
    return f"exited with code {code}" + (f": {tail}" if tail else "")


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


# -- one-off runs ------------------------------------------------------------


def run_code(context, language, code, os_name="linux"):
    """One run of `code` on unsandbox. Its job finishes there even if our
    server restarts, so its job id is checkpointed & a resumed reply
    collects that job's result rather than running the code again."""
    resumed = context.resume_run or {}
    if resumed.get("job_id"):
        return _run_result(
            context, _wait_job(resumed["job_id"], policy.run_code_timeout() + 30)
        )
    language = str(language or "").strip().lower()
    if not language or not str(code or "").strip():
        if language:
            # fox, 2026-11-25: 15 calls in a row with a language & no code
            return {
                "error": "code arrived empty: send the program itself in "
                "`code`. A very long one may be cut off before it ends; "
                "keep it shorter."
            }
        return {"error": "language & code required"}
    if os_name not in ("linux", "freebsd"):
        return {"error": "os is linux or freebsd"}
    if os_name == "freebsd" and language not in LANGUAGES_FREEBSD:
        return {
            "error": "FreeBSD runs " + ", ".join(LANGUAGES_FREEBSD) + " for now",
        }
    body = {
        "language": language,
        "code": str(code),
        "network_mode": "zerotrust",
        "ttl": policy.run_code_timeout(),
        "return_artifact": True,
    }
    if os_name == "freebsd":
        body["os"] = "freebsd"
    job = un._make_request("POST", "/execute", *_keys(), body)
    if context.checkpoint:
        context.checkpoint({"job_id": job["job_id"]})
    return _run_result(
        context, _wait_job(job["job_id"], policy.run_code_timeout() + 30)
    )


def _run_result(context, result):
    """What a model reads from a finished run, its files kept."""
    shaped = _finished(result)
    shaped["artifacts"] = keep_artifacts(context, result.get("artifacts") or [])
    if not shaped["artifacts"]:
        shaped["note"] = NO_FILES_NOTE
    return shaped


# Six run_code calls in one chat (2026-11-12) each expected a file an
# earlier run had made: every run is a fresh container.
NO_FILES_NOTE = (
    "no files came back. Each run_code call is a fresh container: files an "
    "earlier run or turn made are not in it, so regenerate them in this "
    "code. Only files this run saves under /tmp/artifacts/ come back"
)


def keep_artifacts(context, artifacts):
    """A run's files, kept as attachments in its chat, each described by
    blob_store.attachment_json (its `markdown` is what a reply pastes)."""
    kept = []
    for artifact in artifacts[:10]:
        name = artifact.get("filename") or "artifact"
        try:
            data = base64.b64decode(artifact.get("content_base64") or "")
        except ValueError:
            continue
        if not data or len(data) > max_bytes() or context.room_id is None:
            kept.append({"filename": name, "skipped": "too large or empty"})
            continue
        attachment = save_attachment(
            context.room_id, data, name, artifact.get("mime_type"), "unsandbox"
        )
        kept.append(attachment_json(attachment))
    return kept


# -- a sandbox per chat ------------------------------------------------------

# Replies from different models run at once in a room & share its sandbox.
# With nothing between them, two first calls each made a service (a chat is
# allowed one row, so the other raised & its service leaked), & a second
# delegate re-armed the sandbox's one proxy token under the first, whose
# model calls were then refused, while both wrote one uncloseai-cli session.
# So each chat has two locks, in memory (we are one process):
#   turn      one shell, file write or share, or a delegate's START
#             (making or waking the sandbox, arming its token, launching)
#   delegate  a delegate's whole run
# A run holds only the delegate lock while it works, so another reply's
# quick command never waits an hour behind it; a second delegate does.
# Taken in that order (delegate, then turn), never the other way round.
_locks = {}
TURN_CHECK_S = 1  # how often a waiting call looks for Stop
STOPPED = {"status": "stopped", "error": "stopped: Stop was pressed"}


def _in_turn(context, call, kind="turn"):
    """call() while holding this chat's `kind` lock, released however it
    ends. A call that has to wait says so on its line, & Stop ends its
    wait: then call never runs."""
    lock = _locks.setdefault((context.room_id, kind), BoundedSemaphore(1))
    told = False
    while not lock.acquire(timeout=TURN_CHECK_S):
        if context.stopped and context.stopped():
            return dict(STOPPED)
        if not told and context.progress:
            context.progress(
                "Waiting for its turn: another reply "
                + ("has a delegate running in" if kind == "delegate" else "is using")
                + " this chat's sandbox."
            )
            told = True
    try:
        return call()
    except _Stopped:
        return dict(STOPPED)
    finally:
        lock.release()


def _state(service):
    return str(service.get("state") or service.get("status") or "").lower()


def _unfreeze(service_id):
    """Ask unsandbox to wake a service. One it says it cannot wake from the
    state it is in (upgrading, starting: it lost a race with our look) is
    left to come up by itself; _wait_running waits for it."""
    try:
        un.unfreeze_service(service_id)
    except Exception as e:  # noqa: BLE001 — only "not from this state" is ours
        response = getattr(e, "response", None)
        said = getattr(response, "text", "") or ""
        # Today a 400 "Cannot unfreeze service in state: X"; the API's error
        # contract adds code "service_busy" (& later answers 409) for it.
        busy = '"service_busy"' in said or (
            getattr(response, "status_code", None) == 400 and "Cannot unfreeze" in said
        )
        if not busy:
            raise
        print(f"[WARN] sandbox {service_id}: {said.strip()[:200]}; waiting")


def _wait_running(service_id, stopped=None):
    """Until the service is running. One asleep (frozen or stopped by
    unsandbox, whatever our row says) is woken, once; any other state
    (upgrading, starting, unfreezing) is waited out, an upgrade longer."""
    start = time.time()
    deadline = start + READY_TIMEOUT_S
    woken = False
    state = None
    while time.time() < deadline:
        if stopped and stopped():
            raise _Stopped("stopped: Stop was pressed")
        state = _state(
            _patiently(un.get_service, deadline, service_id, stopped=stopped)
        )
        if state == "running":
            return
        if state in ("error", "failed", "destroyed"):
            raise RuntimeError(f"sandbox {state}")
        if state in ASLEEP and not woken:
            print(f"[WARN] sandbox {service_id} was {state}; waking it")
            _unfreeze(service_id)
            woken = True
        if state in UPGRADING:
            deadline = max(deadline, start + UPGRADE_TIMEOUT_S)
        _sleep_until(2, stopped=stopped)
    raise RuntimeError(f"sandbox did not start in time (last state: {state})")


def _call_wait_running(service_id, stopped=None):
    if stopped is not None:
        return _wait_running(service_id, stopped=stopped)
    return _wait_running(service_id)


# How long a new chat waits for a sandbox slot when the account is full:
# running sandboxes count toward unsandbox's concurrency limit, & a create
# past it answers 503 "Failed to create service" (retryable), as two busy
# chats did to a third (2026-10-31). An idle sandbox frees its slot when
# it freezes (OPENCOMPLETION_SANDBOX_IDLE_S).
SLOT_WAIT_S = 300


def _new_service(context, stopped=None):
    is_stopped = stopped if stopped is not None else getattr(context, "stopped", None)
    name = f"oc-{context.room_id}-{secrets.token_hex(3)}"
    deadline = time.time() + SLOT_WAIT_S
    told = False
    while True:
        if is_stopped and is_stopped():
            raise _Stopped("stopped: Stop was pressed")
        try:
            service = un.create_service(
                name=name,
                network_mode="semitrusted",
                golden_image=policy.sandbox_image(),
            )
            break
        except Exception as e:  # noqa: BLE001 — only a full account waits
            wait = _slot_wait(e)
            if wait is None or time.time() + wait > deadline:
                raise
            if not told and context.progress:
                # Shown on the tool's line: what it waits for, not a hang.
                context.progress(
                    "Waiting for a free sandbox slot: this unsandbox account "
                    "is running as many sandboxes as it may."
                )
                told = True
            print(f"[WARN] no sandbox slot for {name}; retrying in {wait}s")
            _sleep_until(wait, stopped=is_stopped)
    service_id = service.get("service_id") or service.get("id")
    if not service_id:
        raise RuntimeError("unsandbox made no sandbox")
    return service_id, name


def _call_new_service(context):
    stopped = getattr(context, "stopped", None)
    if stopped is not None:
        return _new_service(context, stopped=stopped)
    return _new_service(context)


def _slot_wait(error):
    """Seconds to wait before asking again, when unsandbox refused a new
    service as retryable (a full account, a busy pool); else None."""
    response = getattr(error, "response", None)
    if getattr(response, "status_code", None) not in (429, 503):
        return None
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 — no body: not one to wait on
        return None
    if not isinstance(body, dict) or not body.get("retryable", False):
        return None
    try:
        return min(60, max(5, int(body.get("retry_after_s") or 10)))
    except (TypeError, ValueError):
        return 10


def _create(context):
    service_id, name = _call_new_service(context)
    sandbox = Sandbox(
        room_id=context.room_id,
        service_id=service_id,
        name=name,
        state="running",
        created_by=context.email,
    )
    db.session.add(sandbox)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        _delete_service_best_effort(service_id, "db commit failed during _create")
        raise
    return sandbox


def _recreate(sandbox, context):
    """A chat whose sandbox was destroyed gets a fresh one, in its row, &
    the first result from it says so (see `fresh_note`)."""
    service_id, name = _call_new_service(context)
    sandbox.service_id, sandbox.name = service_id, name
    sandbox.state = "running"
    sandbox.token_sha256 = None
    sandbox.model = None
    sandbox.delegate_session_id = None
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        _delete_service_best_effort(service_id, "db commit failed during _recreate")
        raise
    _fresh[sandbox.id] = True
    return sandbox


# Sandboxes remade this process, until their first result has said so.
_fresh = {}
SETUP_COMMANDS = 20


def setup_history(room_id):
    """What set up this chat's last sandbox, oldest first: each shell
    command that succeeded & each file written, from its replies' saved
    tool lines (Message.tool_trail), at most SETUP_COMMANDS."""
    steps = []
    replies = (
        Message.visible(room_id)
        .filter(Message.tool_trail.isnot(None))
        .order_by(Message.id)
        .all()
    )
    for reply in replies:
        try:
            trail = json.loads(reply.tool_trail)
        except ValueError:
            continue
        for entry in trail:
            detail = entry.get("detail") or {}
            if entry.get("status") != "done" or not detail.get("input"):
                continue
            if entry.get("tool") == "sandbox_shell" and detail.get("exit_code") in (
                0,
                None,
            ):
                step = detail["input"].strip()
            elif entry.get("tool") == "sandbox_write_file":
                step = f"(wrote {entry.get('label')})"
            else:
                continue
            if step not in steps:
                steps.append(step)
    return steps[-SETUP_COMMANDS:]


def fresh_note(sandbox):
    """For a sandbox remade after its chat's old one was destroyed: a note
    for the model, once, so it rebuilds from the chat's own history instead
    of finding the old files gone mid-task. None otherwise."""
    if not _fresh.pop(sandbox.id, None):
        return None
    steps = setup_history(sandbox.room_id)
    note = (
        "This chat's sandbox is NEW & EMPTY: its old one was destroyed after "
        "going unused, so earlier files, clones & installs are gone."
    )
    if steps:
        note += (
            " These steps set the old one up, oldest first; re-run what this "
            "task needs (one command can chain several):\n" + "\n".join(steps)
        )
    return note


def _with_fresh_note(sandbox, result):
    note = fresh_note(sandbox)
    if note:
        result["sandbox_note"] = note
    return result


def ready(context):
    """This chat's sandbox, made or unfrozen as needed, running."""
    if context.room_id is None:
        raise RuntimeError("no chat to keep a sandbox for")
    sandbox = Sandbox.query.filter_by(room_id=context.room_id).first()
    if sandbox is None:
        sandbox = _create(context)
    elif sandbox.state == "destroyed":
        sandbox = _recreate(sandbox, context)
    # _wait_running asks unsandbox what it really is & wakes it only if it
    # is asleep (not mid-upgrade); mark running only after wake succeeds.
    _call_wait_running(sandbox.service_id, getattr(context, "stopped", None))
    sandbox.state = "running"
    sandbox.last_used_at = time.time()
    db.session.commit()
    return sandbox


def freeze_if_idle(sandbox_id, app=None):
    """Freeze a sandbox nobody used for OPENCOMPLETION_SANDBOX_IDLE_S.
    Freezing frees its RAM & ends its token's use; nothing is deleted."""
    app = app or _app
    if app is None:
        return
    with app.app_context():
        sandbox = db.session.get(Sandbox, sandbox_id)
        if sandbox is None or sandbox.state != "running" or sandbox.room_id is None:
            return
        room_id = sandbox.room_id
        delegate_lock = _locks.get((room_id, "delegate"))
        if delegate_lock is not None and delegate_lock.locked():
            return
        turn_lock = _locks.setdefault((room_id, "turn"), BoundedSemaphore(1))
        if not turn_lock.acquire(blocking=False):
            return
        try:
            delegate_lock = _locks.get((room_id, "delegate"))
            if delegate_lock is not None and delegate_lock.locked():
                return
            db.session.expire_all()
            sandbox = db.session.get(Sandbox, sandbox_id)
            if sandbox is None or sandbox.state != "running":
                return
            if time.time() - (sandbox.last_used_at or 0) < policy.sandbox_idle():
                return
            try:
                un.freeze_service(sandbox.service_id)
            except Exception as e:  # noqa: BLE001 — try again on its next use
                print(f"[WARN] could not freeze sandbox {sandbox.name}: {e}")
                return
            db.session.expire_all()
            sandbox = db.session.get(Sandbox, sandbox_id)
            if sandbox is None or sandbox.state != "running":
                return
            idle = time.time() - (sandbox.last_used_at or 0)
            if idle < policy.sandbox_idle():
                return
            print(f"[INFO] froze sandbox {sandbox.name} after {idle:.0f}s idle")
            sandbox.state = "frozen"
            db.session.commit()
        finally:
            turn_lock.release()


_SERVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _validate_service_id(service_id):
    """Ensure a service id is a single safe URL path segment before
    interpolating it into /services/{service_id}."""
    if not isinstance(service_id, str) or not service_id:
        raise ValueError(f"invalid sandbox service_id: {service_id!r}")
    validator = getattr(un, "_validate_path_segment", None)
    if callable(validator):
        return validator(service_id, "service_id")
    if (
        service_id in (".", "..")
        or ".." in service_id
        or not _SERVICE_ID_RE.match(service_id)
    ):
        raise ValueError(f"invalid sandbox service_id: {service_id!r}")
    return service_id


def _delete_service_best_effort(service_id, why):
    """Best-effort remote DELETE for an unpersisted or leaked service."""
    try:
        safe_id = _validate_service_id(service_id)
        un._make_request("DELETE", f"/services/{safe_id}", *_keys())
    except Exception as e:  # noqa: BLE001 — best-effort cleanup
        print(f"[WARN] could not delete leaked service {service_id} ({why}): {e}")


def destroy(sandbox, why):
    """Destroy a sandbox's unsandbox service & mark its row destroyed. A
    plain signed DELETE: un.delete_service would ask for a sudo code on a
    428 with input(), which a server can't answer. True when it went (or
    was already gone); False leaves it for the hourly sweep to retry."""
    try:
        safe_id = _validate_service_id(sandbox.service_id)
    except ValueError as e:
        print(f"[WARN] refusing to destroy sandbox {sandbox.name} ({why}): {e}")
        return False
    try:
        un._make_request("DELETE", f"/services/{safe_id}", *_keys())
    except Exception as e:  # noqa: BLE001 — kept, & said so
        response = getattr(e, "response", None)
        status = getattr(response, "status_code", None)
        if status != 404:
            if status == 428:
                hint = (
                    " (turn sudo off for this key on unsandbox: no destroy"
                    " can succeed until it is)"
                )
            elif status == 409:
                # The API refuses while the sandbox is upgrading, unfreezing
                # or migrating (service_busy, 2026-10-30): the sweep retries.
                hint = " (busy; retried by the hourly sweep)"
            else:
                hint = ""
            print(f"[WARN] could not destroy sandbox {sandbox.name} ({why}): {e}{hint}")
            return False
        print(f"[INFO] sandbox {sandbox.name} was already gone ({why})")
    print(f"[INFO] destroyed sandbox {sandbox.name} {sandbox.service_id} ({why})")
    sandbox.state = "destroyed"
    sandbox.token_sha256 = None
    sandbox.delegate_session_id = None
    db.session.commit()
    return True


def forget_room(room_id, sandbox_id=None):
    """A chat is being deleted: destroy its sandbox & drop the row. One that
    won't destroy now (busy, a sudo-gated key, unsandbox down) is kept as
    destroy_pending, detached from the chat & its token dead, so the hourly
    sweep retries it: it used to be logged & forgotten, left running with
    nothing on our side that knew it existed (2026-10-31)."""
    turn_lock = (
        _locks.setdefault((room_id, "turn"), BoundedSemaphore(1))
        if room_id is not None
        else None
    )
    acquired = turn_lock.acquire(blocking=False) if turn_lock is not None else False
    try:
        sandbox = (
            db.session.get(Sandbox, sandbox_id)
            if sandbox_id is not None
            else Sandbox.query.filter_by(room_id=room_id).first()
        )
        if sandbox is None:
            return
        if acquired or turn_lock is None:
            if sandbox.state == "destroyed" or destroy(sandbox, "its chat was deleted"):
                db.session.delete(sandbox)
            else:
                sandbox.room_id = None
                sandbox.state = "destroy_pending"
                sandbox.token_sha256 = None
        else:
            # A turn is active in this sandbox; detach and mark pending so the
            # hourly sweep destroys it once idle instead of racing mid-command.
            sandbox.room_id = None
            sandbox.state = "destroy_pending"
            sandbox.token_sha256 = None
        db.session.commit()
    finally:
        if acquired and turn_lock is not None:
            turn_lock.release()
        for kind in ("turn", "delegate"):
            lock = _locks.get((room_id, kind))
            if lock is not None and not lock.locked():
                _locks.pop((room_id, kind), None)


def sweep(app=None):
    """Retry destroying deleted chats' sandboxes (destroy_pending), then
    destroy sandboxes unused past the retention window, frozen or not: one
    whose idle freeze failed (it was mid-upgrade) still says running."""
    days = policy.sandbox_retention_days()
    app = app or _app
    if app is None:
        return 0
    destroyed = 0
    with app.app_context():
        pending = Sandbox.query.filter_by(state="destroy_pending").all()
        for sandbox in pending:
            if destroy(sandbox, "its chat was deleted (retry)"):
                db.session.delete(sandbox)
                db.session.commit()
                destroyed += 1
        if not days:
            return destroyed
        cutoff = time.time() - days * 86400
        stale_ids = [
            row.id
            for row in Sandbox.query.filter(
                Sandbox.state.in_(("frozen", "running")),
                Sandbox.last_used_at < cutoff,
            ).all()
        ]
        for sandbox_id in stale_ids:
            sandbox = db.session.get(Sandbox, sandbox_id)
            if sandbox is None or sandbox.state not in ("frozen", "running"):
                continue
            room_id = sandbox.room_id
            turn_lock = None
            if room_id is not None:
                delegate_lock = _locks.get((room_id, "delegate"))
                if delegate_lock is not None and delegate_lock.locked():
                    continue
                turn_lock = _locks.setdefault((room_id, "turn"), BoundedSemaphore(1))
                if not turn_lock.acquire(blocking=False):
                    continue
            try:
                if room_id is not None:
                    delegate_lock = _locks.get((room_id, "delegate"))
                    if delegate_lock is not None and delegate_lock.locked():
                        continue
                db.session.expire_all()
                sandbox = db.session.get(Sandbox, sandbox_id)
                if sandbox is None or sandbox.state not in ("frozen", "running"):
                    continue
                if (sandbox.last_used_at or 0) >= time.time() - days * 86400:
                    continue
                destroyed += destroy(sandbox, f"unused for {days:g} days")
            finally:
                if turn_lock is not None:
                    turn_lock.release()
    return destroyed


SWEEP_EVERY_S = 3600
# Our first sweep runs soon after start, not an hour in: a server restarted
# more often than hourly (a run of deploys) otherwise never swept, & frozen
# sandboxes past retention waited until the restarts stopped (2026-11-15).
# The short wait lets startup (migrations, resumed replies) finish first.
SWEEP_FIRST_S = 60


def _sweep_forever():
    gevent.sleep(SWEEP_FIRST_S)
    while True:
        try:
            sweep()
        except Exception as e:  # noqa: BLE001 — try again next hour
            print(f"[WARN] sandbox sweep failed: {e}")
        gevent.sleep(SWEEP_EVERY_S)


_app = None


def init_app(app):
    """The Flask app our idle timers & hourly sweep open a context on."""
    global _app
    _app = app
    if policy.sandbox_enabled() and not os.environ.get("TESTING"):
        gevent.spawn(_sweep_forever)


def _execute(sandbox, command, timeout_s, on_job=None, job_id=None):
    """Run `command` in a sandbox. It counts as in use until the command
    could end, so a long delegate is never frozen under itself; its idle
    clock starts when the command does end. on_job(job_id) hears the job
    unsandbox started (a checkpoint); job_id instead waits on one already
    started (a command our server restarted in the middle of)."""
    sandbox.last_used_at = time.time() + timeout_s
    db.session.commit()
    try:
        if job_id:
            return _wait_job(job_id, timeout_s + 30)
        try:
            job = un.execute_in_service(
                sandbox.service_id, command, timeout=timeout_s * 1000
            )
        except Exception as e:  # noqa: BLE001 — one kind is ours to fix
            if getattr(getattr(e, "response", None), "status_code", None) != 409:
                raise
            # "Service is not running. Wake it first.": it stopped under
            # us (frozen, or its host restarted). Wake it & try once more.
            print(f"[WARN] sandbox {sandbox.name} was not running; waking it")
            sandbox.state = "running"
            db.session.commit()
            _wait_running(sandbox.service_id)
            job = un.execute_in_service(
                sandbox.service_id, command, timeout=timeout_s * 1000
            )
        if job.get("job_id"):
            if on_job:
                on_job(job["job_id"])
            return _wait_job(job["job_id"], timeout_s + 30)
        return job
    finally:
        sandbox_id = sandbox.id
        try:
            if sandbox in db.session:
                db.session.expire(sandbox)
            current = db.session.get(Sandbox, sandbox_id)
            if current is not None:
                current.last_used_at = time.time()
                db.session.commit()
                gevent.spawn_later(
                    policy.sandbox_idle() + 1, freeze_if_idle, current.id
                )
        except Exception as e:  # noqa: BLE001 — never mask command result
            db.session.rollback()
            print(f"[WARN] could not update sandbox {sandbox_id} last_used_at: {e}")


def shell(context, command):
    return _in_turn(context, lambda: _shell(context, command))


def _shell(context, command):
    """One command in this chat's sandbox. It runs as an unsandbox job, which
    finishes on unsandbox even if our server restarts, so its job id is
    checkpointed & a resumed reply collects that job's result rather than
    running the command again (fox, 2026-10-31)."""
    command = str(command or "").strip()
    if not command:
        return {"error": "command required"}
    resumed = context.resume_run or {}
    if resumed.get("job_id"):
        sandbox = db.session.get(Sandbox, resumed.get("sandbox_id"))
        if sandbox is None or sandbox.state in ("destroyed", "destroy_pending"):
            return {"error": "the sandbox this command ran in is gone"}
        result = _execute(
            sandbox, command, policy.sandbox_timeout(), job_id=resumed["job_id"]
        )
        return _finished(result)
    sandbox = ready(context)

    def checkpoint_job(job_id):
        context.checkpoint({"sandbox_id": sandbox.id, "job_id": job_id})

    on_job = checkpoint_job if context.checkpoint else None

    return _with_fresh_note(
        sandbox,
        _finished(_execute(sandbox, command, policy.sandbox_timeout(), on_job=on_job)),
    )


def write_file(context, path, content):
    return _in_turn(context, lambda: _write_file(context, path, content))


def _write_file(context, path, content):
    path = str(path or "").strip()
    if not path:
        return {"error": "path required"}
    raw_bytes = str(content or "").encode()
    quoted = shlex.quote(path)
    sandbox = ready(context)
    timeout = policy.sandbox_timeout()
    if len(raw_bytes) <= PUT_CHUNK_BYTES:
        encoded = base64.b64encode(raw_bytes).decode()
        command = (
            f'mkdir -p "$(dirname {quoted})" && '
            f"printf %s {shlex.quote(encoded)} | base64 -d > {quoted} && wc -c < {quoted}"
        )
        result = _finished(_execute(sandbox, command, timeout))
        if result.get("exit_code") == 0 and not result.get("error"):
            result = {
                "path": path,
                "bytes": int((result["stdout"] or "0").strip() or 0),
            }
        return _with_fresh_note(sandbox, result)
    part = shlex.quote(path + ".part")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    begun = _execute(sandbox, f'mkdir -p "$(dirname {quoted})" && : > {part}', timeout)
    if _cmd_failed(begun):
        return _with_fresh_note(
            sandbox, _finished(begun) | {"error": f"could not write {path}"}
        )
    for start in range(0, len(raw_bytes), PUT_CHUNK_BYTES):
        piece = base64.b64encode(raw_bytes[start : start + PUT_CHUNK_BYTES]).decode()
        wrote = _execute(sandbox, f"printf %s {piece} | base64 -d >> {part}", timeout)
        if _cmd_failed(wrote):
            _execute(sandbox, f"rm -f {part}", timeout)
            return _with_fresh_note(
                sandbox, {"error": f"writing {path} stopped at byte {start}"}
            )
    placed = _execute(
        sandbox,
        f'test "$(sha256sum < {part} | cut -d" " -f1)" = {digest} '
        f"&& mv -f {part} {quoted} && echo __PLACED__ || "
        f"{{ rm -f {part}; echo __MISMATCH__; }}",
        timeout,
    )
    if _cmd_failed(placed) or "__PLACED__" not in str(placed.get("stdout") or ""):
        return _with_fresh_note(
            sandbox, {"error": f"{path} did not arrive whole; write it again"}
        )
    return _with_fresh_note(sandbox, {"path": path, "bytes": len(raw_bytes)})


# A file leaves a sandbox as base64 on stdout, this many bytes a command,
# so no one job's output grows past what unsandbox returns comfortably.
SHARE_CHUNK_BYTES = 1024 * 1024


def share_file(context, path):
    return _in_turn(context, lambda: _share_file(context, path))


def _share_file(context, path):
    """A file in this chat's sandbox, kept as an attachment in its chat:
    what a model hands the person (a deck, a build, an image) since the
    sandbox's disk is never theirs to browse. Read in chunks & checked
    against its sha256, under the upload size limit."""
    path = str(path or "").strip()
    if not path:
        return {"error": "path required"}
    if context.room_id is None:
        return {"error": "no chat to keep a file in"}
    quoted = shlex.quote(path)
    sandbox = ready(context)
    probe = _execute(
        sandbox,
        f'p={quoted}; if [ -d "$p" ]; then echo __DIR__; '
        f'elif [ ! -f "$p" ]; then echo __MISSING__; '
        f'else stat -c %s "$p" && sha256sum < "$p" | cut -d" " -f1 && '
        f'(file -b --mime-type "$p" 2>/dev/null || echo); fi',
        policy.sandbox_timeout(),
    )
    lines = str(probe.get("stdout") or "").splitlines()
    if probe.get("status") not in ("completed", None) or not lines:
        return _finished(probe) | {"error": "could not read the sandbox"}
    if lines[0] == "__DIR__":
        return {
            "error": f"{path} is a folder: zip it first (cd {quoted} && "
            "zip -qr /root/out.zip .) & share the zip"
        }
    if lines[0] == "__MISSING__" or not lines[0].isdigit():
        return {"error": f"no file at {path} in this chat's sandbox"}
    size, digest = int(lines[0]), (lines[1] if len(lines) > 1 else "")
    mime = lines[2].strip() if len(lines) > 2 else ""
    if size > max_bytes():
        return {
            "error": f"{path} is {size} bytes; files up to {max_bytes()} bytes "
            "can be shared (compress it or make it smaller)"
        }
    data = b""
    while len(data) < size:
        chunk = _execute(
            sandbox,
            f"tail -c +{len(data) + 1} {quoted} | head -c {SHARE_CHUNK_BYTES} "
            "| base64 -w0",
            policy.sandbox_timeout(),
        )
        try:
            piece = base64.b64decode(str(chunk.get("stdout") or "").strip())
        except ValueError:
            piece = b""
        if chunk.get("exit_code") not in (0, None) or not piece:
            return {"error": f"reading {path} stopped at byte {len(data)}"}
        data += piece
    if hashlib.sha256(data).hexdigest() != digest:
        return {"error": f"{path} changed while it was read; share it again"}
    name = path.rstrip("/").rsplit("/", 1)[-1] or "file"
    attachment = save_attachment(
        context.room_id,
        data,
        name,
        mimetypes.guess_type(name)[0] or mime,
        "sandbox",
    )
    return {
        "path": path,
        "artifacts": [attachment_json(attachment)],
        "note": "paste its markdown into your reply to give the person the file",
    }


# A file goes into a sandbox as base64 inside its command, this many bytes
# a command: a command travels as one argument, & Linux refuses any one
# argument past 128 KiB (MAX_ARG_STRLEN), so 64 KiB (~87 KiB of base64)
# leaves room for the rest of the line.
PUT_CHUNK_BYTES = 64 * 1024
PUBLIC_ID = re.compile(r"\b([0-9a-f]{32})\b")


def attachment_of_chat(room_id, link):
    """This chat's attachment that `link` names: its /attachments/<id>/<name>
    path, a full URL or a markdown link holding one, or its bare id. Only a
    file of this chat: a model never copies another chat's files."""
    found = PUBLIC_ID.search(str(link or ""))
    if not found or room_id is None:
        return None
    return Attachment.query.filter_by(public_id=found.group(1), room_id=room_id).first()


def put_attachment(context, attachment, path=None):
    return _in_turn(context, lambda: _put_attachment(context, attachment, path))


def _put_attachment(context, link, path):
    """One of this chat's files (an upload, or what a sandbox or run_code
    made & shared) written into its sandbox: the way back in for a file
    whose sandbox was destroyed (reaped, or remade) since our blob store
    keeps it while the chat lives. Written in chunks beside its path,
    checked against its sha256, then moved into place."""
    if context.room_id is None:
        return {"error": "no chat to take a file from"}
    attachment = attachment_of_chat(context.room_id, link)
    if attachment is None:
        return {
            "error": "no file of this chat at that link; pass an "
            "/attachments/<id>/<name> link this chat holds"
        }
    data = read_attachment(attachment)
    if data is None:
        return {"error": f"{attachment.filename}'s bytes are gone from our store"}
    path = str(path or "").strip() or f"/root/work/{attachment.filename}"
    quoted = shlex.quote(path)
    part = shlex.quote(path + ".part")
    sandbox = ready(context)
    timeout = policy.sandbox_timeout()
    begun = _execute(sandbox, f'mkdir -p "$(dirname {quoted})" && : > {part}', timeout)
    if _cmd_failed(begun):
        return _finished(begun) | {"error": f"could not write {path}"}
    for start in range(0, len(data), PUT_CHUNK_BYTES):
        piece = base64.b64encode(data[start : start + PUT_CHUNK_BYTES]).decode()
        wrote = _execute(sandbox, f"printf %s {piece} | base64 -d >> {part}", timeout)
        if _cmd_failed(wrote):
            _execute(sandbox, f"rm -f {part}", timeout)
            return {"error": f"writing {path} stopped at byte {start}"}
    placed = _execute(
        sandbox,
        f'test "$(sha256sum < {part} | cut -d" " -f1)" = {attachment.sha256} '
        f"&& mv -f {part} {quoted} && echo __PLACED__ || "
        f"{{ rm -f {part}; echo __MISMATCH__; }}",
        timeout,
    )
    if _cmd_failed(placed) or "__PLACED__" not in str(placed.get("stdout") or ""):
        return {"error": f"{path} did not arrive whole; put it again"}
    return _with_fresh_note(
        sandbox,
        {
            "path": path,
            "bytes": len(data),
            "sha256": attachment.sha256,
            "from": attachment.url,
        },
    )


# A markdown link or image whose target is a path in a sandbox, not a URL:
# "[deck](/tmp/out/deck.pptx)" or "![plot](/root/work/plot.png)". A model
# writes one instead of calling sandbox_share_file & the person gets a
# dead link (fox, 2026-11-01).
SANDBOX_LINK = re.compile(
    r"(!?)\[([^\]\n]*)\]\(((?:/tmp|/root|~|/home|/work|/srv)/[^)\s]+)\)"
)


def _linked_paths(text):
    paths = []
    for match in SANDBOX_LINK.finditer(text or ""):
        if match.group(3) not in paths:
            paths.append(match.group(3))
    return paths


def missing_linked_files(context, text):
    """The sandbox paths `text` links to with no file behind them, found in
    one command & touching nothing (a reply's correction round asks before
    export_linked_files shares). [] without a chat sandbox."""
    paths = _linked_paths(text)[:10]
    if not paths or context is None or context.room_id is None:
        return []
    sandbox = Sandbox.query.filter_by(room_id=context.room_id).first()
    if sandbox is None or sandbox.state in ("destroyed", "destroy_pending"):
        return []
    targets = {("/root/" + p[2:] if p.startswith("~/") else p): p for p in paths}

    def check():
        current = Sandbox.query.filter_by(room_id=context.room_id).first()
        if current is None or current.state in ("destroyed", "destroy_pending"):
            return {"status": "gone"}
        return _execute(
            current,
            "for p in "
            + " ".join(shlex.quote(t) for t in targets)
            + '; do [ -f "$p" ] || echo "$p"; done',
            policy.sandbox_timeout(),
        )

    probe = _in_turn(context, check, kind="turn")
    if probe.get("status") not in ("completed", None):
        return []  # could not look: never claim a file is missing
    gone = set(str(probe.get("stdout") or "").splitlines())
    return [targets[t] for t in targets if t in gone]


def export_linked_files(context, text):
    """`text` with every link to a file in this chat's sandbox pointing at
    that file shared as an attachment (share_file); a path with no file
    becomes words saying so. Only a chat that already has a sandbox is
    touched: a stray path never makes one. Returns (text, shared [{path,
    url, ...}], missing [path])."""
    paths = _linked_paths(text)
    if not paths or context is None or context.room_id is None:
        return text, [], []
    sandbox = Sandbox.query.filter_by(room_id=context.room_id).first()
    if sandbox is None or sandbox.state in ("destroyed", "destroy_pending"):
        return text, [], []
    shared, missing, urls = [], [], {}
    for path in paths[:10]:
        target = "/root/" + path[2:] if path.startswith("~/") else path
        try:
            result = share_file(context, target)
        except Exception as e:  # noqa: BLE001 — a link left as words, not a crash
            result = {"error": str(e)}
        if result.get("artifacts"):
            item = dict(result["artifacts"][0], path=path)
            shared.append(item)
            urls[path] = item["url"]
        else:
            missing.append(path)

    def relink(match):
        bang, label, path = match.groups()
        if path in urls:
            return f"{bang}[{label}]({urls[path]})"
        if path in missing:
            return f"{label or path} (not shared: no file at {path} in this chat's sandbox)"
        return match.group(0)

    return SANDBOX_LINK.sub(relink, text), shared, missing


# -- uncloseai-cli in the sandbox --------------------------------------------


def arm_proxy(sandbox, model):
    """A fresh token for this sandbox, in its env vault, & our proxy set to
    answer it with `model`. The token is never returned or logged."""
    token = "ocsb-" + secrets.token_urlsafe(32)
    un.set_service_env(
        sandbox.service_id,
        {
            "MODEL_ENDPOINT_0": policy.public_url() + "/api/sandbox/v1",
            "MODEL_API_KEY_0": token,
            "MODEL_ID_0": model,
            "MODEL_LABEL_0": "opencompletion",
            # vLLM's qwen tool parser strips text-format <tool_call> from
            # content (a request without tools comes back empty), so
            # uncloseai-cli declares native tools from its first turn, as
            # fox's own development.env does for qwen.
            "UNCLOSEAI_NATIVE_TOOLS": "on",
        },
    )
    sandbox.token_sha256 = token_hash(token)
    sandbox.model = model
    db.session.commit()


DELEGATE_POLL_S = 15
# What uncloseai-cli can use (`unclose --tools --json`), learned from a
# sandbox & named in the delegate tool's description, so the chat model
# knows a delegate can research & use services, not only code. Refreshed
# when a delegate starts & this is older than TOOLSET_TTL_S.
TOOLSET_TTL_S = 6 * 3600
_toolset = {"names": [], "at": 0.0}


def delegate_toolset():
    """The tool names uncloseai-cli offered last we asked, or []."""
    return list(_toolset["names"])


def refresh_toolset(sandbox):
    """Ask this sandbox's uncloseai-cli what it can use, when our answer is
    stale. An older uncloseai-cli without --tools (exit 2) leaves it empty.
    Best effort: a failure never holds up a delegate."""
    if time.time() - _toolset["at"] < TOOLSET_TTL_S:
        return
    _toolset["at"] = time.time()
    try:
        asked = _execute(
            sandbox,
            "PATH=/root/.local/bin:$PATH timeout 10 unclose --tools --json 2>/dev/null",
            20,
        )
        listed = json.loads(asked.get("stdout") or "{}")
        names = [
            str(tool["name"])[:40]
            for tool in listed.get("tools") or []
            if isinstance(tool, dict) and tool.get("name")
        ]
        if listed.get("schema") == "unclose-tools/1" and names:
            _toolset["names"] = names[:40]
            print(
                f"[INFO] uncloseai-cli offers {len(names)} tools: "
                f"{', '.join(_toolset['names'])}"
            )
        else:
            print("[INFO] uncloseai-cli lists no tools (older than --tools)")
    except Exception as e:  # noqa: BLE001 — optional
        print(f"[WARN] could not learn uncloseai-cli's tools: {e}")


# A review waits this long for its overseer, then lets the run go on.
OVERSEER_TIMEOUT_S = 30
DELEGATE_RESTARTS = 1  # a run lost to a stopped sandbox is started again
DELEGATE_DIR = "/root/.opencompletion"
ANSI = r"s/\x1b\[[0-9;?]*[A-Za-z]//g"


_MARKER_LINE = re.compile(r"(?m)^__(?:EXIT|VITALS|STDERR|LOST)__.*\n?")


def _unmarked(text):
    """Text from a poll without our own marker lines: they are ours, never
    the run's (one reached a reply's stderr box, 2026-10-31)."""
    return _MARKER_LINE.sub("", text or "")


def stop_command(run_dir):
    """Kill a delegate run & everything it started: uncloseai-cli runs its
    commands in their own sessions, so killing its pid alone left a long
    `make test` running on (2026-10-31). The tree is walked through
    parent pids (pgrep -P), TERM first, then KILL for what ignored it."""
    return (
        f"P=$(cat {run_dir}/pid 2>/dev/null); "
        'if [ -n "$P" ]; then T=$P; N=$P; '
        'while [ -n "$N" ]; do N=$(for p in $N; do pgrep -P "$p"; done); T="$T $N"; done; '
        "kill -TERM $T 2>/dev/null; sleep 2; kill -KILL $T 2>/dev/null; fi; "
        "echo stopped"
    )


def delegate(context, task):
    """_delegate, with its proxy token revoked however the run ends
    (finished, stopped, failed, timed out, raised): a token that outlived
    its run let anything left in the sandbox keep calling our model while
    the sandbox ran, & came back to life when it was unfrozen (2026-10-30)."""
    armed = {}

    def run():
        try:
            return _delegate(context, task, armed)
        finally:
            revoke_proxy(armed.get("sandbox_id"), armed.get("token_sha256"))

    # One delegate a chat at a time (see _locks): its whole run.
    return _in_turn(context, run, kind="delegate")


def files_written(vitals, limit=20):
    """The files a delegate's run changed (its vitals), as full sandbox
    paths: uncloseai-cli works from /root, so "ago/x.py" is /root/ago/x.py."""
    if not isinstance(vitals, dict):
        return []
    files = vitals.get("files")
    if not isinstance(files, dict):
        return []
    changed = files.get("changed")
    if not isinstance(changed, list):
        return []
    paths = []
    for path in changed:
        path = str(path)
        full = path if path.startswith("/") else "/root/" + path.lstrip("./")
        if full not in paths:
            paths.append(full)
    return paths[:limit]


def _review(context, sandbox, run_dir, task, watch, vitals, log_tail):
    """Ask the run's overseer (the chat's model) how it goes & act on it:
    continue, steer (a note the run reads at its next turn, via
    `unclose --steer`), or stop. A failed review is a continue."""
    now = time.monotonic()
    digest = {
        "task": task,
        "elapsed": oversight.minutes(now - watch.started),
        "since_progress": oversight.minutes(now - watch.last_progress),
        "vitals": vitals or {},
        "log_tail": log_tail,
    }
    timer = None
    try:
        with gevent.Timeout(OVERSEER_TIMEOUT_S) as timer:
            said = context.oversee(digest)
    except (Exception, gevent.Timeout) as e:  # noqa: BLE001 — a review is optional
        if isinstance(e, gevent.Timeout) and e is not timer:
            raise
        print(f"[WARN] overseer review skipped: {e or 'timed out'}")
        said = None
    decision, note = oversight.parse_decision(said)
    verdict = {"decision": decision, "note": note, "at": digest["elapsed"]}
    if decision == "steer":
        undelivered = _steer(sandbox, run_dir, watch.session_id, note)
        if undelivered:
            verdict["undelivered"] = undelivered
    return verdict


NO_STEERING = "this sandbox's uncloseai-cli takes no notes yet"
STEER_NOTE_CHARS = 4000


def _steer(sandbox, run_dir, session_id, note):
    """Hand a running delegate a note (`unclose --steer`): None once it is
    delivered, else why it was not."""
    # By its session id when the vitals gave one (the durable handle),
    # else its pid. The note joins its conversation at its next model
    # call, as a note typed into the interactive REPL does.
    target = shlex.quote(session_id) if session_id else f"$(cat {run_dir}/pid)"
    steered = _execute(
        sandbox,
        "PATH=/root/.local/bin:$PATH unclose --steer "
        f"{target} {shlex.quote(note)} 2>&1",
        30,
    )
    code = steered.get("exit_code")
    if code == 2:
        # An uncloseai-cli without the steering inbox (an older image)
        # refuses the flag: the note is shown, not delivered.
        return NO_STEERING
    if _cmd_failed(steered):
        # 3: no running agent matched; 4: empty note; or timeout/error.
        why = (
            steered.get("error")
            or steered.get("stdout")
            or (
                f"command {steered.get('status')}"
                if steered.get("status") not in ("completed", None)
                else "refused"
            )
        )
        return str(why).strip()[:120] or "refused"
    return None


def revoke_proxy(sandbox_id, armed_hash):
    """Forget a run's proxy token, unless a newer run has armed its own
    since (that run's token stays good). Never raises: it runs on every
    way out of a delegate."""
    if not sandbox_id or not armed_hash:
        return
    try:
        db.session.rollback()  # a failed run may have left one open
        sandbox = db.session.get(Sandbox, sandbox_id)
        if sandbox is not None and sandbox.token_sha256 == armed_hash:
            sandbox.token_sha256 = None
            db.session.commit()
    except Exception as e:  # noqa: BLE001 — revocation must not mask the result
        db.session.rollback()
        print(f"[WARN] could not revoke sandbox {sandbox_id}'s proxy token: {e}")


def _delegate(context, task, armed):
    """uncloseai-cli (`unclose -p`) on a task in this chat's sandbox, run in
    the background: we poll it every DELEGATE_POLL_S with a short command,
    showing `unclose --peek`'s view of its session as progress, until it
    writes its exit code. Each poll is its own quick job, so a moment of
    unsandbox unavailability costs one poll, not the run; Stop or the time
    limit kills it."""
    task = str(task or "").strip()
    if not task:
        return {"error": "task required"}
    run = _DelegateRun(context, task)
    # Starting it takes the sandbox's turn; following it does not.
    failed = _in_turn(context, lambda: run.begin(armed))
    if failed:
        return failed
    return run.follow()


def _start_command(run_dir, model, task, session_id):
    """Start uncloseai-cli in the background, detached from our poll's job,
    resuming the chat's session when there is one; prints its pid."""
    resume = f"--resume {shlex.quote(session_id)} " if session_id else ""
    inner = (
        ". /run/unsandbox/vault.sh 2>/dev/null; export PATH=/root/.local/bin:$PATH; "
        f"unclose {resume}-p --no-markdown --model {shlex.quote(model)} "
        f"{shlex.quote(task)} "
        f"> {run_dir}/answer 2> {run_dir}/stderr & echo $! > {run_dir}/pid; "
        f"wait $!; echo $? > {run_dir}/exit"
    )
    return (
        # It works where the chat's own files are (/root/work, our tools'
        # examples): from /root, uncloseai-cli's model made itself a
        # ~/claude-workdir, a habit from other harnesses, & a sandbox held two
        # work trees (fox, 2026-11-06).
        f"mkdir -p {run_dir} /root/work && rm -f {run_dir}/exit && cd /root/work && "
        f"setsid nohup bash -c {shlex.quote(inner)} > /dev/null 2>&1 < /dev/null & "
        f"sleep 1; cat {run_dir}/pid"
    )


# A poll's peek, newest bytes kept: a burst bigger than this between two
# polls keeps its end (the cursor still moves past all of it).
PEEK_MAX_BYTES = 200000
PEEK_OFFSET_MARK = "__PEEK_OFFSET__ "


def _poll_command(run_dir, since=0):
    """One poll of a run: its vitals line, then its answer once it wrote an
    exit code, __LOST__ when its process is gone, else its peek: every
    session event after byte `since` & the next cursor (`unclose --peek
    <pid> since=<bytes>`; an older uncloseai-cli ignores the token & replays
    its last events, with no cursor)."""
    # First line: uncloseai-cli's vitals (`unclose --vitals <pid>`, the
    # unclose-vitals/1 JSON: plan, turn, context, tools, files, model
    # health, tokens, time), asked like peek; an older uncloseai-cli
    # without it prints nothing here.
    return (
        f"V=$(PATH=/root/.local/bin:$PATH timeout 4 unclose --vitals "
        f"$(cat {run_dir}/pid 2>/dev/null) 2>/dev/null | head -c 20000 | tr -d '\\n'); "
        f'[ -n "$V" ] && printf \'__VITALS__ %s\\n\' "$V"; '
        f"if [ -f {run_dir}/exit ]; then echo __EXIT__$(cat {run_dir}/exit); "
        f"cat {run_dir}/answer; echo __STDERR__; tail -c 3000 {run_dir}/stderr; "
        f"elif ! kill -0 $(cat {run_dir}/pid 2>/dev/null) 2>/dev/null; then "
        f"echo __LOST__; tail -c 2000 {run_dir}/stderr 2>/dev/null; "
        # PYTHONUNBUFFERED: peek follows until `timeout` kills it, & a
        # block-buffered pipe dies with it unflushed: every poll came back
        # empty & the progress line never moved (2026-10-31).
        f"else PATH=/root/.local/bin:$PATH PYTHONUNBUFFERED=1 timeout 6 unclose --peek "
        f"\"$(cat {run_dir}/pid) since={int(since)}\" 2>&1 | sed -E '{ANSI}' "
        f"| tail -c {PEEK_MAX_BYTES}; fi"
    )


def _read_peek_offset(out):
    """Split a peek's closing cursor line off: (text, next cursor or None)."""
    head, _, last = out.rstrip().rpartition("\n")
    last = last.strip()
    if last.startswith(PEEK_OFFSET_MARK) and last[len(PEEK_OFFSET_MARK) :].isdigit():
        return head, int(last[len(PEEK_OFFSET_MARK) :])
    return out, None


def _read_vitals(out):
    """Split a poll's leading __VITALS__ line off: (vitals or None, rest)."""
    if not out.startswith("__VITALS__ "):
        return None, out
    line, _, out = out.partition("\n")
    try:
        parsed = json.loads(line[len("__VITALS__ ") :])
    except ValueError:
        return None, out
    return (parsed if isinstance(parsed, dict) else None), out


class _DelegateRun:
    """One delegate run's state, from its sandbox to its result: begin()
    reattaches or launches it, follow() polls it until it ends."""

    def __init__(self, context, task):
        self.context = context
        self.task = task
        self.note = None
        self.restarts = 0
        self.last_vitals = None
        self.deadline = None
        self.limit = None
        self.takes_notes = True
        self.peek_offset = 0

    def begin(self, armed):
        """Find its sandbox & start it (or reattach): an error result, or
        None once it runs."""
        resumed = self.context.resume_run
        if resumed:
            gone = self._reattach(resumed, armed)
            if gone:
                return gone
        else:
            self._prepare_fresh(armed)
        # A chat's delegates share one uncloseai-cli session: a new one resumes
        # it, remembering the work before (fox, 2026-10-31). A new sandbox has
        # none; one that will not resume falls back to a fresh start.
        self.session = {
            "id": None if (resumed or self.note) else self.sandbox.delegate_session_id,
            "resumed": False,
        }
        # No clock limit unless OPENCOMPLETION_DELEGATE_TIMEOUT_S sets one:
        # progress & its overseer decide (tools/oversight.py).
        self.limit = policy.delegate_timeout()
        if resumed:
            self.deadline = float(resumed.get("deadline") or 0) or None
            return None
        failed = self.launch()
        if failed:
            return failed
        self.deadline = time.time() + self.limit if self.limit else None
        if self.context.checkpoint:
            # Where to find this run again if our server restarts.
            self.context.checkpoint(
                {
                    "sandbox_id": self.sandbox.id,
                    "run_dir": self.run_dir,
                    "deadline": self.deadline,
                    "token_sha256": self.sandbox.token_sha256,
                }
            )
        return None

    def _reattach(self, resumed, armed):
        # Our server restarted while uncloseai-cli ran: the run went on in
        # its sandbox, so reattach to it rather than start it again (fox,
        # 2026-10-31). Its token is still armed; revoked when it ends.
        sandbox = db.session.get(Sandbox, resumed.get("sandbox_id"))
        if sandbox is None or sandbox.state in ("destroyed", "destroy_pending"):
            return {"error": "the sandbox this run was in is gone"}
        armed.update(sandbox_id=sandbox.id, token_sha256=resumed.get("token_sha256"))
        _call_wait_running(sandbox.service_id, getattr(self.context, "stopped", None))
        if sandbox.state != "running":
            sandbox.state = "running"
            db.session.commit()
        self.sandbox = sandbox
        self.model = self.context.model or sandbox.model
        self.run_dir = resumed["run_dir"]
        return None

    def _prepare_fresh(self, armed):
        sandbox = ready(self.context)
        refresh_toolset(sandbox)
        self.sandbox = sandbox
        self.model = self.context.model or sandbox.model
        # Armed afresh for every run: a new token, & the vault's settings
        # as this server has them now (an older sandbox catches up).
        arm_proxy(sandbox, self.model)
        armed.update(sandbox_id=sandbox.id, token_sha256=sandbox.token_sha256)
        self.note = fresh_note(sandbox)
        if self.note:
            # uncloseai-cli starts in the new sandbox: it needs the history.
            self.task = f"{self.note}\n\nTask: {self.task}"
        self.run_dir = shlex.quote(f"{DELEGATE_DIR}/delegate-{secrets.token_hex(4)}")

    def launch(self):
        """Start uncloseai-cli: an error result, or None once it runs."""
        self.session["resumed"] = bool(self.session["id"])
        self.session["launched_at"] = time.monotonic()
        if not self.session.get("id"):
            self.peek_offset = 0
        started = _execute(
            self.sandbox,
            _start_command(self.run_dir, self.model, self.task, self.session["id"]),
            60,
        )
        if (
            started.get("status") != "completed"
            or not (started.get("stdout") or "").strip()
        ):
            result = _finished(started)
            cause = result.get("error")
            result["error"] = "uncloseai-cli did not start" + (
                f" ({cause})" if cause else ""
            )
            return result
        return None

    def _stopped(self):
        return bool(self.context.stopped and self.context.stopped())

    def _over(self):
        return bool(self.deadline) and time.time() > self.deadline

    def _kill(self):
        try:
            _execute(self.sandbox, self.stop, 30)
        except Exception as e:  # noqa: BLE001 — teardown must complete cleanly
            print(
                f"[WARN] could not stop delegate in sandbox "
                f"{getattr(self.sandbox, 'name', self.sandbox)}: {e}"
            )

    def follow(self):
        """Poll the run until it ends; its result."""
        # The peek's cursor: 0 reads the session from its start (a resumed
        # run's log is rebuilt whole), then only what each poll finds new.
        self.peek_offset = 0
        self.recent = ""  # its newest activity, for an overseer's review
        self.stop = stop_command(self.run_dir)
        self.next_tick = time.monotonic() + DELEGATE_POLL_S
        self.watch = oversight.Watch(time.monotonic())
        self.card = {"session": {"resumed": self.session["resumed"]}}
        while True:
            if self._stopped():
                self._kill()
                return {"status": "stopped", "error": "stopped: Stop was pressed"}
            if self._over():
                self._kill()
                return {
                    "status": "timeout",
                    "error": f"uncloseai-cli did not finish within "
                    f"{self.limit}s (OPENCOMPLETION_DELEGATE_TIMEOUT_S)",
                }
            if not self._wait_for_tick():
                continue  # the top of the loop stops it & says why
            try:
                polled = _execute(
                    self.sandbox, _poll_command(self.run_dir, self.peek_offset), 30
                )
            except Exception as e:  # noqa: BLE001 — a blip costs one poll
                if _transient(e):
                    continue
                raise
            ended = self._tick(polled.get("stdout") or "")
            if ended is not None:
                return ended

    def _wait_for_tick(self):
        """Sleep to the next tick: False when Stop or the deadline came
        first."""
        # One tick every DELEGATE_POLL_S, start to start: the poll & the
        # summary it may wait for come out of the same 15s, so the card
        # updates on a steady beat (fox, 2026-10-31). Between ticks, look
        # for Stop every second.
        for _ in range(math.ceil(max(0.0, self.next_tick - time.monotonic()))):
            if self._stopped() or self._over():
                break
            gevent.sleep(min(1, max(0.0, self.next_tick - time.monotonic())))
        if self._stopped() or self._over():
            return False
        self.next_tick = time.monotonic() + DELEGATE_POLL_S
        return True

    def _tick(self, out):
        """Act on one poll's output: a result once the run ended, else None."""
        vitals, out = _read_vitals(out)
        if vitals is not None:
            self.last_vitals = vitals
        if out.startswith("__LOST__"):
            return self._lost(out)
        if out.startswith("__EXIT__"):
            return self._exited(out)
        out, offset = _read_peek_offset(out)
        if offset is not None:
            self.peek_offset = offset
        return self._progressed(vitals, out.strip(), new_only=offset is not None)

    def _lost(self, out):
        if self.restarts < DELEGATE_RESTARTS:
            # The sandbox stopped under it (a freeze or a host restart ends
            # every process in it): wake it & start the run again, once.
            self.restarts += 1
            if self.context.progress:
                self.context.progress(
                    "The sandbox stopped mid-run; starting uncloseai-cli again."
                )
            _call_wait_running(
                self.sandbox.service_id, getattr(self.context, "stopped", None)
            )
            if self.watch.session_id:
                self.session["id"] = self.watch.session_id
            elif not self.session.get("id"):
                self.peek_offset = 0
            return self.launch()
        # Lost again: say so rather than loop.
        return {
            "status": "lost",
            "error": "uncloseai-cli's run was lost twice: the sandbox stopped "
            "mid-run & again after a restart",
            "stderr": _clip(out[len("__LOST__") :].strip()),
        }

    def _exited(self, out):
        head, _, rest = out.partition("\n")
        answer, _, stderr = rest.partition("__STDERR__\n")
        try:
            code = int(head[len("__EXIT__") :].strip())
        except ValueError:
            code = None
        if (
            code != 0
            and self.session["resumed"]
            and time.monotonic() - self.session.get("launched_at", 0) < 120
        ):
            # Its session would not resume (gone, or unreadable): start
            # fresh, once, & forget it.
            print(f"[WARN] sandbox {self.sandbox.name}: session would not resume")
            self.session["id"] = None
            self.sandbox.delegate_session_id = None
            db.session.commit()
            failed = self.launch()
            if failed:
                return failed
            self.card["session"] = {"resumed": False}
            return None
        return self._result(code, answer, stderr)

    def _result(self, code, answer, stderr):
        result = {
            "status": "completed",
            "exit_code": code,
            "answer": _clip(_unmarked(answer).rstrip()),
            "stderr": _clip(_unmarked(stderr).rstrip()),
        }
        if code != 0:
            result["error"] = f"uncloseai-cli exited {code}"
        if self.note:
            result["sandbox_note"] = self.note
        written = files_written(self.last_vitals)
        if written:
            # Told where it counts: the files it made are the person's
            # only once shared (fox, 2026-11-01: models linked /tmp/...).
            result["files_written"] = written
            result["files_note"] = (
                "The person cannot open these until you share each one "
                "they need with sandbox_share_file."
            )
        if self.last_vitals is not None and self.context.progress:
            self.card.pop("pulse", None)  # it has stopped: no heartbeat
            # final numbers
            self.context.progress("", vitals=self.last_vitals, card=self.card)
        return result

    def _progressed(self, vitals, progress, new_only=False):
        """A run still going: note its progress, stop it when stalled or
        its overseer says so, & show its card. new_only: `progress` is
        exactly what the session wrote since the last poll (a cursor
        peek), not a replay of its last rows."""
        now = time.monotonic()
        self._pass_notes()
        if progress:
            self.recent = (f"{self.recent}\n{progress}" if new_only else progress)[
                -4000:
            ]
        watch = self.watch
        watch.observe(vitals, progress, now)
        if watch.session_id and watch.session_id != self.sandbox.delegate_session_id:
            self.sandbox.delegate_session_id = watch.session_id  # the next resumes it
            db.session.commit()
        if watch.stalled(now):
            self._kill()
            return {
                "status": "stalled",
                "error": "stopped: no progress for "
                f"{oversight.minutes(now - watch.last_progress)} (no plan step, "
                "file change or new activity; OPENCOMPLETION_DELEGATE_STALL_S)",
            }
        if watch.review_due(now) and self.context.oversee:
            watch.reviewed(now)
            verdict = _review(
                self.context,
                self.sandbox,
                self.run_dir,
                self.task,
                watch,
                vitals,
                self.recent,
            )
            self.card["oversight"] = verdict
            if verdict["decision"] == "stop":
                self._kill()
                if self.context.progress:
                    self.card.pop("pulse", None)
                    self.context.progress("", vitals=self.last_vitals, card=self.card)
                return {
                    "status": "stopped",
                    "error": f"stopped by its overseer: {verdict['note']}",
                }
        self._pulse(now)
        if (progress or vitals) and self.context.progress:
            extra = {"vitals": vitals} if vitals is not None else {}
            if new_only:
                extra["new_only"] = True
            self.context.progress(progress, card=self.card, **extra)
        return None

    def _pass_notes(self):
        """What people sent our reply since the last tick goes to the run
        now (context.notes), not an hour on when its round ends. Best
        effort: one not delivered is offered again next tick, & the chat's
        model reads them all after the round either way."""
        if not (self.context.notes and self.takes_notes):
            return

        def deliver(note):
            try:
                undelivered = _steer(
                    self.sandbox,
                    self.run_dir,
                    self.watch.session_id,
                    str(note)[:STEER_NOTE_CHARS],
                )
            except Exception as e:  # noqa: BLE001 — a note never ends a run
                print(f"[WARN] could not pass a note to a delegate: {e}")
                return False
            if undelivered == NO_STEERING:
                self.takes_notes = False  # an older uncloseai-cli: stop asking
            return undelivered is None

        self.context.notes(deliver)

    def _pulse(self, now):
        # Its heartbeat, for whoever waits: how long since it last moved &
        # when its overseer looks next.
        self.card["pulse"] = {
            "moved_s": round(now - self.watch.last_progress),
            "review_in_s": (
                max(0, round(self.watch.next_review - now))
                if self.context.oversee and policy.delegate_review_s()
                else None
            ),
        }
