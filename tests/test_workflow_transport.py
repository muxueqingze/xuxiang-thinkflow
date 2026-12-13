"""Offline workflow probes for endpoint continuity and CLI output accounting."""
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bench.live_harness.run import result_for
from bench.workflows import compare, run


class WorkflowTransport(unittest.TestCase):
    def test_installed_cli_counts_only_current_tools_and_grades_the_visible_answer(self):
        from src.session import SessionStore
        with TemporaryDirectory() as directory:
            store = SessionStore(str(Path(directory)/"current.json"))
            store.save({
                "session_id":"sample",
                "messages":[{"role":"assistant", "content":[
                    {"type":"text", "text":'<tf-touch id="2" path="new" />10'}]}],
                "conversation":{"requests":[{"ref":"request:1","text":"first"},
                                            {"ref":"request:2","text":"second"}]},
                "context":{"records":[
                    {"tool":"edit", "status":"failed", "request_ref":"request:1"},
                    {"tool":"touch", "status":"success", "request_ref":"request:2"}]},
            }, history=False)
            sid, count, result = compare._installed_reply(store.path)
            self.assertEqual((sid, count, result["answer"]), ("sample", 2, "10"))
            self.assertEqual(result["tools"], ["touch"])
            self.assertEqual(result["tool_errors"], 0)
            rejected = store.load()
            rejected["messages"][-1]["_thinkflow_rejected"] = True
            store.save(rejected, history=False)
            self.assertEqual(compare._installed_reply(store.path)[2]["answer"], "")

    def test_restarting_workers_keeps_one_endpoint_and_distinct_meters(self):
        received = []

        class Local(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append(body["messages"])
                data = {"model": "fixture", "choices": [{
                    "index": 0, "delta": {"content": "OK", "reasoning_content": "fixture marker"},
                    "finish_reason": "stop"}], "usage": {"prompt_tokens": 15, "completion_tokens": 2}}
                output = ("data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(output)))
                self.end_headers()
                self.wfile.write(output)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Local))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        fixture = SimpleNamespace(STAGES=2, prepare=lambda work, number: f"Question {number}",
                                  grade=lambda work, number, answer: {"reply": answer == "OK"})
        endpoint = ("fixture", f"http://127.0.0.1:{server.server_port}/v1")
        with patch.dict(run.PROJECTS, probe=fixture), patch.dict(run.PROVIDERS, local=endpoint), \
                contextlib.redirect_stdout(io.StringIO()):
            run.workflow(root, "probe", ["local"] * 2, {"local": "fixture"}, run.ROOT, compact=False)
        self.assertEqual(len(received), 2)
        self.assertNotIn("fixture marker", json.dumps(received[0]))
        self.assertIn("fixture marker", json.dumps(received[1]))
        for n in ("1", "2"):
            stats = json.loads((root / n / "result.json").read_text(encoding="utf8"))
            self.assertTrue(stats["passed"] and stats["usage_complete"])
            self.assertEqual(stats["api_requests"], 1)

    def test_opencode_grades_all_text_of_last_step_including_unicode_separators(self):
        events = [{"type": "step_start"}, {"type": "text", "part": {"text": "progress"}},
                  {"type": "step_finish", "part": {"reason": "tool-calls"}}, {"type": "step_start"},
                  {"type": "text", "part": {"text": "answer\u2028one"}},
                  {"type": "text", "part": {"text": " and two"}},
                  {"type": "step_finish", "part": {"reason": "stop"}}]
        stream = "\n".join(json.dumps(e, ensure_ascii=False) for e in events).encode()
        result = result_for("opencode", stream)
        self.assertEqual(result["answer"], "answer\u2028one and two")
        self.assertEqual(result["reason"], "stop")
