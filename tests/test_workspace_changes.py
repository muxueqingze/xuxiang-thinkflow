"""Changed workspace inputs should be noticed before the next decision, not silently trusted."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from src import Command
from src.executor import RECENT_FILE_LIMIT
from tests.decision_fixture import DecisionFixture

READ = '<tf-read id="1" path="build.log"/>'
MARK = "[WORKSPACE CHANGES]"


class WorkspaceChangeTests(DecisionFixture):
    async def test_previous_success_is_not_current_evidence_even_after_reload(self):
        a = await self.setup_agent(['<tf-write id="1" path="a">old</tf-write>OK.'])
        await a.run("Write a.")
        b = await self.setup_agent(["Done."], ['<tf-write id="2" path="b">new</tf-write>Done.'])
        b.load_snapshot(a.to_snapshot())
        b.compact(force=True)
        def check():
            records = b.context.receipts_for_request(b.conversation.current_ref)
            if not any(r.path == "b" and r.status == "success" for r in records):
                return "Missing write to b."
        await b.run("Write b.", check_completion=check)
        self.assertIn("本次请求尚无成功的文件写入回执", json.dumps(self.bodies[0],ensure_ascii=False))
        self.assertEqual([r.path for r in b.context.receipts_for_request("request:1")], ["a"])
        self.assertEqual([r.path for r in b.context.receipts_for_request("request:2")], ["b"])
        self.assertIn("本次请求保留了 1 条", b.build_runtime_status_message()["content"])
        b._append_pending_injection()
        b.context.compact_history(keep_records=0)
        self.assertIn("部分记录已归档", b.build_runtime_status_message()["content"])
        self.assertEqual((self.root / "b").read_text(), "new")
        self.assertEqual(b.last_answer, "Done.")

    async def test_delayed_receipt_precedes_the_new_request_on_both_wires(self):
        for protocol in ("openai", "anthropic"):
            with self.subTest(protocol=protocol):
                a = await self.setup_agent(['<tf-write id="1" path="log-' + protocol + '">done</tf-write>OK.'],
                                           protocol=protocol)
                await a.run("First task.")
                b = await self.setup_agent(["Next."], protocol=protocol)
                b.load_snapshot(a.to_snapshot())
                b.compact(force=True)
                await b.run("A different task.")
                sent = json.dumps(self.bodies[0])
                self.assertEqual(sent.count("[END COMMAND LEDGER]"), 1)
                self.assertLess(sent.index("[END COMMAND LEDGER]"), sent.index("A different task."))
                position = next(i for i, ref in b.conversation.request_positions.items() if ref=="request:2")
                self.assertEqual(b.messages[position]["content"], "A different task.")

    async def test_new_change_after_a_refresh_includes_a_fresh_notice_on_resume(self):
        a = await self.setup_agent([READ], ["One."], [READ.replace('"1"', '"2"')], ["Two."])
        await a.run("Read once.")
        self.log.write_bytes(b"second version")
        await a.run("Read again.")
        self.log.write_bytes(b"third version")
        b = await self.setup_agent(["OK."])
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        sent = json.dumps(self.bodies[0])
        self.assertGreater(sent.rindex(MARK), sent.rindex("second version"))
        self.assertNotIn("third version", sent)
        events = [e for e in self.events if e["type"] == "workspace_changed"]
        self.assertEqual(len(events), 1)
        self.assertNotIn(hashlib.sha256(b"second version").hexdigest(), json.dumps(events))
        self.assertNotIn("baselines", sent)

    async def test_pending_read_on_resume_precedes_visible_history(self):
        a = await self.setup_agent([READ], max_run_turns=1)
        await a.run("Read once.")
        self.log.write_bytes(b"Replacement.")
        b = await self.setup_agent(["Check again."])
        b.load_snapshot(a.to_snapshot())
        self.assertTrue(b.executor.has_pending_reads)
        await b.run("Continue.")
        sent = json.dumps(self.bodies[0])
        self.assertIn(MARK, sent)
        self.assertIn("INFO: done", sent)
        self.assertNotIn("Replacement.", sent)
        self.assertEqual((await b.executor.execute(Command("2", "edit", path="build.log",
                              old_text="Replacement.", new_text="X"))).status, "conflict")

    async def test_partial_copy_is_a_known_input_including_old_snapshots(self):
        a = await self.setup_agent()
        self.log.write_bytes(b"first\nsecond\n")
        await a.executor.read("build.log", offset=1, limit=1)
        self.assertTrue((await a.executor.execute(Command("2", "copy", path="build.log", dest="other"))).success)
        snapshot = a.executor.snapshot_read_baselines()
        (self.root / "other").write_bytes(b"new\n")
        for legacy in (False, True):
            if legacy:
                snapshot.pop("recent")
            a.executor.restore_read_baselines(snapshot)
            [change] = await a.executor.changed_inputs()
            self.assertEqual((change["path"], change["status"]), ("other", "changed"))

    async def test_repeated_question_does_not_duplicate_change_notices(self):
        a = await self.setup_agent([READ], ["Read."], ["OK."], ["OK."], ["OK."])
        await a.run("Read once.")
        self.log.write_bytes(b"Changed.")
        for _ in range(3):
            await a.run("Continue.")
            self.assertEqual(json.dumps(self.bodies[-1]).count(MARK), 1)
        self.assertEqual(sum(e['type']=="workspace_changed" for e in self.events), 1)

    async def test_restored_input_keeps_stamp_but_changes_content(self):
        for protocol in ("openai", "anthropic"):
            with self.subTest(protocol=protocol):
                self.log.write_bytes(b"frames=17")
                a = await self.setup_agent([READ], ["17"], protocol=protocol)
                await a.run("Read frames.")
                stamp = self.log.stat()
                snapshot = a.to_snapshot()
                self.log.write_bytes(b"frames=23")
                os.utime(self.log, ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
                b = await self.setup_agent([READ.replace('"1"', '"2"')], ["23"], ["Still 23."], protocol=protocol)
                b.load_snapshot(snapshot)
                b.compact(force=True)
                with patch.object(b.executor, 'changed_inputs', wraps=b.executor.changed_inputs) as compare:
                    await b.run("Now?")
                self.assertEqual(compare.await_count, 1)
                self.assertEqual(b.last_answer, "23")
                sent = json.dumps(self.bodies[0],ensure_ascii=False)
                self.assertIn(MARK, sent)
                self.assertNotIn("frames=23", sent)
                self.assertEqual(json.dumps(self.bodies[1]).count(MARK), 1)
                self.assertIn("frames=23", json.dumps(self.bodies[1]))
                self.assertEqual(b.conversation.original_text("request:2"), "Now?")
                self.assertEqual(await b.executor.changed_inputs(), [])
                await b.run("One more.")
                self.assertEqual(len([e for e in self.events if e['type']=='workspace_changed']),1)

    async def test_rechecking_never_grants_edits_or_reads_undelivered_results(self):
        a = await self.setup_agent()
        await a.executor.read("build.log", defer_until_feedback="hidden")
        self.log.write_bytes(b"New text.")
        self.assertEqual(await a.executor.changed_inputs(), [])
        a.executor.deliver_read_feedback({"hidden"})
        [change] = await a.executor.changed_inputs()
        self.assertEqual((change["path"], change["status"]), ("build.log","changed"))
        refused = await a.executor.execute(Command("9","edit",path="build.log",old_text="New",new_text="X"))
        self.assertEqual(refused.status, "conflict")
        self.assertEqual(self.log.read_bytes(),b"New text.")

    async def test_missing_partial_and_written_files_are_checked_without_scanning_neighbors(self):
        a = await self.setup_agent()
        self.log.write_bytes(b"old\nsecond\n")
        await a.executor.read("build.log", offset=1, limit=1)
        await a.executor.execute(Command("2","write",path="new.txt",content="done"))
        (self.root/"new.txt").rename(self.root/"moved.txt")
        self.log.write_bytes(b"old\nchanged\n")
        (self.root/"unrelated").write_bytes(b"x")
        self.assertEqual([(c["path"], c["status"]) for c in await a.executor.changed_inputs()],
                         [("new.txt","missing"),("build.log","changed")])
        a.executor.clear_read_baselines()
        self.assertEqual(await a.executor.changed_inputs(), [])

    async def test_input_budget_scope_and_unchanged_request(self):
        a = await self.setup_agent(["First."],["Second."])
        await a.run("Go.")
        for n in range(RECENT_FILE_LIMIT+1):
            (self.root / str(n)).write_bytes(b"hello")
            await a.executor.read(str(n))
        (self.root / "0").write_bytes(b"old entry not tracked")
        await a.run("No relevant change.")
        self.assertNotIn(MARK, json.dumps(self.bodies[1]))
        with patch("src.executor.MAX_GUARDED_FILE_BYTES", 5):
            changes = await a.executor.changed_inputs()
        self.assertEqual(len(changes), RECENT_FILE_LIMIT-1)
        self.assertTrue(all(item["status"]=="unverified" for item in changes))
        with tempfile.TemporaryDirectory() as other:
            b = await self.setup_agent()
            b.executor.cwd = str(Path(other).resolve())
            b.load_snapshot(a.to_snapshot())
            self.assertEqual(await b.executor.changed_inputs(), [])

    async def test_steering_is_a_fresh_boundary(self):
        a = await self.setup_agent(["First."],["Next."])
        await a.executor.read("build.log")
        async def steer():
            a.steering_source = None
            self.log.write_bytes(b"Private update.")
            return [{"id":"2","prompt":"Use the new file."}]
        a.steering_source = steer
        await a.run("Start.")
        self.assertIn(MARK, json.dumps(self.bodies[1]))
        self.assertNotIn("Private update.", json.dumps(self.bodies[1]))
        self.assertEqual(len([e for e in self.events if e['type']=="workspace_changed"]), 1)
