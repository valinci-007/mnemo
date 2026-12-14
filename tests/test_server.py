#!/usr/bin/env python3
"""Tests for the mnemo MCP server: protocol, tools, secret guard and the write queue.

Run: python3 tests/test_server.py
"""
import base64
import http.server
import importlib.util
import json
import os
import threading
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server", "mnemo_server.py")


def slurp(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


class Client:
    """Talks MCP over stdio to one server process, as a coding tool would."""

    def __init__(self, kb_dir, client_name="test", **extra_env):
        # Hermetic: no Langfuse keys from the developer's own environment or config file.
        env = {k: v for k, v in os.environ.items() if not k.startswith("LANGFUSE_")}
        env.update(MNEMO_KB_DIR=kb_dir, MNEMO_LANGFUSE_ENV_FILE=os.devnull, **extra_env)
        self.proc = subprocess.Popen([sys.executable, SERVER], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, env=env, text=True)
        self.next_id = 0
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": client_name, "version": "1.0"}})
        self.notify("notifications/initialized")

    def notify(self, method):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params=None):
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        reply = json.loads(self.proc.stdout.readline())
        assert reply["id"] == self.next_id
        return reply

    def call(self, tool, **args):
        result = self.request("tools/call", {"name": tool, "arguments": args})["result"]
        text = result["content"][0]["text"]
        if result["isError"]:
            raise RuntimeError(text)
        try:
            return json.loads(text)
        except ValueError:
            return text

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=5)
        self.proc.stdout.close()


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.kb = tempfile.mkdtemp()
        self.client = Client(self.kb)

    def tearDown(self):
        self.client.close()
        shutil.rmtree(self.kb)

    def start(self, title="Fix login bug", repo="/work/app"):
        return self.client.call("kb_start_task", title=title, goal="Users are logged out after 5 minutes",
                                repo=repo, agent="claude-code",
                                next_steps=["Reproduce with tests/test_session.py"])["task_id"]

    def test_protocol(self):
        tools = self.client.request("tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in tools},
                         {"kb_find_task", "kb_get_context", "kb_start_task", "kb_checkpoint",
                          "kb_add_decision", "kb_list_tasks"})
        self.assertEqual(self.client.request("bogus/method")["error"]["code"], -32601)

    def test_second_agent_picks_up_the_task(self):
        task_id = self.start()
        self.assertRegex(task_id, r"^\d{4}-\d{2}-\d{2}-fix-login-bug$")
        # Another agent arrives in the same repo and finds the task.
        cursor = Client(self.kb)
        try:
            found = cursor.call("kb_find_task", repo="/work/app/", query="session logout")
            self.assertEqual(found[0]["task_id"], task_id)
            cursor.call("kb_checkpoint", task_id=task_id, agent="cursor", did="Found the TTL bug",
                        files=["src/session.py"], commands=["pytest tests/test_session.py"],
                        result="1 failing test reproduces it", done=["Reproduced the bug"],
                        next_steps=["Set TTL from config in src/session.py:42"], branch="fix/ttl")
            cursor.call("kb_add_decision", task_id=task_id, agent="cursor",
                        decision="Read TTL from config", why="Hard-coded value caused the bug")
        finally:
            cursor.close()
        context = self.client.call("kb_get_context", task_id=task_id)
        for expected in ("Users are logged out after 5 minutes", "Reproduced the bug",
                         "1. Set TTL from config in src/session.py:42", "Branch: fix/ttl",
                         "Read TTL from config", "Found the TTL bug", "by cursor"):
            self.assertIn(expected, context)

    def test_done_accumulates_and_lists_replace(self):
        task_id = self.start()
        self.client.call("kb_checkpoint", task_id=task_id, agent="codex", did="a", done=["step 1"],
                         next_steps=["x"])
        self.client.call("kb_checkpoint", task_id=task_id, agent="codex", did="b", done=["step 2"],
                         next_steps=["y"], state="done")
        status = slurp(self.kb, task_id, "status.md")
        self.assertIn("- step 1\n- step 2", status)
        self.assertIn("1. y", status)
        self.assertNotIn("1. x", status)
        self.assertIn("State: done", status)
        self.assertEqual(self.client.call("kb_find_task", repo="/work/app"), [])  # done tasks hidden
        self.assertEqual(len(self.client.call("kb_list_tasks", state="done")), 1)

    def test_refuses_secrets(self):
        task_id = self.start()
        for text in ("token ghp_" + "a" * 36, "password=hunter2abc9",
                     "db at postgres://app:s3cret@db.internal/prod"):
            with self.assertRaisesRegex(RuntimeError, "refused"):
                self.client.call("kb_checkpoint", task_id=task_id, agent="codex", did=text)
        journal = slurp(self.kb, ".agent", "journal.jsonl")
        self.assertNotIn("hunter2", journal)  # refused before it reaches the queue

    def test_rejects_bad_task_ids(self):
        for bad in ("../../etc", "2026-01-01-missing"):
            with self.assertRaises(RuntimeError):
                self.client.call("kb_get_context", task_id=bad)

    def test_concurrent_writers_lose_nothing(self):
        task_id = self.start()
        agents, per_agent = 6, 15
        clients = [Client(self.kb) for _ in range(agents)]

        def work(i):
            for n in range(per_agent):
                clients[i].call("kb_checkpoint", task_id=task_id, agent="agent-%d" % i,
                                did="entry %d-%d" % (i, n), done=["d %d-%d" % (i, n)])

        try:
            with ThreadPoolExecutor(agents) as pool:
                list(pool.map(work, range(agents)))
        finally:
            for c in clients:
                c.close()
        log = slurp(self.kb, task_id, "log.md")
        status = slurp(self.kb, task_id, "status.md")
        for i in range(agents):
            for n in range(per_agent):
                self.assertIn("- Did: entry %d-%d\n" % (i, n), log)
                self.assertIn("- d %d-%d\n" % (i, n), status)  # no lost status updates
        journal = slurp(self.kb, ".agent", "journal.jsonl").splitlines()
        self.assertEqual(len(journal), 1 + agents * per_agent)
        cursor = int(slurp(self.kb, ".agent", "cursor"))
        self.assertEqual(cursor, os.path.getsize(os.path.join(self.kb, ".agent", "journal.jsonl")))

    def test_crashed_request_is_applied_by_next_writer(self):
        task_id = self.start()
        # Simulate a writer that queued a request and died before applying it.
        with open(os.path.join(self.kb, ".agent", "journal.jsonl"), "a") as f:
            f.write(json.dumps({"id": "dead-1", "ts": "", "op": "add_decision", "args": {
                "task_id": task_id, "decision": "Left by a crashed agent", "why": "test",
                "agent": "ghost"}}) + "\n")
        self.client.call("kb_checkpoint", task_id=task_id, agent="codex", did="next write")
        decisions = slurp(self.kb, task_id, "decisions.md")
        self.assertIn("Left by a crashed agent", decisions)


class FakeLangfuse(http.server.BaseHTTPRequestHandler):
    """Stands in for Langfuse's OTLP endpoint and records what it receives."""
    received = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        FakeLangfuse.received.append((self.path, {k.lower(): v for k, v in self.headers.items()}, json.loads(body)))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


def spans_of(received):
    spans = []
    for _, _, body in received:
        for rs in body["resourceSpans"]:
            for ss in rs["scopeSpans"]:
                for span in ss["spans"]:
                    attrs = {a["key"]: list(a["value"].values())[0] for a in span["attributes"]}
                    spans.append((span, attrs))
    return spans


class LangfuseLoggingTest(unittest.TestCase):
    def setUp(self):
        FakeLangfuse.received = []
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), FakeLangfuse)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.host = "http://127.0.0.1:%d" % self.httpd.server_port
        self.kb = tempfile.mkdtemp()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.kb)

    def test_off_without_keys(self):
        client = Client(self.kb, LANGFUSE_HOST=self.host)
        client.call("kb_list_tasks")
        client.close()
        self.assertEqual(FakeLangfuse.received, [])

    def test_traces_each_request(self):
        client = Client(self.kb, client_name="cursor", LANGFUSE_HOST=self.host,
                        LANGFUSE_PUBLIC_KEY="pk-lf-test", LANGFUSE_SECRET_KEY="sk-lf-test")
        try:
            task_id = client.call("kb_start_task", title="Add retries", goal="Retry failed uploads",
                                  agent="cursor")["task_id"]
            client.call("kb_get_context", task_id=task_id)
            with self.assertRaises(RuntimeError):
                client.call("kb_checkpoint", task_id=task_id, agent="cursor", did="password=hunter2abc9")
        finally:
            client.close()
        path, headers, _ = FakeLangfuse.received[0]
        self.assertEqual(path, "/api/public/otel/v1/traces")
        self.assertEqual(headers["authorization"],
                         "Basic " + base64.b64encode(b"pk-lf-test:sk-lf-test").decode())
        self.assertEqual(headers["x-langfuse-ingestion-version"], "4")
        spans = spans_of(FakeLangfuse.received)
        self.assertEqual([s["name"] for s, _ in spans], ["kb_start_task", "kb_get_context", "kb_checkpoint"])
        start, ctx, refused = [a for _, a in spans]
        self.assertEqual(start["langfuse.user.id"], "cursor")
        self.assertEqual(start["langfuse.observation.metadata.client"], "cursor 1.0")
        self.assertIn("Retry failed uploads", start["langfuse.observation.input"])
        self.assertEqual(ctx["langfuse.session.id"], task_id)
        float(ctx["langfuse.observation.metadata.latency_ms"])
        self.assertEqual(refused["langfuse.observation.level"], "ERROR")
        self.assertNotIn("hunter2", json.dumps(spans))  # a refused secret is never sent
        self.assertEqual(spans[2][0]["status"]["code"], 2)

    def test_metadata_only_mode(self):
        client = Client(self.kb, LANGFUSE_HOST=self.host, LANGFUSE_PUBLIC_KEY="pk",
                        LANGFUSE_SECRET_KEY="sk", MNEMO_TRACE_CONTENT="0")
        client.call("kb_list_tasks")
        client.close()
        (_, attrs), = spans_of(FakeLangfuse.received)
        self.assertNotIn("langfuse.observation.input", attrs)

    def test_keys_from_config_file_and_generation(self):
        env_file = os.path.join(self.kb, "langfuse.env")
        with open(env_file, "w") as f:
            f.write("# Langfuse\nLANGFUSE_PUBLIC_KEY=pk\nLANGFUSE_SECRET_KEY='sk'\nLANGFUSE_HOST=%s\n" % self.host)
        spec = importlib.util.spec_from_file_location("mnemo_server", SERVER)
        server = importlib.util.module_from_spec(spec)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("LANGFUSE_")}
        with mock.patch.dict(os.environ, dict(clean, MNEMO_LANGFUSE_ENV_FILE=env_file), clear=True):
            spec.loader.exec_module(server)
        self.assertTrue(server.TRACER.enabled)
        server.TRACER.generation("summarize_log", "some-model", 1.0, 2.5, 1200, 300, cost=0.0042)
        server.TRACER.flush()
        (span, attrs), = spans_of(FakeLangfuse.received)
        self.assertEqual(attrs["langfuse.observation.type"], "generation")
        self.assertEqual(attrs["langfuse.observation.model.name"], "some-model")
        self.assertEqual(json.loads(attrs["langfuse.observation.usage_details"])["total"], 1500)
        self.assertEqual(json.loads(attrs["langfuse.observation.cost_details"])["total"], 0.0042)


if __name__ == "__main__":
    unittest.main(verbosity=2)
