#!/usr/bin/env python3
"""Mnemo: a single-writer memory agent for coding tools, served over MCP (stdio).

Coding agents (Claude Code, Cursor, Codex, Gemini CLI, ...) never edit the
knowledge base files themselves. They call this server's tools, and this
server does every read and write of ~/kb.

Each tool launches its own copy of this process on demand, so nothing has to
stay running. Writes from all copies are serialized through one queue:

  1. validate the request (task exists, no secrets in the text)
  2. take an exclusive lock on ~/kb/.agent/lock
  3. append the request to ~/kb/.agent/journal.jsonl (the queue)
  4. apply every request after the cursor, oldest first, then move the cursor
  5. release the lock

A request left unapplied by a crashed process is applied by the next writer.
Optional: if Langfuse keys are set, each request is also sent to Langfuse as one
trace (tool, agent, client, task, latency, errors). Off when no keys are set.

Standard library only; macOS and Linux (uses fcntl.flock).
"""
import base64
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
import uuid

VERSION = "0.2.0"
KB_DIR = os.path.realpath(os.path.expanduser(os.environ.get("MNEMO_KB_DIR", "~/kb")))
AGENT_DIR = os.path.join(KB_DIR, ".agent")
JOURNAL = os.path.join(AGENT_DIR, "journal.jsonl")
CURSOR = os.path.join(AGENT_DIR, "cursor")
LOCK = os.path.join(AGENT_DIR, "lock")

TASK_ID = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*$")
SECRET_PATTERNS = [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "a private key"),
    (r"\bAKIA[0-9A-Z]{16}\b", "an AWS access key"),
    (r"\bgh[pousr]_[A-Za-z0-9]{30,}\b", "a GitHub token"),
    (r"\bgithub_pat_[A-Za-z0-9_]{30,}\b", "a GitHub token"),
    (r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b", "an API key"),
    (r"\bxox[abpr]-[A-Za-z0-9-]{10,}\b", "a Slack token"),
    (r"\bAIza[0-9A-Za-z_-]{35}\b", "a Google API key"),
    (r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)\s*[:=]\s*[\"']?"
     r"(?=[^\s\"']*\d)(?=[^\s\"']*[A-Za-z])[^\s\"']{8,}", "a credential"),
    (r"(?i)\b[a-z]+://[^\s:/@]+:[^\s@/]+@", "a connection string with a password"),
]
STATUS_SECTIONS = ["Done", "In progress", "Next steps", "Blockers"]


class KBError(Exception):
    """A problem the calling agent should see and can fix."""


# ---------------------------------------------------------------- helpers

def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return "-".join(slug.split("-")[:6])[:50].strip("-") or "task"


def as_list(value):
    if value is None:
        return None
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    return [str(v).strip() for v in value if str(v).strip()]


def task_dir(task_id):
    if not isinstance(task_id, str) or not TASK_ID.match(task_id):
        raise KBError("task_id must look like 2026-12-14-short-name; call kb_find_task to get it")
    path = os.path.join(KB_DIR, task_id)
    if not os.path.isdir(path):
        raise KBError("no task %r; call kb_find_task or kb_start_task" % task_id)
    return path


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def write_atomic(path, text):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def flatten(value):
    if isinstance(value, dict):
        return "\n".join(flatten(v) for v in value.values())
    if isinstance(value, list):
        return "\n".join(flatten(v) for v in value)
    return str(value)


def check_secrets(args):
    text = flatten(args)
    for pattern, label in SECRET_PATTERNS:
        if re.search(pattern, text):
            raise KBError("refused: the text looks like it contains %s. Never store secrets in the "
                          "knowledge base; say where the secret lives instead." % label)


@contextlib.contextmanager
def locked(exclusive):
    os.makedirs(AGENT_DIR, exist_ok=True)
    with open(LOCK, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ------------------------------------------------------- markdown formats

def meta(text, key):
    m = re.search(r"^%s:\s*(.*)$" % re.escape(key), text, re.M)
    return m.group(1).strip() if m else ""


def parse_status(text):
    status = {"State": meta(text, "State") or "active", "Branch": meta(text, "Branch"),
              "sections": {name: [] for name in STATUS_SECTIONS}}
    current = None
    for line in text.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            status["sections"].setdefault(current, [])
        elif current and line.strip():
            item = re.sub(r"^\s*(?:[-*]|\d+\.)\s+", "", line).strip()
            if item.lower() != "none":
                status["sections"][current].append(item)
    return status


def render_status(title, status, agent):
    out = ["# Status: %s" % title, "",
           "State: %s" % status["State"],
           "Updated: %s by %s" % (now(), agent),
           "Branch: %s" % (status["Branch"] or "-"), ""]
    for name in STATUS_SECTIONS:
        items = status["sections"].get(name) or ["none"]
        out.append("## " + name)
        out.append("")
        for i, item in enumerate(items, 1):
            numbered = name == "Next steps" and item != "none"
            out.append(("%d. %s" % (i, item)) if numbered else "- " + item)
        out.append("")
    return "\n".join(out)


def task_title(path):
    m = re.search(r"^# Task:\s*(.+)$", read(os.path.join(path, "task.md")), re.M)
    return m.group(1).strip() if m else os.path.basename(path)


def task_summary(task_id):
    path = os.path.join(KB_DIR, task_id)
    task, status = read(os.path.join(path, "task.md")), read(os.path.join(path, "status.md"))
    return {"task_id": task_id, "title": task_title(path), "state": meta(status, "State") or "active",
            "repo": meta(task, "Repo"), "updated": meta(status, "Updated")}


def all_task_ids():
    if not os.path.isdir(KB_DIR):
        return []
    return sorted((d for d in os.listdir(KB_DIR)
                   if TASK_ID.match(d) and os.path.isdir(os.path.join(KB_DIR, d))), reverse=True)


# ------------------------------------------------- write operations (queued)

def apply_start_task(a):
    base = "%s-%s" % (dt.date.today().isoformat(), slugify(a["title"]))
    task_id, n = base, 2
    while os.path.exists(os.path.join(KB_DIR, task_id)):
        task_id, n = "%s-%d" % (base, n), n + 1
    path = os.path.join(KB_DIR, task_id)
    os.makedirs(path)
    lines = ["# Task: %s" % a["title"], "",
             "Created: %s by %s" % (now(), a["agent"]),
             "Repo: %s" % (a.get("repo") or "none"),
             "Paths: %s" % (", ".join(as_list(a.get("paths")) or []) or "-"), "",
             "## Goal", "", a["goal"].strip(), ""]
    for heading, key in (("In scope", "scope_in"), ("Out of scope", "scope_out"), ("Done when", "done_when")):
        items = as_list(a.get(key))
        if items:
            lines += ["## " + heading, ""] + ["- " + i for i in items] + [""]
    write_atomic(os.path.join(path, "task.md"), "\n".join(lines))
    status = parse_status("")
    status["sections"]["Next steps"] = as_list(a.get("next_steps")) or []
    write_atomic(os.path.join(path, "status.md"), render_status(a["title"], status, a["agent"]))
    write_atomic(os.path.join(path, "decisions.md"),
                 "# Decisions\n\nNewest last. Each entry says what was decided and why.\n")
    write_atomic(os.path.join(path, "log.md"), "# Log\n\nAppend only, newest last.\n")
    append_log(path, a["agent"], "Started task: " + a["title"], [], [], "")
    return {"task_id": task_id, "path": path}


def append_log(path, agent, did, files, commands, result):
    entry = ["", "## %s %s" % (now(), agent), "", "- Did: " + did]
    if files:
        entry.append("- Files: " + ", ".join(files))
    if commands:
        entry.append("- Commands: " + "; ".join(commands))
    if result:
        entry.append("- Result: " + result)
    with open(os.path.join(path, "log.md"), "a", encoding="utf-8") as f:
        f.write("\n".join(entry) + "\n")


def apply_checkpoint(a):
    path = task_dir(a["task_id"])
    status = parse_status(read(os.path.join(path, "status.md")))
    if a.get("state"):
        status["State"] = a["state"]
    if a.get("branch"):
        status["Branch"] = a["branch"]
    done = as_list(a.get("done")) or []
    status["sections"]["Done"] = status["sections"].get("Done", []) + done
    for key, name in (("in_progress", "In progress"), ("next_steps", "Next steps"), ("blockers", "Blockers")):
        if a.get(key) is not None:
            status["sections"][name] = as_list(a[key])
    write_atomic(os.path.join(path, "status.md"), render_status(task_title(path), status, a["agent"]))
    append_log(path, a["agent"], a["did"], as_list(a.get("files")), as_list(a.get("commands")),
               a.get("result", ""))
    return {"task_id": a["task_id"], "state": status["State"]}


def apply_add_decision(a):
    path = task_dir(a["task_id"])
    entry = "\n## %s %s\n\n- Decided: %s\n- Why: %s\n- By: %s\n" % (
        dt.date.today().isoformat(), a["decision"][:80], a["decision"], a["why"], a["agent"])
    with open(os.path.join(path, "decisions.md"), "a", encoding="utf-8") as f:
        f.write(entry)
    return {"task_id": a["task_id"], "recorded": a["decision"]}


APPLY = {"start_task": apply_start_task, "checkpoint": apply_checkpoint,
         "add_decision": apply_add_decision}


def drain():
    """Apply every queued request after the cursor, in order. Caller holds the lock."""
    results = {}
    offset = int(read(CURSOR) or 0)
    with open(JOURNAL, "rb") as f:
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):
                break  # partial line from a crashed writer: leave it
            offset += len(raw)
            try:
                req = json.loads(raw)
                results[req["id"]] = APPLY[req["op"]](req["args"])
            except Exception as exc:  # one bad request must not block the queue
                print("mnemo: skipped queued request: %s" % exc, file=sys.stderr)
            write_atomic(CURSOR, str(offset))
    return results


def submit(op, args):
    check_secrets(args)
    if op != "start_task":
        task_dir(args.get("task_id"))
    req_id = "%d-%s" % (os.getpid(), dt.datetime.now().strftime("%H%M%S%f"))
    with locked(exclusive=True):
        with open(JOURNAL, "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": req_id, "ts": now(), "op": op, "args": args}) + "\n")
        results = drain()
    if req_id not in results:
        raise KBError("the request was queued but could not be applied; see the server log")
    return results[req_id]


# ------------------------------------------------------ read operations

def find_tasks(query="", repo="", state="active", limit=5):
    words = set(re.findall(r"[a-z0-9]{2,}", (query or "").lower()))
    repo = (repo or "").rstrip("/")
    hits = []
    for tid in all_task_ids():
        info = task_summary(tid)
        if state != "all" and info["state"] != state:
            continue
        score = 0
        if repo and info["repo"] not in ("", "none"):
            task_repo = info["repo"].rstrip("/")
            if task_repo == repo or os.path.basename(task_repo) == os.path.basename(repo):
                score += 10
        if words:
            text = (tid + " " + read(os.path.join(KB_DIR, tid, "task.md"))).lower()
            score += sum(1 for w in words if w in text)
        if score or (not words and not repo):
            hits.append((score, info))
    hits.sort(key=lambda h: (-h[0], h[1]["task_id"]), reverse=False)
    return [dict(info, score=score) for score, info in hits[:limit]]


def get_context(task_id, log_entries=10):
    path = task_dir(task_id)
    log = read(os.path.join(path, "log.md"))
    parts = re.split(r"(?m)^(?=## )", log)
    recent = "".join(parts[-int(log_entries):]) if len(parts) > 1 else "(no entries)"
    return "\n".join([
        "Task folder: " + path, "",
        read(os.path.join(path, "task.md")).strip(), "",
        read(os.path.join(path, "status.md")).strip(), "",
        read(os.path.join(path, "decisions.md")).strip(), "",
        "# Recent log (last %d entries)" % int(log_entries), "", recent.strip()])


# ------------------------------------------------------------- MCP tools

AGENT = {"type": "string", "description": "Who is writing, e.g. claude-code, cursor, codex, gemini-cli"}
LIST = {"type": "array", "items": {"type": "string"}}
TOOLS = [
    {"name": "kb_find_task",
     "description": "Call this first on every task. Finds existing knowledge base tasks by repo path "
                    "and/or keywords. If one matches, call kb_get_context next; if none, kb_start_task.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Keywords from the user's request"},
         "repo": {"type": "string", "description": "Absolute path of the repo you are working in"},
         "state": {"type": "string", "enum": ["active", "blocked", "done", "all"], "default": "active"}}}},
    {"name": "kb_get_context",
     "description": "Returns a task's goal, current status, decisions and recent log. Read it fully "
                    "before doing any work, then continue from its next steps.",
     "inputSchema": {"type": "object", "required": ["task_id"], "properties": {
         "task_id": {"type": "string"},
         "log_entries": {"type": "integer", "default": 10}}}},
    {"name": "kb_start_task",
     "description": "Creates a new task in the knowledge base. Only after kb_find_task found nothing.",
     "inputSchema": {"type": "object", "required": ["title", "goal", "agent"], "properties": {
         "title": {"type": "string", "description": "Short task name"},
         "goal": {"type": "string", "description": "The goal in the user's own words"},
         "repo": {"type": "string"}, "paths": LIST, "scope_in": LIST, "scope_out": LIST,
         "done_when": LIST, "next_steps": LIST, "agent": AGENT}}},
    {"name": "kb_checkpoint",
     "description": "Records progress at every meaningful point (code changed, step finished, about "
                    "to stop): appends a log entry and updates status. Write for an agent with none "
                    "of your chat history. Lists you pass replace the old ones, except done, which "
                    "is added to.",
     "inputSchema": {"type": "object", "required": ["task_id", "agent", "did"], "properties": {
         "task_id": {"type": "string"}, "agent": AGENT,
         "did": {"type": "string", "description": "What changed since the last checkpoint"},
         "files": LIST, "commands": LIST, "result": {"type": "string"},
         "done": LIST, "in_progress": LIST,
         "next_steps": {"type": "array", "items": {"type": "string"},
                        "description": "Ordered, concrete next actions with paths and commands"},
         "blockers": LIST, "branch": {"type": "string"},
         "state": {"type": "string", "enum": ["active", "blocked", "done"]}}}},
    {"name": "kb_add_decision",
     "description": "Records a decision and why, so later agents don't undo or re-debate it.",
     "inputSchema": {"type": "object", "required": ["task_id", "decision", "why", "agent"], "properties": {
         "task_id": {"type": "string"}, "decision": {"type": "string"},
         "why": {"type": "string", "description": "The reason, including what was ruled out"},
         "agent": AGENT}}},
    {"name": "kb_list_tasks",
     "description": "Lists knowledge base tasks, newest first.",
     "inputSchema": {"type": "object", "properties": {
         "state": {"type": "string", "enum": ["active", "blocked", "done", "all"], "default": "all"}}}},
]


def need(args, *keys):
    missing = [k for k in keys if not str(args.get(k) or "").strip()]
    if missing:
        raise KBError("missing required argument(s): " + ", ".join(missing))


def call_tool(name, args):
    if name == "kb_find_task":
        with locked(exclusive=False):
            return find_tasks(args.get("query", ""), args.get("repo", ""), args.get("state", "active"))
    if name == "kb_get_context":
        need(args, "task_id")
        with locked(exclusive=False):
            return get_context(args["task_id"], args.get("log_entries", 10))
    if name == "kb_list_tasks":
        with locked(exclusive=False):
            return find_tasks(state=args.get("state", "all"), limit=200)
    if name == "kb_start_task":
        need(args, "title", "goal", "agent")
        return submit("start_task", args)
    if name == "kb_checkpoint":
        need(args, "task_id", "agent", "did")
        return submit("checkpoint", args)
    if name == "kb_add_decision":
        need(args, "task_id", "decision", "why", "agent")
        return submit("add_decision", args)
    raise KBError("unknown tool: " + name)



# ------------------------------------------- optional Langfuse request logging

WRITE_TOOLS = {"kb_start_task", "kb_checkpoint", "kb_add_decision"}


def langfuse_config():
    """Keys from ~/.config/mnemo/langfuse.env, overridden by environment variables.

    A file is supported because editors like Cursor and VS Code start MCP servers
    without your shell's environment.
    """
    path = os.environ.get("MNEMO_LANGFUSE_ENV_FILE") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "mnemo", "langfuse.env")
    cfg = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    cfg[key.strip()] = value.strip().strip("\"'")
    for key in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_HOST",
                "LANGFUSE_BASE_URL", "MNEMO_TRACE_CONTENT"):
        if os.environ.get(key):
            cfg[key] = os.environ[key]
    return cfg


def otel_value(value):
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [otel_value(v) for v in value]}}
    return {"stringValue": str(value)}


def otel_attrs(attrs):
    return [{"key": k, "value": otel_value(v)} for k, v in attrs.items() if v is not None]


class Tracer:
    """Sends one OpenTelemetry span per request to Langfuse's OTLP endpoint.

    Disabled unless both LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set.
    Sends after the reply is written, with a short timeout, and never raises.
    """

    def __init__(self, cfg=None):
        cfg = langfuse_config() if cfg is None else cfg
        self.public, self.secret = cfg.get("LANGFUSE_PUBLIC_KEY"), cfg.get("LANGFUSE_SECRET_KEY")
        host = cfg.get("LANGFUSE_HOST") or cfg.get("LANGFUSE_BASE_URL") or "https://cloud.langfuse.com"
        self.url = host.rstrip("/") + "/api/public/otel/v1/traces"
        self.content = cfg.get("MNEMO_TRACE_CONTENT", "1") != "0"
        self.enabled = bool(self.public and self.secret)
        self.client = "unknown"
        self.spans = []

    def _span(self, name, start, end, attrs, error=None):
        self.spans.append({
            "traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16], "name": name, "kind": 1,
            "startTimeUnixNano": str(int(start * 1e9)), "endTimeUnixNano": str(int(end * 1e9)),
            "attributes": otel_attrs(attrs),
            "status": {"code": 2, "message": error} if error else {"code": 1}})

    def request(self, tool, args, output, error, start, end):
        """One trace per tool call: who sent it, what it did, how long it took."""
        if not self.enabled:
            return
        attrs = {
            "langfuse.trace.name": "mnemo." + str(tool),
            "langfuse.observation.type": "tool",
            "langfuse.user.id": args.get("agent") or self.client,
            "langfuse.session.id": args.get("task_id"),
            "langfuse.trace.tags": ["mnemo", "write" if tool in WRITE_TOOLS else "read"],
            "langfuse.observation.metadata.client": self.client,
            "langfuse.observation.metadata.latency_ms": "%.1f" % ((end - start) * 1000),
            "langfuse.observation.level": "ERROR" if error else "DEFAULT",
            "langfuse.observation.status_message": error,
        }
        if self.content and not error:  # a refused request may hold the secret it was refused for
            attrs["langfuse.observation.input"] = json.dumps(args)
            attrs["langfuse.observation.output"] = output if isinstance(output, str) else json.dumps(output)
        self._span(str(tool), start, end, attrs, error)

    def generation(self, name, model, start, end, input_tokens, output_tokens, cost=None,
                   prompt=None, completion=None):
        """For a model call Mnemo itself makes. Mnemo makes none today; this is for opt-in features."""
        if not self.enabled:
            return
        attrs = {
            "langfuse.trace.name": "mnemo." + name,
            "langfuse.observation.type": "generation",
            "langfuse.observation.model.name": model,
            "langfuse.observation.usage_details": json.dumps(
                {"input": input_tokens, "output": output_tokens, "total": input_tokens + output_tokens}),
            "langfuse.observation.cost_details": json.dumps({"total": cost}) if cost is not None else None,
        }
        if self.content:
            attrs["langfuse.observation.input"] = json.dumps(prompt) if prompt is not None else None
            attrs["langfuse.observation.output"] = json.dumps(completion) if completion is not None else None
        self._span(name, start, end, attrs)

    def flush(self):
        if not self.spans:
            return
        spans, self.spans = self.spans, []
        body = {"resourceSpans": [{
            "resource": {"attributes": otel_attrs({"service.name": "mnemo", "service.version": VERSION})},
            "scopeSpans": [{"scope": {"name": "mnemo", "version": VERSION}, "spans": spans}]}]}
        auth = base64.b64encode(("%s:%s" % (self.public, self.secret)).encode()).decode()
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST", headers={
            "Content-Type": "application/json", "Authorization": "Basic " + auth,
            "x-langfuse-ingestion-version": "4"})
        try:
            urllib.request.urlopen(req, timeout=3).read()
        except Exception as exc:  # logging must never break the knowledge base
            print("mnemo: could not send trace to Langfuse: %s" % exc, file=sys.stderr)


TRACER = Tracer()

INSTRUCTIONS = ("This server is the only way to read and write the shared knowledge base at %s. "
                "Never edit those files directly. Start every task with kb_find_task, then "
                "kb_get_context or kb_start_task; call kb_checkpoint at every meaningful point. "
                "Never include secrets, tokens or customer data." % KB_DIR)


def handle(msg):
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        info = params.get("clientInfo") or {}
        TRACER.client = ("%s %s" % (info.get("name", ""), info.get("version", ""))).strip() or "unknown"
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mnemo", "version": VERSION},
                "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        start = time.time()
        try:
            result = call_tool(name, args)
        except KBError as exc:
            TRACER.request(name, args, None, str(exc), start, time.time())
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        TRACER.request(name, args, result, None, start, time.time())
        text = result if isinstance(result, str) else json.dumps(result, indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": False}
    raise LookupError(method)


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            if "id" not in msg:
                continue  # a notification, e.g. notifications/initialized
            try:
                reply = {"jsonrpc": "2.0", "id": msg["id"], "result": handle(msg)}
            except LookupError:
                reply = {"jsonrpc": "2.0", "id": msg["id"],
                         "error": {"code": -32601, "message": "method not found"}}
            except Exception as exc:
                reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(exc)}}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()
        TRACER.flush()  # after the reply, so logging never slows the agent down


if __name__ == "__main__":
    main()
