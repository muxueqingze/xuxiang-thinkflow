"""Resume and replay at boundaries that outlive one response or one receipt window."""
import json
from unittest.mock import patch

from src import Command, ExecutionResult, SessionStore
from src.agent_loop import MAX_EXECUTED_IDS
from src.cli import handle_slash_command, select_session
from test_decision_checks import DecisionFixture
from test_stream_completion_regression import Stream, choice
from test_stream_state import plan, tag


class SessionBoundaryTests(DecisionFixture):
    async def test_resumed_failed_receipt_cannot_replace_a_new_parser_error(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                snapshots = []

                def checkpoint(event):
                    if event["type"] == "tool_completed":
                        snapshots.append(a.to_snapshot())

                a = await self.setup_agent(['<tf-write id="1" path="out">first</tf-write>'],
                                           ['<tf-read id="2" />'], ["Corrected."], on_event=checkpoint)
                failure = ExecutionResult(False, tool="write", status="unknown", error="commit not confirmed")
                with patch.object(a.executor, "execute", return_value=failure):
                    await a.run("Write once.")
                self.assertEqual(a.stopped_reason, "unconfirmed_side_effect")
                if restart:
                    a.load_snapshot(snapshots[0])
                await a.run("Check the file.")
                wire = json.dumps(self.bodies[2]["messages"], ensure_ascii=False)
                self.assertIn("THINKFLOW PARSER ERROR", wire)
                self.assertEqual(wire.count("commit not confirmed"), 1)
                self.assertEqual(a.last_answer, "Corrected.")
                self.assertEqual([r.status for r in a.context.records], ["unknown"])

    async def test_unsent_continuation_cannot_follow_new_steering(self):
        for first in ([tag("1", "update_plan", plan()) + "Starting."],
                      Stream(choice({"content": "Partial"}, "length"), "[DONE]")):
            a = await self.setup_agent(first, ["Cancelled."])
            incoming = iter([[{"prompt": "Cancel. Reply Cancelled."}]])

            async def steer():
                return next(incoming, [])

            a.steering_source = steer
            await a.run("Write the first version.")
            self.assertEqual(a.last_answer, "Cancelled.")
            self.assertNotIn("THINKFLOW CONTINUE", json.dumps(self.bodies[1]))
            self.assertNotIn("THINKFLOW CONTINUE", json.dumps(a.to_snapshot()["messages"]))

    async def test_steering_and_compaction_preserve_unsent_parser_feedback(self):
        from src.compaction import CompactionConfig

        for protocol in ("openai", "anthropic"):
            with self.subTest(protocol=protocol):
                a = await self.setup_agent(['<tf-read id="7" />'], ["Updated."], protocol=protocol)
                a.messages.extend([{"role": "user", "content": "Old task."},
                                   {"role": "assistant", "content": "Done."}])
                a.config.compaction = CompactionConfig(max_messages=4, keep_recent_messages=1, max_item_chars=32)
                pending = iter([[{"prompt": "Keep the output."}, {"prompt": "Also check the log."}]])

                async def steer():
                    return next(pending, [])

                a.steering_source = steer
                await a.run("Original request.")
                request = json.dumps(self.bodies[1]["messages"], ensure_ascii=False)
                self.assertIn("THINKFLOW COMPACTED CONTEXT", request)
                self.assertIn("Keep the output.", request)
                self.assertIn("THINKFLOW PARSER ERROR", request)
                self.assertIn("请使用完整 tf-* 标签", request)
                self.assertIsNone(a.conversation.pending_feedback_from)

    async def test_loading_a_different_task_during_a_run_is_rejected(self):
        a = await self.setup_agent(["Done."])
        original = a.session_id

        def accept():
            with self.assertRaisesRegex(RuntimeError, "running session"):
                a.load_snapshot({"session_id": "other"})

        await a.run("Keep me.", check_completion=accept)
        self.assertEqual(a.session_id, original)
        self.assertEqual(a.last_answer, "Done.")

    async def test_failed_resume_keeps_session_outputs_read_grants_and_next_save_together(self):
        a = await self.setup_agent(["First."], ["Second."])
        current = SessionStore(str(self.root / "current.json"))
        current.bind(a)
        ref = a.outputs.put_text("old output")
        await a.executor.execute(Command("r", "read", path="build.log"))
        await a.run("Original")
        before = a.to_snapshot()
        target = SessionStore(str(self.root / "broken.json"))
        target.save({**before, "session_id": "other", "outputs": {}, "read_baselines": {},
                     "messages": [{"role": "user", "content": "Other"}],
                     "task_plan": {"steps": ["broken"]}}, history=False)
        with self.assertRaises(ValueError):
            select_session(a, target.path, current, replay=False)
        self.assertEqual(a.to_snapshot(), before)
        self.assertIn("old output", a.outputs.recall(ref))
        self.assertEqual(a.last_answer, "First.")
        await a.run("Continue")
        saved = current.load()
        self.assertEqual(saved["session_id"], before["session_id"])
        self.assertEqual([x["text"] for x in saved["conversation"]["requests"]], ["Original", "Continue"])
        self.assertNotIn('"Other"', json.dumps(self.bodies[1]))

    async def test_read_or_output_restore_error_does_not_erase_previous_grants(self):
        a = await self.setup_agent(["Loaded."])
        await a.executor.execute(Command("r", "read", path="build.log"))
        await a.run("Current")
        before = a.to_snapshot()
        with self.assertRaises(KeyError):
            a.load_snapshot({"read_baselines": {"workspace": before["read_baselines"]["workspace"]}})
        self.assertEqual(a.to_snapshot(), before)
        with patch.object(a.outputs, "load", side_effect=OSError("missing volume")):
            with self.assertRaises(OSError):
                a.load_snapshot({"session_id": "other"})
        self.assertEqual(a.to_snapshot(), before)

    async def test_interactive_resume_with_incomplete_transcript_or_missing_output(self):
        a = await self.setup_agent(["First."])
        current = SessionStore(str(self.root / "current.json"))
        current.bind(a)
        ref = a.outputs.put_text("old output")
        await a.run("Original")
        before = a.to_snapshot()
        broken = SessionStore(str(self.root / "bad.json"))
        broken.save({**before, "messages": ["unusable entry"]}, history=False)
        missing = self.root / "moved.json"
        missing.write_bytes(current.path.read_bytes().replace(b"current.outputs", b"moved.outputs"))
        for path in (broken.path, missing):
            with self.subTest(path=path), patch("src.cli.renderer.render_error") as error:
                handle_slash_command("/resume " + str(path), a, current)
                error.assert_called_once()
                self.assertEqual(a.to_snapshot(), before)
                self.assertEqual(current.path.name, "current.json")
                self.assertIn("old output", a.outputs.recall(ref))

    async def test_archived_ids_are_exact_across_sparse_provider_calls_and_word_boundaries(self):
        a = await self.setup_agent(enable_native_tools=True)
        for identifier in ("900001", "31", "32", "34", "@1", "001"):
            result = await a._execute_traditional_result("read", {"path": "build.log"}, tool_id=identifier)
            self.assertTrue(result.success)
            a.context.records[-1].injected = 1
        a.context.compact_history(keep_records=0)
        restored = type(a.context).from_dict(json.loads(json.dumps(a.context.to_dict())))
        for identifier in ("900001", "31", "32", "34", "@1", "001"):
            self.assertTrue(restored.archived_id(identifier, native=True))
        for identifier in ("0", "1", "7", "33", "900002"):
            self.assertFalse(restored.archived_id(identifier, native=True))
        a.load_snapshot(a.to_snapshot())
        result = await a._execute_traditional_result("append", {"path":"ok.txt", "content":"B"}, tool_id="7")
        self.assertTrue(result.success)
        self.assertEqual(self.out.read_bytes(), b"B")

    async def test_out_of_window_calls_cannot_append_twice_even_after_a_restart(self):
        a = await self.setup_agent(enable_native_tools=True)
        append = Command("1", "append", path="ok.txt", content="A")
        await a._execute_command(append)
        arguments = {"path": "ok.txt", "content": "B"}
        result = await a._execute_traditional_result("append", arguments, tool_id="call_first")
        self.assertTrue(result.success)
        self.assertEqual(self.out.read_bytes(), b"AB")
        for i in range(2, MAX_EXECUTED_IDS + 2):
            identifier = str(i)
            a._remember_command(identifier, "filler")
            a.context.record(Command(identifier, "read", path="log"), ExecutionResult(True, "read"))
        for record in a.context.records:
            record.injected = 1
        a.compact()
        self.assertEqual(a.context.archived_records, 2)
        self.assertIsNone(a.context.original_receipt("1"))
        self.assertIsNone(a.context.original_receipt("call_first"))
        b = await self.setup_agent(enable_native_tools=True)
        b.load_snapshot(json.loads(json.dumps(a.to_snapshot())))
        stale = await b._execute_command(append)
        old_native = await b._execute_traditional_result("append", arguments, tool_id="call_first")
        self.assertEqual(self.out.read_bytes(), b"AB")
        self.assertFalse(stale.success)
        self.assertFalse(old_native.success)
        fresh = await b._execute_command(Command(str(b.context.next_stamp), "append", path="ok.txt", content="A"))
        self.assertTrue(fresh.success)
        self.assertEqual(self.out.read_bytes(), b"ABA")
        b.reset_session()
        self.assertTrue((await b._execute_command(Command("1", "write", path="fresh", content="X"))).success)
