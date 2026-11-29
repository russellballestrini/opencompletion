"""Tools a chat model may call. Read docs/TOOLS.md first.

Each is opt-out from vars.sh (tools/policy.py):

    web_search   keyless search over five vendors' free tiers
                 (tools/keyless_search.py). Runs in the asker's browser
                 (tools/browser.py + static/js/chat/8-tools.js), or on
                 our server for someone on OPENCOMPLETION_SERVER_EGRESS_USERS.
    web_fetch    read one page (tools/web_fetch.py, the shared crawler in
                 tools/crawler/). Server only, so egress users only.
    run_code     one-off code on unsandbox, no network (tools/sandbox.py):
                 anyone allowed to run code.
    sandbox_shell, sandbox_write_file, sandbox_share_file,
    sandbox_put_attachment, delegate
                 this chat's own unsandbox sandbox & the uncloseai-cli in
                 it (tools/sandbox.py, routes/sandbox_proxy.py): egress
                 users only.

app.chat_gpt is the only caller: `schemas(context)` names what a reply
may call, `ToolCallCollector` & `run_round` (tools/loop.py) do the rest.
Adding a tool: a schema, a branch in `run`, & a line in `offered`.
"""

from dataclasses import dataclass, field
from typing import Callable, Optional

from tools import browser, policy
from tools.loop import ToolCallCollector, out_of_rounds, run_round  # noqa: F401
from tools.policy import max_rounds  # noqa: F401

register = browser.register
abandon = browser.abandon

SEARCH_LIMIT = 5
SNIPPET_CHARS = 600

WEB_SEARCH = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Search the web. Use it for anything recent, anything you are "
            "unsure of, or when the person asks you to look something up. "
            "Returns pages (url, title, snippet); cite the urls you use."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to search for"},
            },
            "required": ["query"],
        },
    },
}

WEB_FETCH = {
    "type": "function",
    "function": {
        "name": "web_fetch",
        "description": (
            "Read one web page as text, for when a search snippet is not "
            "enough or the person gives you a link."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "An http(s) address"},
            },
            "required": ["url"],
        },
    },
}

RUN_CODE = {
    "type": "function",
    "function": {
        "name": "run_code",
        "description": (
            "Run a program in a fresh container, no network, nothing kept "
            "after it ends: the first choice for running code. One bash "
            "program can write several files, then build, test & run them. "
            "Files saved under /tmp/artifacts/ come back with markdown to paste."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "language": {"type": "string", "description": "e.g. python, bash, c"},
                "code": {"type": "string", "description": "The whole program"},
                "os": {
                    "type": "string",
                    "enum": ["linux", "freebsd"],
                    "description": "linux (default) or freebsd",
                },
            },
            "required": ["language", "code"],
        },
    },
}

SANDBOX_SHELL = {
    "type": "function",
    "function": {
        "name": "sandbox_shell",
        "description": (
            "Run one command in this chat's sandbox, a container kept between "
            "turns with network (shared with delegate): only for what "
            "run_code's fresh, offline container cannot do (the network, an "
            "install, files kept for later). Files it makes stay there until "
            "you share them."
        ),
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
}

SANDBOX_WRITE_FILE = {
    "type": "function",
    "function": {
        "name": "sandbox_write_file",
        "description": "Write a text file in this chat's sandbox (made or replaced).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "e.g. /root/work/main.py"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
}

SANDBOX_SHARE_FILE = {
    "type": "function",
    "function": {
        "name": "sandbox_share_file",
        "description": (
            "Give the person a file from this chat's sandbox, which they "
            "cannot see; paste the markdown it returns. Share each file you "
            "make for them without asking, unless they said not to."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "e.g. /root/work/deck.pptx"},
            },
            "required": ["path"],
        },
    },
}

SANDBOX_PUT_ATTACHMENT = {
    "type": "function",
    "function": {
        "name": "sandbox_put_attachment",
        "description": (
            "Copy one of this chat's files (a person's upload, or one you "
            "shared before) into this chat's sandbox, byte for byte: how a "
            "file gets back after its sandbox was remade. Use it before a "
            "delegate needs the file."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "attachment": {
                    "type": "string",
                    "description": "its link, e.g. /attachments/<id>/data.csv",
                },
                "path": {
                    "type": "string",
                    "description": "where it goes; default /root/work/<name>",
                },
            },
            "required": ["attachment"],
        },
    },
}

DELEGATE = {
    "type": "function",
    "function": {
        "name": "delegate",
        "description": (
            "Hand a multi-step coding task, setup included, to "
            "uncloseai-cli, an agent that works in this chat's sandbox "
            "until done: for work too big for one run_code program. Say "
            "what done means. Files it makes stay there; it can't share them, you do."
        ),
        "parameters": {
            "type": "object",
            "properties": {"task": {"type": "string"}},
            "required": ["task"],
        },
    },
}

SCHEMAS = {
    "web_search": WEB_SEARCH,
    "web_fetch": WEB_FETCH,
    "run_code": RUN_CODE,
    "sandbox_shell": SANDBOX_SHELL,
    "sandbox_write_file": SANDBOX_WRITE_FILE,
    "sandbox_share_file": SANDBOX_SHARE_FILE,
    "sandbox_put_attachment": SANDBOX_PUT_ATTACHMENT,
    "delegate": DELEGATE,
}


@dataclass(frozen=True)
class ToolContext:
    """Who asked: their socket (where a browser tool runs) & their sign in
    (whether our network may run one); chat_gpt adds the chat (a sandbox
    & attachments belong to it) & the model answering."""

    sid: Optional[str] = None
    email: Optional[str] = None
    # The address that asked (throttle.client_ip), for limits a tool call
    # counts against; None on a reply resumed after a restart.
    address: Optional[str] = None
    # Asked for a bare reply (chat's Bare toggle): no tools at all.
    bare: bool = False
    room_id: Optional[int] = None
    model: Optional[str] = None
    # Set by chat_gpt & run_round for long tools (delegate): stopped() is
    # true once the room's Stop was pressed; progress(text) shows how a
    # running call is getting on, under its line.
    stopped: Optional[Callable[[], bool]] = field(default=None, compare=False)
    progress: Optional[Callable[[str], None]] = field(default=None, compare=False)
    # Set by chat_gpt: summarize(previous, new_log[, final=True]) -> a
    # sentence or two on
    # how a long call is going (tools/loop.py), or None.
    summarize: Optional[Callable[[str, str], Optional[str]]] = field(
        default=None, compare=False
    )
    # Set by chat_gpt: checkpoint(state) saves where a long call (delegate)
    # can be picked up after a restart; resume_run, set on a resumed reply's
    # call, is that saved run, reattached instead of started again.
    checkpoint: Optional[Callable[[dict], None]] = field(default=None, compare=False)
    resume_run: Optional[dict] = field(default=None, compare=False)
    # Set by chat_gpt: oversee(digest) -> the overseer's one-line review of a
    # long delegate ("continue" | "steer: note" | "stop: why"), or None.
    oversee: Optional[Callable[[dict], Optional[str]]] = field(
        default=None, compare=False
    )
    # Set by chat_gpt: notes(deliver) offers a running delegate each message
    # people sent its reply meanwhile, deliver(words) -> True once passed on.
    notes: Optional[Callable[[Callable[[str], bool]], None]] = field(
        default=None, compare=False
    )

    @property
    def server_egress(self):
        return policy.server_egress_allowed(self.email)


def _too_many_runs(context):
    """A model's run_code counts as a person's Run does (routes/code.py),
    against whoever asked for this reply: else one message bought a
    hundred runs. A run being collected after a restart was counted when
    it began."""
    if not context.address or (context.resume_run or {}).get("job_id"):
        return None
    from throttle import CODE_THROTTLE, over_limit

    over = over_limit(CODE_THROTTLE, "code runs", key=context.address)
    return over[0] if over else None


def context(sid, user=None, bare=False):
    """Who asked: built inside their request (a socket event), which is
    where their address comes from; outside one there is none to count.
    `bare`: they asked for a reply from the conversation alone."""
    from flask import has_request_context

    from throttle import client_ip

    return ToolContext(
        sid=sid,
        email=getattr(user, "email", None),
        address=client_ip() if has_request_context() else None,
        bare=bare,
    )


def offered(context):
    """{tool name: "server" | "browser"}: what a reply to `context` may
    call, & where each runs."""
    if context is None or context.bare:
        return {}
    tools = {}
    if policy.web_search_enabled():
        if context.server_egress:
            tools["web_search"] = "server"
        elif context.sid:
            tools["web_search"] = "browser"
    if policy.web_crawl_enabled() and context.server_egress:
        tools["web_fetch"] = "server"
    if policy.run_code_enabled(signed_in=bool(context.email)):
        tools["run_code"] = "unsandbox"
    if policy.sandbox_enabled() and context.server_egress:
        tools["sandbox_shell"] = tools["sandbox_write_file"] = "sandbox"
        tools["sandbox_share_file"] = tools["sandbox_put_attachment"] = "sandbox"
        if policy.delegate_enabled() and context.model:
            tools["delegate"] = "sandbox"
    return tools


def schemas(context):
    return [schema_for(name) for name in offered(context)]


def schema_for(name):
    """A tool's schema; delegate's names what uncloseai-cli can use, once a
    sandbox has told us (tools/sandbox.py delegate_toolset)."""
    schema = SCHEMAS[name]
    if name != "delegate":
        return schema
    from tools.sandbox import delegate_toolset

    names = delegate_toolset()
    if not names:
        return schema
    function = dict(schema["function"])
    function["description"] += " It can use: " + ", ".join(names) + "."
    return dict(schema, function=function)


def label_for(name, arguments):
    if name == "run_code":
        label = str(arguments.get("language") or "code")
        if arguments.get("os") == "freebsd":
            label += " on FreeBSD"
        return label[:200]
    if arguments.get("task"):
        # A delegate's task is paragraphs; its line names it in a glance and
        # the whole task stays in the line's fold.
        lines = str(arguments["task"]).strip().splitlines()
        if lines:
            first = lines[0]
            return first if len(first) <= 80 else first[:79].rstrip() + "…"
    for key in ("query", "url", "command", "attachment", "path"):
        if arguments.get(key):
            lines = str(arguments[key]).strip().splitlines()
            if lines:
                return lines[0][:200]
    return name


def run(context, name, arguments):
    """Run one call where `offered` says it runs. A dict for the model,
    {"error"} included; never raises. A tool not offered (a model making
    one up, or a flag turned off mid-reply) is refused."""
    where = offered(context).get(name)
    if where is None:
        return {"error": f"{name} is not available here"}
    try:
        if name == "web_search":
            query = str(arguments.get("query") or "").strip()
            if not query:
                return {"error": "query required"}
            if where == "server":
                from tools import keyless_search

                found = keyless_search.search(query, limit=SEARCH_LIMIT)
            else:
                found = browser.ask(
                    context.sid,
                    "web_search",
                    {"query": query, "limit": SEARCH_LIMIT},
                    policy.browser_timeout(),
                )
            return shape_search(found)
        if name == "web_fetch":
            from tools import web_fetch

            return web_fetch.fetch_page(arguments.get("url"))
        if where in ("unsandbox", "sandbox"):
            from tools import sandbox

            if name == "run_code":
                refused = _too_many_runs(context)
                if refused:
                    return {"error": refused}
                return sandbox.run_code(
                    context,
                    arguments.get("language"),
                    arguments.get("code"),
                    arguments.get("os") or "linux",
                )
            if name == "sandbox_shell":
                return sandbox.shell(context, arguments.get("command"))
            if name == "sandbox_write_file":
                return sandbox.write_file(
                    context, arguments.get("path"), arguments.get("content")
                )
            if name == "sandbox_share_file":
                return sandbox.share_file(context, arguments.get("path"))
            if name == "sandbox_put_attachment":
                return sandbox.put_attachment(
                    context, arguments.get("attachment"), arguments.get("path")
                )
            if name == "delegate":
                return sandbox.delegate(context, arguments.get("task"))
    except Exception as e:  # noqa: BLE001 — the model reads why
        return {"error": f"{name} failed: {e}{_api_says(e)}"}
    return {"error": f"{name} is not available here"}


def shape_search(found):
    """A search answer, from our server or a browser we don't trust, cut
    to what a model needs: up to SEARCH_LIMIT results of string url,
    title & a snippet of SNIPPET_CHARS."""
    if not isinstance(found, dict):
        return {"error": "no result"}
    if found.get("error") or found.get("success") is False:
        return {"error": str(found.get("error") or "search failed")[:500]}
    results = []
    for item in found.get("results") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        if not url.startswith(("http://", "https://")):
            continue
        results.append(
            {
                "url": url[:2000],
                "title": str(item.get("title") or "")[:300],
                "snippet": str(item.get("description") or "")[:SNIPPET_CHARS],
            }
        )
        if len(results) == SEARCH_LIMIT:
            break
    shaped = {"results": results}
    if isinstance(found.get("served_by"), str):
        shaped["served_by"] = found["served_by"][:40]
    return shaped


def _api_says(error):
    """What an HTTP API said with its error (unsandbox explains a 400 in
    its body), cut short; "" when there is no body."""
    response = getattr(error, "response", None)
    text = getattr(response, "text", "") or ""
    try:
        import json

        body = json.loads(text)
        text = body.get("error") or body.get("message") or text
    except (ValueError, AttributeError):
        pass
    text = str(text).strip()
    return f" ({text[:300]})" if text else ""


GUIDANCE = (
    "Today is {today}. You can call these tools: {names}. Use them rather "
    "than imagine their results, and never say code ran or passed unless a "
    "tool result shows it. A tool not in this list is not available here."
)


def guidance(context):
    """The system message a reply that may call tools starts with, or None
    when it is offered none."""
    import time

    names = list(offered(context))
    if not names:
        return None
    text = GUIDANCE.format(today=time.strftime("%Y-%m-%d"), names=", ".join(names))
    return {"role": "system", "content": text}


def is_guidance(message):
    """True for the note `guidance` makes, so a server refusing tools gets
    the ask without it (a model must not be told of tools it lacks)."""
    return (
        isinstance(message, dict)
        and message.get("role") == "system"
        and str(message.get("content", "")).startswith("Today is ")
        and "You can call these tools:" in str(message.get("content", ""))
    )


def named_tool(context, text):
    """The tool a message asks for by name ("use the delegate tool", "call
    run_code", "delegate: ..."), when it is offered, else None. chat_gpt
    then forces that call on the reply's first ask (tool_choice): a model
    asked by name must call it, never write its result itself."""
    import re

    if not isinstance(text, str):
        return None
    lowered = text.strip().lower()
    for name in offered(context):
        spoken = re.escape(name).replace("_", "[_ ]")
        if (
            re.search(rf"\b(use|call|run)\s+(the\s+)?{spoken}\b", lowered)
            or re.search(rf"\b{spoken}\s+tool\b", lowered)
            or lowered.startswith(f"{name}:")
        ):
            return name
    return None
