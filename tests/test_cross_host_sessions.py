"""Keep desktop state local when a user continues its work from the CLI."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from src import Command, ExecutionResult, create_agent, SessionStore
from src.cli import handle_slash_command, select_session
from src.desktop_service import DesktopService
from src.session import InvalidSessionError, StaleSessionError
from tests.stream_fixtures import Wire


class ClientHandoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "命令行 profile"
        self.work = self.root / "workspace"
        self.work.mkdir()
        self.enterContext(patch.dict(os.environ, THINKFLOW_HOME=str(self.home)))
        self.enterContext(patch("src.cli.renderer.console.print"))
        self.replies = []
        self.sent = []

        def respond(req):
            self.sent.append(json.loads(req.content))
            return httpx.Response(200, stream=Wire([self.replies.pop(0)]))

        original = httpx.AsyncClient
        self.enterContext(patch.object(httpx, "AsyncClient", new=lambda **opts:
            original(**opts, transport=httpx.MockTransport(respond), trust_env=False)))
        self.config = {"provider": "openai", "model": "fixture", "base_url": "https://local.invalid"}

    async def desktop(self, session=None):
        app = DesktopService()
        self.addAsyncCleanup(app.close)
        await app.dispatch("initialize", {"data_dir": str(self.root / "desktop"), "config": self.config})
        await app.dispatch("open_workspace", {"cwd": str(self.work), "session_id": session})
        return app

    def cli(self, *, session=None, autosave=True, cwd=None):
        directory = str(cwd or self.work)
        store = SessionStore(str(session) if session else None, cwd=directory)
        agent = create_agent(self.config, "", cwd=directory, event_sink=lambda _: None,
                             session_store=store if autosave else None)
        self.addAsyncCleanup(agent.close)
        return agent, store

    async def test_existing_session_option_keeps_desktop_queue_and_receipts_on_original_branch(self):
        app = await self.desktop()
        self.replies.extend(['<tf-append id="1" path="ledger">A</tf-append><tf-read id="2" path="ledger"/>',
                             "Desktop done."])
        await app.dispatch("submit_input", {"session_id": app.session_id, "command_id": "first", "prompt": "Start."})
        await app.task
        await app.dispatch("pause_queue")
        await app.dispatch("submit_input", {"session_id": app.session_id, "command_id": "later", "prompt": "Later."})
        source = app.store.path
        before = {p: p.read_bytes() for p in source.parent.iterdir() if p.is_file()}
        a, store = self.cli(session=source)
        select_session(a, source, store, replay=False)
        self.assertNotEqual(store.path, source)
        self.assertTrue(store.path.is_relative_to(self.home))
        self.assertNotEqual(a.session_id, app.agent.session_id)
        self.assertEqual(a.conversation.original_text("request:1"), "Start.")
        self.assertIn("A", a.context.recall("receipt:2:stdout"))
        self.assertEqual(a.outputs.root, store.output_dir)
        self.replies.append('<tf-append id="1" path="ledger">A</tf-append><tf-append id="3" path="ledger">B</tf-append>Continued.')
        await a.run("Continue.")
        self.assertEqual(a.last_answer, "Continued.")
        self.assertEqual((self.work / "ledger").read_bytes(), b"AB")
        self.assertNotIn("Later.", json.dumps(self.sent[-1]))
        self.assertNotIn("desktop", store.load())
        self.assertEqual([r["id"] for r in store.load()["context"]["records"]], ["1", "2", "3"])
        self.assertEqual(before, {p: p.read_bytes() for p in source.parent.iterdir() if p.is_file()})
        self.assertEqual(app.store.load()["desktop"]["input_commands"][-1]["status"], "queued")
        self.assertIn(store.path, SessionStore(cwd=str(self.work)).discover())

    async def test_no_autosave_reads_only_and_active_or_unconfirmed_work_stays_on_desktop(self):
        app = await self.desktop()
        a, store = self.cli(autosave=False)
        select_session(a, app.store.path, store, replay=False)
        self.assertFalse(store.exists())
        self.assertFalse(self.home.exists())
        prior = a.session_id
        app.status = "running"
        app._save()
        with self.assertRaisesRegex(InvalidSessionError, "桌面"):
            select_session(a, app.store.path, store, replay=False)
        app.status = "idle"
        app._save()
        app._journal({"type": "tool_started", "channel": "ui", "tool": "revert", "id": "pending"})
        with self.assertRaisesRegex(InvalidSessionError, "桌面"):
            select_session(a, app.store.path, store, replay=False)
        self.assertEqual(a.session_id, prior)
        self.assertFalse(self.home.exists())

    async def test_other_workspace_does_not_inherit_paths_or_file_authority(self):
        app = await self.desktop()
        other = self.root / "other"
        other.mkdir()
        a, store = self.cli(cwd=other)
        original = a.to_snapshot()
        with self.assertRaisesRegex(InvalidSessionError, "工作区"):
            select_session(a, app.store.path, store, replay=False)
        self.assertEqual(a.to_snapshot(), original)
        self.assertFalse(store.exists())

    async def test_desktop_creates_a_standalone_cli_branch_without_copying_the_queue(self):
        app = await self.desktop()
        await app.dispatch("configure", {"api_key": "fixture-key-123"})
        initial = app.session_id
        self.replies.extend(['<tf-write id="1" path="report">part</tf-write><tf-read id="2" path="report"/>',
                             "Report ready."])
        await app.dispatch("run", {"prompt": "Write a report."})
        await app.task
        await app.dispatch("pause_queue")
        await app.dispatch("submit_input", {"session_id": initial, "command_id": "later", "prompt": "Do not send."})
        app.agent.messages[-1]["reasoning_content"] = "private reasoning"
        app.agent.messages[-1]["content"] += " fixture-key-123"
        with self.assertRaisesRegex(ValueError, "输入目标"):
            await app.dispatch("fork_cli_session", {"session_id": "a" * 32})
        result = await app.dispatch("fork_cli_session", {"session_id": initial})
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(app.session_id, initial)
        self.assertTrue(result["command"].startswith("/resume "))
        dest = Path(result["command"].split(maxsplit=1)[1])
        self.assertTrue(dest.is_relative_to(self.home))
        data = SessionStore(str(dest)).load()
        self.assertNotIn("desktop", data)
        raw = json.dumps(data)
        for text in ("private reasoning", "Do not send.", "fixture-key-123"):
            self.assertNotIn(text, raw)
        self.assertIn("private reasoning", app.agent.messages[-1]["reasoning_content"])
        self.assertNotEqual(data["session_id"], app.agent.session_id)
        self.assertNotEqual(app.agent.outputs.root, Path(data["outputs"]["root"]))
        a, store = self.cli()
        self.assertTrue(handle_slash_command(result["command"], a, store))
        self.assertEqual(store.path, dest)
        self.assertIn("part", a.context.recall("receipt:2:stdout"))
        self.replies.append('<tf-append id="3" path="report"> two</tf-append>Updated.')
        await a.run("Add part two.")
        self.assertEqual((self.work / "report").read_text(), "part two")
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(len(store.load()["context"]["records"]), 3)
        self.assertEqual(len(app.store.load()["context"]["records"]), 2)

    async def test_stale_desktop_title_edit_cannot_make_its_history_current(self):
        writer = await self.desktop()
        params = {"session_id": writer.session_id}
        second = await self.desktop(writer.session_id)
        self.replies.append("Persisted.")
        await writer.dispatch("submit_input", {**params, "command_id": "new", "prompt": "Persist."})
        await writer.task
        with self.assertRaises(StaleSessionError):
            await second.dispatch("update_session", {**params, "title": "Stale"})
        state = await second.dispatch("resume_session", params)
        self.assertEqual(state["messages"][-1]["content"], "Persisted.")
        await second.dispatch("update_session", {**params, "title": "Accepted"})
        self.replies.append("New reply.")
        await second.dispatch("run", {"prompt": "New."})
        await second.task
        saved = second.store.load()["desktop"]
        self.assertEqual(saved["title"], "Accepted")
        self.assertEqual([m["content"] for m in saved["transcript"]], ["Persist.", "Persisted.", "New.", "New reply."])
        # Closing the older idle reader must not undo another instance's work.
        await writer.close()
        self.assertEqual(second.store.load()["desktop"], saved)

    async def test_stop_before_worker_starts_cannot_leave_a_running_session(self):
        for action in ("cancel", "close"):
            with self.subTest(action=action):
                app = await self.desktop()
                events = []
                app.emit = events.append
                await app.dispatch("run", {"prompt": "Cancelled before sending."})
                if action == "cancel":
                    await app.dispatch("cancel")
                else:
                    await app.close()
                self.assertEqual(self.sent, [])
                self.assertTrue(app.task.done())
                self.assertEqual(app.status, "cancelled")
                self.assertEqual(app.store.load()["desktop"]["status"], "cancelled")
                self.assertEqual([e["status"] for e in events if e["type"] == "run_finished"], ["cancelled"])
                cli, destination = self.cli()
                select_session(cli, app.store.path, destination, replay=False)
                self.assertEqual(cli.conversation.requests, [])

    async def test_stop_before_queue_admission_preserves_the_unsent_input(self):
        app = await self.desktop()
        command = {"session_id": app.session_id, "command_id": "first", "prompt": "Run only once."}
        await app.dispatch("submit_input", command)
        await app.dispatch("cancel")
        self.assertEqual(self.sent, [])
        self.assertTrue(app.queue_paused)
        self.assertEqual((await app.dispatch("submit_input", command))["receipt"]["status"], "queued")
        self.replies.append("Once.")
        await app.dispatch("resume_queue")
        await app.task
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(app.store.load()["desktop"]["input_commands"][0]["status"], "completed")

    async def test_incremental_receipts_follow_changes_compaction_and_key_rotation(self):
        app = await self.desktop()
        agent = app.agent
        for i in range(4):
            agent.context.record(Command(str(i), "write", path="file", content="x" * 2000),
                                 ExecutionResult(True, "write", bytes_written=2000))
        app._save()
        for record in agent.context.records:
            record.injected = 1
        agent.context.records[-1].read_note = "fixture marker"
        app._save(incremental=True)
        self.assertEqual(app.store.load()["context"]["records"][-1]["read_note"], "fixture marker")
        await app.dispatch("configure", {"api_key": "fixture marker"})
        app.agent.context.compact_history(keep_records=2, payload_budget=100)
        app._save(incremental=True)
        restored = SessionStore(str(app.store.path)).load()["context"]["records"]
        self.assertEqual([r["evidence_ref"] for r in restored], ["receipt:3", "receipt:4"])
        self.assertTrue(all(r["payload_clipped"] and r["injected"] for r in restored))
        self.assertEqual(restored[-1]["read_note"], "[REDACTED]")
        self.assertEqual(restored, app._clean(app.agent.context.to_dict()["records"]))
        await app.dispatch("new_session")
        app.agent.context.record(Command("1", "read", path="different"), ExecutionResult(True, "read"))
        app._save(incremental=True)
        self.assertEqual(app.store.load()["context"]["records"][0]["path"], "different")
