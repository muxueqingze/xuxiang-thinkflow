"""A successful write is historical evidence. The delivered bytes may have changed."""
import asyncio
import json
import os
import threading
from unittest.mock import AsyncMock, patch

from src import Command, ExecutionResult
from src.delivery import direct_arguments
from tests.decision_fixture import DecisionFixture, ProjectCheckFixture, WRITE, SUCCESS, FIXED
from tests.stream_fixtures import Stream, choice, native, plan, steering, tag


class NamedVerificationTests(ProjectCheckFixture):

    async def test_named_verification_requires_a_real_success_after_the_last_change(self):
        test = f'<tf-bash id="1" cmd="{self.cmd}" />'
        task = f"修好版本号。运行 `{self.cmd}` 验收。"
        agent = await self.setup_agent([test], [WRITE + SUCCESS], [test.replace('"1"', '"3"')], [FIXED])
        await agent.run(task)
        self.assertEqual(agent.last_answer, FIXED)
        self.assertNotIn(SUCCESS, self.answer())
        self.assertIn(self.cmd, json.dumps(self.bodies[2]))
        self.assertEqual([r.tool for r in agent.context.records], ["bash", "write", "bash"])
        self.assertEqual([r.exit_code for r in agent.context.records if r.tool == "bash"], [0, 0])

    async def test_merged_stderr_keeps_only_the_same_direct_invocation(self):
        for status in (0, 1):
            cmd = self.cmd if status == 0 else self.cmd + " unknown_test"
            call = f'<tf-bash id="1" cmd="{cmd} 2>&1"/>'
            a = await self.setup_agent([call], ["Done."], ["Still done."])
            await a.run(f"运行 `{cmd}` 验收。")
            self.assertEqual([r.exit_code for r in a.context.records], [status])
            if status:
                self.assertIn("exit_code=1", a.last_error)
            else:
                self.assertEqual(a.last_answer, "Done.")
                self.assertEqual(len(self.bodies), 2)
        for tail in (' "2>&1"', "2>&1", " 2>&1 | other", " >log", " && other 2>&1", " 2>&1 2>&1"):
            self.assertNotEqual(direct_arguments(self.cmd + tail), direct_arguments(self.cmd))

    async def test_source_inspection_without_a_guide_can_reach_the_project_test(self):
        read = '<tf-read id="1" path="test_build.py" />'
        check = f'<tf-bash id="3" cmd="{self.cmd}" />'
        a = await self.setup_agent(["Preparing."], [read], ["Read the source."],
                                   [WRITE + "Saved."], [check], [FIXED])
        await a.run(f"修好这个项目。运行 `{self.cmd}` 验收。")
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual([r.tool for r in a.context.records], ["read", "write", "bash"])

    async def test_discovery_before_a_text_stall_can_supply_one_unused_receipt(self):
        files = '<tf-list_files id="1"/>'
        find = '<tf-glob id="2">{"pattern":"*.py"}</tf-glob>'
        check = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([files], [find], ["I will read the files."], ["I will check."],
                                   [check], [FIXED])
        await a.run(f"运行 `{self.cmd}` 验收。")
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual([r.tool for r in a.context.records], ["list_files", "glob", "bash"])
        self.assertIn("receipt:2", self.bodies[4]["messages"][-1]["content"])

        b = await self.setup_agent([files], ["I will check."], ["Soon."], ["Soon."])
        await b.run(f"运行 `{self.cmd}` 验收。")
        self.assertEqual(b.stopped_reason, "incomplete_response")
        self.assertEqual(len(self.bodies), 4)
        self.assertEqual(self.answer(), "")

    async def test_rereading_the_same_source_does_not_turn_into_progress(self):
        read = '<tf-read id="1" path="test_build.py" />'
        a = await self.setup_agent(["Preparing."], [read], ["Looking."], [read.replace('"1"', '"2"')],
                                   ["Still looking."])
        await a.run(f"运行 `{self.cmd}` 验收。")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual(len(self.bodies), 5)
        self.assertEqual(self.answer(), "")

    async def test_sentence_punctuation_in_test_arguments_and_a_joined_request(self):
        cmd = self.python + " -B -m unittest discover -s . -q"
        for task in (f"修好后运行 `{cmd}` 验收。", f"Fix this, then run `{cmd}` to verify."):
            with self.subTest(task=task):
                agent = await self.setup_agent([SUCCESS], [f'<tf-bash id="1" cmd="{cmd}"/>'], [FIXED])
                await agent.run(task)
                self.assertEqual(agent.last_answer, FIXED)
                self.assertEqual(self.answer(), FIXED)
                self.assertEqual(agent.context.records[0].exit_code, 0)

    async def test_a_real_run_precedes_the_report_even_after_a_checkpoint_without_a_plan(self):
        task = (f"命令行、测试与使用文档一起交付。请实际运行 `{self.cmd}` 验收。"
                "最后告诉我交付了什么、通过了哪些验证、还有哪些限制。")
        full = "测试通过。限制是只验证了本地。"
        a = await self.setup_agent([WRITE + "先检查，稍后补文档。"], max_run_turns=1)
        await a.run(task)
        self.assertIn(self.cmd, a.unfinished_request()["missing"])
        self.assertNotIn("交付说明", a.unfinished_request()["missing"])
        a.compact(force=True)
        b = await self.setup_agent(["接下来验证。"], ["现在验证。"],
                                   [f'<tf-bash id="3" cmd="{self.cmd}"/>'], [full])
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(self.answer(), full)
        self.assertEqual(b.last_answer, full)
        self.assertEqual([r.tool for r in b.context.records], ["write", "recall", "bash"])
        self.assertEqual(b.context.records[1].ref, "request:1:receipts")
        self.assertIn(task, str(self.bodies[-1]))
        self.assertEqual(b.context.records[-1].exit_code, 0)

    async def test_emphasis_on_running_does_not_turn_quotations_or_reproduction_into_checks(self):
        for prefix, suffix, enforce in (
                ("请务必执行", "进行验证", True), ("修好后实际运行", "验收", True),
                ("Please actually run", "to verify", True),
                ("不用实际运行", "验收", False), ("先实际运行", "复现报错", False),
                ("Explain how to actually run", "to verify", False)):
            with self.subTest(prefix=prefix):
                a = await self.setup_agent([SUCCESS], [f'<tf-bash id="1" cmd="{self.cmd}"/>'], [FIXED])
                await a.run(f"{prefix} `{self.cmd}` {suffix}。")
                self.assertEqual(a.last_answer, FIXED if enforce else SUCCESS)
                self.assertEqual(len(a.context.records), int(enforce))

    async def test_generator_after_a_test_invalidates_the_earlier_result(self):
        cmd = f'<tf-bash id="1" cmd="{self.cmd}"/>'
        generator = '<tf-python id="2">from pathlib import Path\nPath("v.py").write_bytes(b"value = 3")</tf-python>'
        agent = await self.setup_agent([cmd], [generator], [SUCCESS], [cmd.replace('"1"', '"3"')], [FIXED])
        await agent.run(f"Ensure `{self.cmd}` passes.")
        self.assertEqual(agent.last_answer, FIXED)
        self.assertEqual([r.tool for r in agent.context.records], ["bash", "python", "bash"])
        self.assertEqual((self.root / "v.py").read_bytes(), b"value = 3")

    async def test_a_generator_can_change_the_project_before_it_exits_with_an_error(self):
        cmd = f'<tf-bash id="1" cmd="{self.cmd}"/>'
        generator = ('<tf-python id="2">from pathlib import Path\n'
                     'Path("v.py").write_bytes(b"value = 3")\nraise SystemExit(9)</tf-python>')
        agent = await self.setup_agent([cmd], [generator], [SUCCESS], [cmd.replace('"1"', '"3"')], [FIXED])
        await agent.run(f"Ensure `{self.cmd}` passes.")
        self.assertEqual((self.root / "v.py").read_bytes(), b"value = 3")
        self.assertEqual(agent.last_answer, FIXED)
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual([r.exit_code for r in agent.context.records], [0, 9, 0])

    async def test_compaction_does_not_repeat_a_confirmed_test_or_certify_another_command(self):
        for cmd in (self.cmd, self.python + " -V"):
            with self.subTest(cmd=cmd):
                a = await self.setup_agent([f'<tf-bash id="1" cmd="{cmd}" cwd="."/>'], max_run_turns=1)
                await a.run(f"Ensure `{self.cmd}` passes.")
                a.context.compact_history(payload_budget=0)
                receipt, = a.context.records
                self.assertTrue(receipt.payload_clipped)
                self.assertNotIn(cmd, receipt.cmd)
                b = await self.setup_agent([SUCCESS], [f'<tf-bash id="2" cmd="{self.cmd}"/>'], [FIXED])
                b.load_snapshot(a.to_snapshot())
                await b.run("继续。")
                self.assertEqual(b.last_answer, SUCCESS if cmd == self.cmd else FIXED)
                self.assertEqual(len(b.context.records), 1 if cmd == self.cmd else 2)

    async def test_clipped_argv_witness_preserves_equivalence_and_refusal_without_replaying(self):
        for denied in (True, False):
            with self.subTest(denied=denied):
                security = {"approval_mode": "request_all"}
                call = f'<tf-bash id="1" cmd="&quot;{self.python}&quot;  -B -m unittest -q 2>&1"/>'
                a = await self.setup_agent([call], max_run_turns=1, security=security)
                a.approval_handler = AsyncMock(return_value=not denied)
                await a.run(f"Run `{self.cmd}` to verify.")
                a.context.compact_history(payload_budget=0)
                self.assertNotIn("unittest", a.context.records[0].cmd)
                b = await self.setup_agent(["Done."], ["Again."], security=security)
                b.approval_handler = AsyncMock(return_value=True)
                b.load_snapshot(a.to_snapshot())
                b.compact(force=True)
                await b.run("Continue.")
                self.assertEqual(b.stopped_reason, "delivery_verification_failed" if denied else "completed")
                self.assertEqual(len(self.bodies), 1)
                b.approval_handler.assert_not_called()

    async def test_clipping_a_test_or_version_probe_does_not_make_it_a_custom_runner(self):
        for i, cmd in enumerate((self.python + " -V", self.cmd)):
            with self.subTest(cmd=cmd):
                test = f'<tf-bash id="1" cmd="{cmd}"/>'
                a = await self.setup_agent([test], [WRITE.replace("ok.txt", f"v{i}.txt")], max_run_turns=2)
                await a.run("Edit and run tests.")
                a.context.compact_history(payload_budget=0)
                b = await self.setup_agent(["All tests passed."], ["No current test result."])
                b.load_snapshot(a.to_snapshot())
                await b.run("Continue.")
                self.assertEqual(b.last_answer, "No current test result.")

    async def test_a_refused_script_outlives_the_receipt_and_payload_limits(self):
        config = dict(auto_verify_runnable_artifacts=True, security={"approval_mode": "request_all"})
        write = '<tf-write id="1" path="job.py">print(42)</tf-write>'
        call = f'<tf-bash id="2" cmd="{self.python} -B job.py"/>'
        a = await self.setup_agent([write + call], max_run_turns=1, **config)
        a.approval_handler = AsyncMock(return_value=False)
        await a.run("Write and run the script.")
        self.retire_with_read_batch(a, output="data" * 150)
        b = await self.setup_agent(["Not executed."], ["Redundant."], **config)
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        self.assertEqual(b.stopped_reason, "delivery_verification_failed")
        self.assertIn("脚本运行未获批准", b.last_error)
        self.assertEqual(len(self.bodies), 1)

    async def test_retiring_a_long_read_batch_keeps_only_the_current_test_and_its_counterevidence(self):
        check = f'<tf-bash id="1" cmd="{self.cmd}"/>'
        task = f"Run `{self.cmd}` to verify."
        for change in ("none", "write", "process", "denied", "reread"):
            with self.subTest(change=change):
                steps = [[check]]
                if change == "write":
                    steps += [[WRITE]]
                if change == "process":
                    steps += [['<tf-python id="2">print("after")</tf-python>']]
                if change == "denied":
                    steps += [[check.replace('"1"', '"2"')]]
                if change == "reread":
                    steps = [['<tf-read id="4" path="build.log"/>'], [check], ['<tf-read id="5" path="build.log"/>']]
                def peer(event):
                    if change == "reread" and event["type"] == "tool_completed" and event["id"] == "1":
                        self.log.write_bytes(b"changed by peer")
                a = await self.setup_agent(*steps, max_run_turns=len(steps), on_event=peer,
                                           security={"approval_mode": "request_all"} if change == "denied" else {})
                if change == "denied":
                    a.approval_handler = AsyncMock(side_effect=[True, False])
                await a.run(task)
                # A cited pass survives the normal window independently of later changes.
                if change != "none":
                    a.task_plan = plan("completed", ["1"])
                self.retire_with_read_batch(a)
                self.assertGreaterEqual(a.context.archived_records, 104)
                b = await self.setup_agent([SUCCESS], [check.replace('"1"', '"5000"')], [FIXED])
                b.load_snapshot(a.to_snapshot())
                await b.run("继续。")
                if change == "denied":
                    self.assertEqual(b.stopped_reason, "delivery_verification_failed")
                    self.assertEqual(len(self.bodies), 1)
                else:
                    self.assertEqual(b.last_answer, SUCCESS if change == "none" else FIXED)
                self.assertLessEqual(len(b.context.records), 4099)

    async def test_compaction_after_loading_a_stopped_assignment_does_not_drop_its_confirmation(self):
        a = await self.setup_agent([f'<tf-bash id="1" cmd="{self.cmd}"/>'], max_run_turns=1)
        await a.run(f"Run `{self.cmd}` to verify.")
        self.retire_with_read_batch(a)
        b = await self.setup_agent(["Verified."], ["Needless repeat."])
        b.load_snapshot(a.to_snapshot())
        b.compact(force=True)
        await b.run("Continue.")
        self.assertEqual(b.last_answer, "Verified.")
        self.assertEqual(len(self.bodies), 1)

    async def test_reopening_a_long_assignment_keeps_the_self_chosen_failure_and_the_plan_owner(self):
        test = f'<tf-bash id="3" cmd="{self.cmd} nonexistent_test_module"/>'
        a = await self.setup_agent([WRITE + test], max_run_turns=1)
        await a.run("Prepare and verify locally.")
        self.retire_with_read_batch(a, output="a" * 600)
        self.assertNotIn("unittest", a.context.original_receipt("3").cmd)
        b = await self.setup_agent(["All tests passed."], ["One import failed."])
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        self.assertEqual(b.last_answer, "One import failed.")
        self.assertIn("receipt:2", str(self.bodies[-1]["messages"][-1]))

        c = await self.setup_agent([tag(1, "update_plan", plan())], max_run_turns=1)
        await c.run("Finish the draft.")
        self.retire_with_read_batch(c)
        done = '<tf-touch id="5000" path="draft"/>' + tag(5001, "update_plan", plan("completed", ["5000"])).rstrip() + "Done."
        d = await self.setup_agent(["Soon."], [done])
        d.load_snapshot(c.to_snapshot())
        await d.run("Continue.")
        self.assertEqual(d.last_answer, "Done.")
        self.assertTrue((self.root / "draft").is_file())

    async def test_inspection_after_a_batch_check_keeps_its_receipt_only_for_the_same_files(self):
        (self.root / "raw").mkdir()
        source = self.root / "raw" / "sample.txt"
        source.write_bytes(b"data")
        task = "为 raw/ 的每个文件在 out/ 生成同名文件。最终只交付 out/。" + f"确保 `{self.cmd}` 通过。"
        copy = '<tf-copy id="1" path="raw/sample.txt" dest="out/sample.txt"/>'
        check = f'<tf-bash id="2" cmd="{self.cmd}"/>'
        inspect = ('<tf-python id="3">from pathlib import Path\n'
                   'print(len(list(Path("out").glob("*.txt"))))</tf-python>')
        a = await self.setup_agent([copy + check], [inspect], [SUCCESS])
        await a.run(task)
        self.assertEqual(a.last_answer, SUCCESS)
        self.assertEqual(len(self.bodies), 3)
        self.assertEqual([r.tool for r in a.context.records], ["copy", "bash", "python"])
        self.assertEqual((self.root / "out/sample.txt").read_bytes(), b"data")

    async def test_new_renamed_and_replaced_batch_inputs_all_expire_the_test_receipt(self):
        (self.root / "raw").mkdir()
        (self.root / "raw" / "item.txt").write_bytes(b"abc")
        task = "为 raw/ 的每个文件在 out/ 生成同名文件。最终只交付 out/。" + f"确保 `{self.cmd}` 通过。"
        check = f'<tf-bash id="2" cmd="{self.cmd}"/>'
        (self.root / "out").mkdir()
        (self.root / "out/item.txt").write_bytes(b"abc")
        (self.root / "original").write_bytes(b"name")
        for script in ("p.write_bytes(b'xyz')", "Path('added').write_bytes(b'abc')",
                       "Path('original').rename('other')"):
            with self.subTest(script=script):
                operation = '<tf-python id="3">from pathlib import Path\np=Path("raw/item.txt")\n' + script + '</tf-python>'
                a = await self.setup_agent([check], [operation], [SUCCESS], [check.replace('"2"', '"4"')], [FIXED])
                await a.run(task)
                self.assertEqual(a.last_answer, FIXED)
                self.assertEqual(self.answer(), FIXED)
                self.assertEqual([r.tool for r in a.context.records], ["bash", "python", "bash"])

    async def test_an_incomplete_inventory_never_certifies_a_script_as_read_only(self):
        for folder in ("raw", "out", "outside"):
            (self.root / folder).mkdir()
        for folder in ("raw", "out"):
            (self.root / folder / "item.txt").write_bytes(b"doc")
        task = "为 raw/ 的每个文件在 out/ 生成同名文件。最终只交付 out/。" + f"确保 `{self.cmd}` 通过。"
        test = f'<tf-bash id="1" cmd="{self.cmd}"/>'
        a = await self.setup_agent([test], ['<tf-python id="2">print(1)</tf-python>'], [SUCCESS],
                                   [test.replace('"1"', '"3"')], [FIXED])
        await a.run(task)
        self.assertEqual(a.last_answer, FIXED)
        self.assertEqual([r.tool for r in a.context.records], ["bash", "python", "bash"])

    async def test_explicit_recheck_can_witness_generated_bytes_after_the_change_notice(self):
        self.test_file.write_text("from pathlib import Path\nimport unittest\n"
                                  "class Verify(unittest.TestCase):\n"
                                  "    def test_output(self):\n"
                                  "        self.assertEqual(Path('ok.txt').read_bytes(), b'formatted')\n",
                                  encoding="utf8")
        formatter = ('<tf-python id="3">from pathlib import Path\n'
                     'Path("ok.txt").write_bytes(b"formatted")</tf-python>')
        test = f'<tf-bash id="4" cmd="{self.cmd}"/>'
        agent = await self.setup_agent([WRITE + formatter], [test], [SUCCESS], [test.replace('"4"', '"5"')], [FIXED])
        await agent.run(f"Ensure `{self.cmd}` passes.")
        self.assertEqual((self.root / "ok.txt").read_bytes(), b"formatted")
        self.assertIn("changed", json.dumps(self.bodies[3]))
        self.assertEqual([r.tool for r in agent.context.records], ["write", "python", "bash", "bash"])
        self.assertEqual(agent.stopped_reason, "completed")
        self.assertEqual(agent.last_answer, FIXED)
        self.assertEqual(self.answer(), FIXED)
        # A project check does not grant the ability to overwrite the formatter's version.
        conflict = await agent.executor.execute(Command("6", "write", path="ok.txt", content="bad"))
        self.assertEqual(conflict.status_str, "conflict")
        self.assertEqual(self.out.read_bytes(), b"formatted")

    async def test_delivery_approval_is_bound_to_the_bytes_announced_and_tested(self):
        for timing in ("before", "after"):
            with self.subTest(timing=timing):
                target = self.root / (timing + ".txt")
                def drift(event):
                    if event["type"] == "tool_completed" and event["id"] == "3":
                        target.write_bytes(b"changed")
                    when = "tool_started" if timing == "before" else "tool_completed"
                    if event["type"] == when and event["id"] == "4":
                        target.write_bytes(b"another")
                test = f'<tf-bash id="3" cmd="{self.cmd}"/>'
                a = await self.setup_agent([WRITE.replace("ok.txt", target.name) + test], [SUCCESS],
                                           [test.replace('"3"', '"4"')], ["Still done."], on_event=drift)
                await a.run(f"Ensure `{self.cmd}` passes.")
                self.assertIsNone(a.last_answer)
                self.assertEqual(a.stopped_reason, "incomplete_response")
                self.assertEqual(target.read_bytes(), b"another")
                self.assertEqual(self.answer(), "")

    async def test_all_checks_must_follow_the_change_notice_even_when_resuming(self):
        def drift(event):
            if event["type"] == "tool_completed" and event["id"] == "4":
                self.out.write_bytes(b"v2")
        check1 = f'<tf-bash id="3" cmd="{self.python} -V"/>'
        check2 = f'<tf-bash id="4" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + check1 + check2], ["Ready."],
                                   [check1.replace('"3"', '"5"')], max_run_turns=3, on_event=drift)
        await a.run(f"运行 `{self.python} -V` 验收。运行 `{self.cmd}` 验收。")
        self.assertEqual(a.stopped_reason, "max_run_turns")
        self.assertEqual([r.id for r in a.context.records], ["2", "3", "4", "5"])
        a.compact(force=True)
        b = await self.setup_agent(["Not yet verified."], [check2.replace('"4"', '"6"')], [FIXED])
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(self.answer(), FIXED)
        missing = self.bodies[1]["messages"][-1]["content"]
        self.assertIn(self.cmd, missing)
        self.assertNotIn(self.python + " -V", missing)
        self.assertEqual([r.id for r in b.context.records], ["2", "3", "4", "5", "6"])

    async def test_returning_to_pre_generator_bytes_cannot_reuse_the_generated_version_pass(self):
        (self.root / "verify.py").write_text(
            "from pathlib import Path\nassert Path('ok.txt').read_bytes() == b'generated'\n", encoding="utf8")
        cmd = self.python + " -B verify.py"
        gen = ('<tf-python id="3">from pathlib import Path\n'
               'Path("ok.txt").write_bytes(b"generated")</tf-python>')
        check = f'<tf-bash id="4" cmd="{cmd}"/>'
        a = await self.setup_agent([WRITE + gen], [check], max_run_turns=2)
        await a.run(f"Ensure `{cmd}` passes.")
        self.assertEqual(a.context.records[-1].exit_code, 0)
        self.out.write_bytes(b"passed")
        b = await self.setup_agent([SUCCESS], [check.replace('"4"', '"5"')], ["Tests failed."], ["Failed again."])
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        self.assertNotIn(SUCCESS, self.answer())
        self.assertIsNone(b.last_answer)
        self.assertIn("exit_code=1", b.last_error)
        self.assertEqual([r.exit_code for r in b.context.records if r.tool == "bash"], [0, 1])

    async def test_complete_project_check_can_confirm_a_copied_and_retired_intermediate(self):
        # Record a historical operation only. No cleanup command is ever executed.
        for case in ("refactor", "no_command", "named", "unrelated", "no_test", "unconfirmed", "lost_copy",
                     "compacted", "out_of_order", "custom", "scripts"):
            with self.subTest(case=case):
                old = f"{case}.py"
                new = f"{case}/__init__.py"
                original = self.root / old
                build = (f'<tf-write id="1" path="{old}">V = 1</tf-write>'
                         f'<tf-copy id="2" path="{old}" dest="{new}"/>')
                task = "Keep " + old + " as an output." if case == "named" else "Deliver the package."
                test = self.cmd
                if case == "custom":
                    test = self.python + " -B verify.py"
                    (self.root / "verify.py").write_text("import custom\nassert custom.V == 2\n", encoding="utf8")
                    task += f" Run `{test}` to verify."
                a = await self.setup_agent([build], max_run_turns=1, auto_verify_runnable_artifacts=case == "scripts")
                await a.run(task)
                original.rename(self.root / (case + ".saved"))
                if case != "no_command":
                    target = old if case != "unrelated" else "different.py"
                    cmd = ("del " if os.name == "nt" else "rm ") + target
                    a.context.current_request = "request:1"
                    a.context.record(Command("3", "bash", cmd=cmd),
                                     ExecutionResult(case != "unconfirmed", "bash",
                                                     exit_code=1 if case == "unconfirmed" else 0))
                    a.context.records[-1].injected = 1
                    a._scope.generator_ran = True
                    if case == "out_of_order":
                        a.context.records[-2:] = reversed(a.context.records[-2:])
                steps = [[f'<tf-edit id="4" path="{new}"><old>V = 1</old><new>V = 2</new></tf-edit>']]
                if case == "lost_copy":
                    (self.root / new).rename(self.root / "other.saved")
                    steps = []
                if case != "no_test":
                    steps.append([f'<tf-bash id="5" cmd="{test}"/>'])
                if case == "scripts":
                    before = await self.setup_agent(*steps, max_run_turns=len(steps), auto_verify_runnable_artifacts=True)
                    before.load_snapshot(a.to_snapshot())
                    await before.run("Continue.")
                    self.assertNotIn(original, before._delivery.pending_scripts(before.executor))
                    self.assertIn(self.root / new, before._delivery.pending_scripts(before.executor))
                    continue
                if case == "compacted":
                    before = await self.setup_agent(*steps, max_run_turns=len(steps))
                    before.load_snapshot(a.to_snapshot())
                    await before.run("Continue.")
                    self.assertEqual(before.context.records[-1].exit_code, 0)
                    self.retire_with_read_batch(before)
                    self.assertNotIn("3", {r.id for r in before.context.records})
                    a, steps = before, []
                b = await self.setup_agent(*steps, ["Done."], ["Still done."], max_auto_continues=1)
                b.load_snapshot(a.to_snapshot())
                await b.run("Continue.")
                if case in ("refactor", "compacted", "custom"):
                    self.assertEqual(b.last_answer, "Done.")
                    self.assertFalse(original.exists())
                    self.assertEqual((self.root / new).read_text(), "V = 2")
                    self.assertEqual(b.context.original_receipt("5").exit_code, 0)
                else:
                    self.assertIsNone(b.last_answer)
                    self.assertIn("missing", b.last_error)

    async def test_a_successful_generator_rename_follows_a_tested_new_file_across_reload(self):
        write = '<tf-write id="1" path="pkg/init.py">VALUE = 1</tf-write>'
        rename = '<tf-python id="2">import os; os.replace("pkg/init.py", "pkg/__init__.py")</tf-python>'
        a = await self.setup_agent([write + rename], max_run_turns=1)
        await a.run("修复项目，跑一下测试。")
        self.assertEqual([r.status for r in a.context.records], ["success", "success"])
        a.compact(force=True)
        b = await self.setup_agent([f'<tf-bash id="3" cmd="{self.cmd}"/>'], ["测试通过。"],
                                   max_auto_continues=0)
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(b.last_answer, "测试通过。")
        self.assertEqual((self.root / 'pkg/__init__.py').read_bytes(), b"VALUE = 1")
        self.assertFalse((self.root / 'pkg/init.py').exists())
        self.assertEqual([r.tool for r in b.context.records], ["write", "python", "bash"])
        self.assertEqual(await b.executor.changed_outputs(b._delivery.revisions), [])
        (self.root / 'pkg/init.py').write_text("new draft")
        self.assertEqual((await b.executor.changed_outputs(b._delivery.revisions))[0]["status"], "changed")

    async def test_a_move_is_not_evidence_of_deletion_or_an_unchecked_replacement(self):
        for case in ("named", "unverified", "failed", "unrelated", "external", "rewritten", "occupied", "other-root"):
            with self.subTest(case=case):
                old = f"{case}/draft.txt"
                new = f"{case}/ready.txt"
                src, dst = self.root / old, self.root / new
                src.parent.mkdir()
                if case == "occupied":
                    dst.write_text('unrelated')
                def peer(e):
                    if case == "external" and e["type"] == "tool_completed" and e["id"] == "1":
                        src.rename(dst)
                script = f'import os; os.replace("{old}", "{new}")'
                if case == "failed":
                    script += "; raise ValueError()"
                if case == "unrelated":
                    script = f'import os; os.mkdir("{case}/nested"); os.rename("{old}", "{case}/nested/kept.txt")'
                if case == "rewritten":
                    script += f'; open("{new}", "w").write("different")'
                if case == "external":
                    script = "print(1)"
                write = WRITE.replace('"2"', '"1"').replace("ok.txt", old)
                steps = [[write + f'<tf-python id="2">{script}</tf-python>']]
                if case != "unverified":
                    if case == "other-root":
                        (self.root / 'child').mkdir()
                        (self.root / 'child/test_build.py').write_bytes(self.test_file.read_bytes())
                        steps.append([f'<tf-bash id="3" cwd="child" cmd="{self.cmd}"/>'])
                    else:
                        steps.append([f'<tf-bash id="3" cmd="{self.cmd}"/>'])
                a = await self.setup_agent(*steps, ["Tests passed."], on_event=peer, max_auto_continues=0)
                await a.run((f"Keep {old}. " if case == "named" else "") + "Update the package and run the tests.")
                self.assertIsNone(a.last_answer)
                self.assertIn("missing", a.last_error)

    async def test_root_tests_recheck_the_announced_script_revision_without_granting_a_read(self):
        overwrite = '<tf-python id="3">from pathlib import Path; Path("ok.txt").write_text("generated")</tf-python>'
        tests = f'<tf-bash id="4" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + overwrite], [tests], ["Tests passed."],
                                   [tests.replace('"4"', '"5"')], ["Rechecked."])
        await a.run("Check the software and run the tests.")
        self.assertEqual(a.last_answer, "Rechecked.")
        self.assertEqual([r.exit_code for r in a.context.records if r.tool == "bash"], [0, 0])
        self.assertIn("ok.txt", str(self.bodies[-2]))
        self.assertFalse((await a.executor.execute(Command("6", "write", path="ok.txt", content="wrong"))).success)
        self.assertEqual(self.out.read_text(), "generated")

    async def test_confirming_a_move_and_a_separate_generated_edit_requires_fresh_root_tests(self):
        files = WRITE + '<tf-write id="3" path="pkg/init.py">V = 1</tf-write>'
        run = ('<tf-python id="4">from pathlib import Path\n'
               'Path("pkg/init.py").rename("pkg/__init__.py")\n'
               'Path("ok.txt").write_text("formatted")</tf-python>')
        check = f'<tf-bash id="5" cmd="{self.cmd}"/>'
        a = await self.setup_agent([files + run], [check], ["Ready."], [check.replace('"5"', '"6"')], ["Verified."])
        await a.run("Fix the package and run the tests.")
        self.assertEqual(a.last_answer, "Verified.")
        self.assertEqual(self.out.read_text(), "formatted")
        self.assertEqual(await a.executor.changed_outputs(a._delivery.revisions), [])
        self.assertEqual([r.exit_code for r in a.context.records if r.tool=="bash"], [0, 0])

    async def test_root_targeted_unittest_cannot_retire_a_renamed_package(self):
        build = ('<tf-write id="1" path="pkg/init.py">OK = True</tf-write>'
                 '<tf-python id="2">import os; os.rename("pkg/init.py", "pkg/__init__.py")</tf-python>')
        test = f'<tf-bash id="3" cmd="{self.cmd} test_build"/>'
        a = await self.setup_agent([build], [test], ["All tests passed."], max_auto_continues=0)
        await a.run("Fix the package and run the tests.")
        self.assertEqual(a.context.records[-1].exit_code, 0)
        self.assertIsNone(a.last_answer)
        self.assertIn("missing", a.last_error)

    async def test_recreating_a_renamed_file_with_identical_bytes_requires_new_evidence(self):
        for case in ("write", "read", "partial", "replay", "test"):
            with self.subTest(case=case):
                a = await self.setup_agent()
                a._scope.tests_requested = True
                old = f"{case}/draft.txt"
                path = self.root / old
                original = Command("1", "write", path=old, content="hello")
                self.assertTrue((await a._execute_command(original)).success)
                move = f'import os; os.rename("{old}", "{case}/ready.txt")'
                self.assertTrue((await a._execute_command(Command("2", "python", cmd=move))).success)
                self.assertIn(path, a._delivery.review)
                path.write_bytes(b"hello")
                if case == "write":
                    step = Command("3", "write", path=old, content="hello")
                elif case == "test":
                    step = Command("3", "bash", cmd=self.cmd)
                elif case == "replay":
                    step = original
                else:
                    step = Command("3", "read", path=old, limit=2 if case == "partial" else None)
                self.assertTrue((await a._execute_command(step)).success)
                path.rename(self.root / f"{case}.saved")
                self.assertTrue((await a._execute_command(Command("4", "bash", cmd=self.cmd))).success)
                changes = await a.executor.changed_outputs(a._delivery.revisions)
                self.assertEqual([(c["path"], c["status"]) for c in changes], [(old, "missing")])

    async def test_cancellation_during_rename_observation_preserves_the_completed_process(self):
        a = await self.setup_agent()
        a._scope.tests_requested = True
        await a._execute_command(Command("1", "write", path="draft.txt", content="ok"))
        started, proceed = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        observe = a.executor.renamed_outputs

        def blocked(before):
            loop.call_soon_threadsafe(started.set)
            if not proceed.wait(timeout=10):
                raise TimeoutError("rename observation")
            return observe(before)

        cmd = 'import os; os.rename("draft.txt", "ready.txt"); print("finished")'
        with patch.object(a.executor, "renamed_outputs", blocked):
            work = asyncio.create_task(a._execute_command(Command("2", "python", cmd=cmd)))
            await asyncio.wait_for(started.wait(), timeout=8)
            work.cancel()
            proceed.set()
            with self.assertRaises(asyncio.CancelledError):
                await work
        receipt = a.context.records[-1]
        self.assertEqual((receipt.status, receipt.exit_code, receipt.stdout.strip()), ("success", 0, "finished"))
        self.assertIn(self.root / "ready.txt", a._scope.revisions)
        self.assertTrue(a._scope.generator_ran)

    async def test_renamed_output_gets_its_own_checks_without_reading_its_neighbors(self):
        a = await self.setup_agent(auto_verify_runnable_artifacts=True, delivery_verify=True)
        a._scope.tests_requested = True
        await a._execute_command(Command("1", "write", path="draft.txt", content="print(1)"))
        a._delivery.pending_projects(self.root)
        script = ('import os; open("config.json","w").close(); '
                  'os.rename("draft.txt", "ready.py")')
        result = await a._execute_command(Command("2", "python", cmd=script))
        self.assertEqual(result.exit_code, 0)
        ready = self.root / "ready.py"
        self.assertEqual(set(a._delivery.pending_scripts(a.executor)), {ready})
        self.assertEqual(a._scope.builds, {ready: "pending"})
        self.assertEqual(set(a._scope.revisions), {self.root / "draft.txt", ready})
        self.assertFalse((await a.executor.execute(Command("3", "write", path="ready.py", content="bad"))).success)

    async def test_targeted_or_script_arguments_cannot_attest_to_a_project_rename(self):
        a = await self.setup_agent()
        a._scope.tests_requested = True
        await a._execute_command(Command("1", "write", path="draft.txt", content="ok"))
        move = 'import os; os.rename("draft.txt", "ready.txt")'
        await a._execute_command(Command("2", "python", cmd=move))
        draft = self.root / "draft.txt"
        proof = a._delivery
        versions, review = proof.revisions.copy(), proof.review.copy()
        result = ExecutionResult(True, "bash", exit_code=0)
        selected = ('pytest tests/test_one.py -q', 'python -m pytest -k small',
                    'node --test smoke.test.js', 'node app.js --test', 'npm test -- one',
                    'go test ./pkg', 'python probe.py -m unittest', 'python -c "print(1)" -m unittest')
        suites = ("pytest -q", "python -B -m pytest -q", "npm test", "node --test", "go test ./...",
                  "node --no-warnings --test", "node --experimental-strip-types --test",
                  "python -X utf8 -m pytest", "python -W default -m unittest discover", "pytest -vv",
                  "mvn clean test", "cargo test --workspace", "go test -v ./...")
        for cmd in selected + suites:
            with self.subTest(cmd=cmd):
                proof.revisions.update(versions)
                proof.review.update(review)
                inputs = await proof.before_check(a.executor, {"cmd": cmd})
                if inputs:
                    proof.checked("3", inputs, result, a.context.records, a.conversation)
                self.assertEqual(draft in proof.review, cmd in selected)
        self.assertEqual(await a.executor.changed_outputs(proof.revisions), [])

    async def test_a_new_protected_name_is_never_adopted_as_a_move(self):
        a = await self.setup_agent()
        a._scope.tests_requested = True
        await a._execute_command(Command("1", "write", path="draft.txt", content="ok"))
        result = await a._execute_command(Command("2", "python", cmd='import os; os.rename("draft.txt", ".env")'))
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(set(a._delivery.revisions), {self.root / "draft.txt"})
        self.assertFalse(a._delivery.review)

    async def test_a_resolved_batch_still_requires_all_original_names(self):
        a = await self.setup_agent()
        a._scope.tests_requested = True
        await a._execute_command(Command("1", "write", path="draft.txt", content="ok"))
        self.assertTrue(a._delivery.possible_renames())
        a._scope.batch = ({"request:1"}, {self.root / "in", self.root / "out"})
        a._delivery.cohort = {str(self.root / "out/draft.txt"): str(self.root / "in/draft.txt")}
        self.assertEqual(a._delivery.possible_renames(), {})

    async def test_a_case_preserving_mount_has_one_baseline_for_recheck_and_reread(self):
        target = self.root / "RateCard.txt"
        alias = self.root / "ratecard.txt"
        if not self.test_file.with_name("TEST_BUILD.PY").exists():
            self.skipTest("case-sensitive filesystem")
        def peer(event):
            if event["type"] == "tool_completed" and event["id"] == "3":
                target.write_bytes(b"new")
        test = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE.replace("ok.txt", target.name) + test], ["Done."],
                                   [test.replace('"3"', '"4"')], max_run_turns=3, on_event=peer)
        await a.run(f"Ensure `{self.cmd}` passes.")
        snap = a.to_snapshot()
        self.assertEqual(len(snap["delivery"]["outputs"]), 1)
        b = await self.setup_agent([f'<tf-read id="5" path="{alias.name}"/>'], [FIXED])
        b.load_snapshot(snap)
        await b.run("Continue.")
        self.assertEqual(b.last_answer, FIXED)
        self.assertEqual([r.exit_code for r in b.context.records if r.tool == "bash"], [0, 0])
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.lower() == alias.name], [target.name])

    async def test_only_a_subprojects_own_outputs_are_sampled_for_its_tests(self):
        (self.root / 'pkg').mkdir()
        (self.root / 'pkg/test_build.py').write_bytes(self.test_file.read_bytes())
        both = WRITE + WRITE.replace("ok.txt", "pkg/file").replace('"2"', '"3"')
        a = await self.setup_agent([both + '<tf-python id="4">print(1)</tf-python>'],
                                   [f'<tf-bash id="5" cwd="pkg" cmd="{self.cmd}"/>'], ["Tests passed."])
        with patch.object(a.executor, "capture_revisions", wraps=a.executor.capture_revisions) as capture:
            await a.run("Update. Verify pkg.")
        self.assertEqual(a.last_answer, "Tests passed.")
        self.assertEqual(len(capture.call_args_list), 1)
        self.assertEqual([a.executor.write_key(p) for p in capture.call_args.args[0]], [a.executor.write_key("pkg/file")])

    async def test_the_checkpoint_shares_current_versions_and_releases_obsolete_test_inputs(self):
        check = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + check], max_run_turns=1)
        await a.run(f"Run `{self.cmd}` to verify.")
        snapshot = a.to_snapshot()
        tested, = snapshot["delivery"]["tested"].values()
        self.assertEqual(tested["delta"], {})
        b = await self.setup_agent([WRITE.replace("ok.txt", "note").replace('"2"', '"4"')], max_run_turns=1)
        b.load_snapshot(snapshot)
        await b.run("Continue.")
        self.assertNotIn("tested", b.to_snapshot()["delivery"])
        self.assertEqual(b.context.original_receipt("3").exit_code, 0)
        self.assertEqual(tested["delta"], {})

    async def test_a_reread_cannot_move_a_test_pass_to_a_new_file_version(self):
        def peer(event):
            if event["type"] == "tool_completed" and event["id"] == "3":
                self.out.write_bytes(b"review")

        cmd = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + cmd], ["Ready."], ['<tf-read id="4" path="ok.txt" />'],
                                   ["Reviewed."], [cmd.replace('"3"', '"5"')], [FIXED], on_event=peer)
        await a.run(f"确保 `{self.cmd}` 通过。")
        self.assertEqual(a.last_answer, FIXED)
        self.assertEqual([r.tool for r in a.context.records], ["write", "bash", "read", "bash"])
        self.assertEqual(self.out.read_bytes(), b"review")

    async def test_reread_of_the_version_already_tested_after_generation_keeps_the_check(self):
        gen = ('<tf-python id="3">from pathlib import Path\n'
               'Path("ok.txt").write_text("generated")</tf-python>')
        test = f'<tf-bash id="4" cmd="{self.cmd}"/>'
        agent = await self.setup_agent([WRITE + gen], [test], ['<tf-read id="5" path="ok.txt"/>'], [SUCCESS])
        await agent.run(f"Ensure `{self.cmd}` passes.")
        self.assertEqual(agent.last_answer, SUCCESS)
        self.assertEqual([r.tool for r in agent.context.records], ["write", "python", "bash", "read"])

    async def test_checked_inputs_follow_the_run_across_checkpoint_and_retirement(self):
        for name, process, changed, retire in (("same", True, False, False), ("changed", True, True, True),
                                               ("direct", False, True, True)):
            with self.subTest(name=name):
                path = self.root / (name + ".txt")
                gen = ('<tf-python id="3">from pathlib import Path\n'
                       f'Path("{path.name}").write_text("generated")</tf-python>') if process else ""
                check = f'<tf-bash id="4" cmd="{self.cmd}"/>'
                a = await self.setup_agent([WRITE.replace("ok.txt", path.name) + gen], [check], max_run_turns=2)
                await a.run(f"Ensure `{self.cmd}` passes.")
                if retire:
                    self.retire_with_read_batch(a)
                if changed:
                    path.write_bytes(b"changed by peer")
                read = f'<tf-read id="5000" path="{path.name}"/>'
                b = await self.setup_agent([read], [SUCCESS], [check.replace('"4"', '"5001"')], [FIXED])
                b.load_snapshot(a.to_snapshot())
                await b.run("Continue.")
                self.assertEqual(b.last_answer, FIXED if changed else SUCCESS)
                self.assertEqual([e["id"] for e in self.events if e["type"] == "tool_started" and e["tool"] == "bash"],
                                 ["5001"] if changed else [])
                self.assertEqual(b.context.original_receipt("5001" if changed else "4").exit_code, 0)

    async def test_restoring_a_verified_batch_does_not_force_a_repeat_after_inspection(self):
        (self.root / "raw").mkdir()
        (self.root / "raw/source.txt").write_bytes(b"sample")
        copy = '<tf-copy id="1" path="raw/source.txt" dest="out/source.txt"/>'
        check = f'<tf-bash id="2" cmd="{self.cmd}"/>'
        task = f"为 raw/ 的每个文件在 out/ 生成同名文件。最终只交付 out/。确保 `{self.cmd}` 通过。"
        a = await self.setup_agent([copy + check], max_run_turns=1)
        await a.run(task)
        snap = a.to_snapshot()
        self.assertNotIn(self.cmd, json.dumps(snap["delivery"]))
        b = await self.setup_agent(['<tf-python id="3">print(42)</tf-python>'], [SUCCESS])
        b.load_snapshot(snap)
        await b.run("Continue.")
        self.assertEqual(b.last_answer, SUCCESS)
        self.assertEqual([r.id for r in b.context.records], ["1", "2", "3"])
        self.assertNotIn("tested", b.to_snapshot().get("delivery", {}))

    async def test_edit_supersedes_a_pending_observation_even_if_old_bytes_return(self):
        def peer(event):
            if event["type"] == "tool_completed" and event.get("id") in ("3", "5"):
                self.out.write_bytes(b"other")
        test = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + test], ["First."], ['<tf-read id="4" path="ok.txt"/>'],
                                   ['<tf-write id="5" path="ok.txt">mine</tf-write>' + test.replace('"3"', '"6"')],
                                   ["Stale."], [test.replace('"3"', '"7"')], [FIXED], on_event=peer)
        await a.run(f"Ensure `{self.cmd}` passes.")
        self.assertEqual(a.last_answer, FIXED)
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(self.out.read_bytes(), b"other")
        self.assertEqual([e["type"] for e in self.events if e["type"] == "workspace_changed"],
                         ["workspace_changed", "workspace_changed"])

    async def test_exit_126_does_not_erase_a_generator_that_actually_ran(self):
        check = f'<tf-bash id="1" cmd="{self.cmd}"/>'
        script = ('<tf-python id="2">from pathlib import Path\n'
                  'Path("changed").write_bytes(b"data")\nraise SystemExit(126)</tf-python>')
        a = await self.setup_agent([check], [script], [SUCCESS], [check.replace('"1"', '"3"')], [FIXED])
        await a.run(f"Run `{self.cmd}` to verify.")
        self.assertEqual((self.root / "changed").read_bytes(), b"data")
        self.assertEqual(a.last_answer, FIXED)
        self.assertEqual([r.exit_code for r in a.context.records], [0, 126, 0])
        b = await self.setup_agent()
        b.load_snapshot(a.to_snapshot())
        self.assertFalse(b.context.records[1].denied)

    async def test_a_real_test_exit_126_can_be_repaired_after_restart(self):
        cmd = f"{self.python} -B verify.py"
        call = f'<tf-bash id="1" cmd="{cmd}"/>'
        script = self.root / "verify.py"
        script.write_bytes(b"raise SystemExit(126)")
        a = await self.setup_agent([call], max_run_turns=1)
        await a.run(f"Run `{cmd}` to verify.")
        script.write_bytes(b"print('ok')")
        b = await self.setup_agent([SUCCESS], [call.replace('"1"', '"2"')], [FIXED])
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(b.last_answer, FIXED)
        self.assertEqual([r.exit_code for r in b.context.records], [126, 0])
        old = a.to_snapshot()
        old["context"]["records"][0].pop("denied")
        c = await self.setup_agent(["No confirmation."])
        c.load_snapshot(old)
        await c.run("继续。")
        self.assertEqual(c.stopped_reason, "delivery_verification_failed")
        self.assertEqual(len(self.bodies), 1)

    async def test_reconfiguration_during_approval_does_not_repeat_a_denied_native_command(self):
        call = native("run-check", "bash", cmd=self.cmd)
        a = await self.setup_agent(Stream(choice({"tool_calls": [call]}, "tool_calls"), "[DONE]"),
                                   ["Stopped."], ["Still stopped."], enable_native_tools=True,
                                   native_tools=["bash"], security={"approval_mode": "request_all"})
        async def revoke(name, args):
            a.config.provider.disabled_native_tools.append("bash")
            return True
        a.approval_handler = AsyncMock(side_effect=revoke)
        await a.run(f"确保 `{self.cmd}` 通过。")
        a.approval_handler.assert_awaited_once()
        self.assertEqual(len(self.bodies), 2)
        self.assertEqual(a.stopped_reason, "delivery_verification_failed")
        receipt, = a.context.records
        self.assertEqual(receipt.exit_code, 126)
        self.assertTrue(receipt.denied)

    async def test_one_resolved_permission_denial_does_not_block_the_other_verification(self):
        first = f'<tf-bash id="1" cmd="{self.python} -V"/>'
        second = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([first], [first.replace('"1"', '"2"')], ["Done."], [second], [FIXED],
                                   security={"approval_mode": "request_all"})
        a.approval_handler = AsyncMock(side_effect=[False, True, True])
        await a.run(f"用 `{self.python} -V` 验收。用 `{self.cmd}` 验收。")
        self.assertEqual([r.exit_code for r in a.context.records], [126, 0, 0])
        self.assertEqual(a.last_answer, FIXED)

    async def test_a_missing_verification_cannot_be_replaced_by_an_unrelated_command(self):
        agent = await self.setup_agent([SUCCESS], [f'<tf-bash id="1" cmd="{self.python} -V" />'], ["All green."])
        await agent.run(f"Ensure `{self.cmd}` passes.")
        self.assertEqual(agent.stopped_reason, "incomplete_response")
        self.assertIn(self.cmd, agent.last_error)
        self.assertIsNone(agent.last_answer)
        self.assertNotIn("All green", self.answer())
        self.assertEqual([r.cmd for r in agent.context.records], [self.python + " -V"])

    async def test_a_project_inspection_and_a_new_version_can_advance_to_the_required_test(self):
        (self.root / 'work.md').write_text("Keep the original input.", encoding="utf-8")
        inspect = '<tf-python id="1">print(open("build.log").read())</tf-python>'
        write = WRITE + "Implementation ready."
        test = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        agent = await self.setup_agent(["Starting."], [inspect], ["Inspected."], [write], [test], ["Done."])
        await agent.run(f"Follow work.md. Fix the build. Run `{self.cmd}` to verify.")
        self.assertEqual(agent.last_answer, "Done.")
        self.assertEqual([r.tool for r in agent.context.records], ['python', 'write', 'bash'])
        self.assertEqual(agent.context.records[-1].exit_code, 0)
        self.assertEqual((self.root / "ok.txt").read_bytes(), b"passed")
        self.assertEqual(self.answer(), "Done.")

    async def test_same_diagnostic_output_with_a_new_id_does_not_extend_a_repair(self):
        (self.root / 'work.md').write_text("Inspect the project.", encoding="utf-8")
        read = '<tf-python id="1">print("same observation")</tf-python>'
        a = await self.setup_agent(["Starting."], [read], ["Checking."], [read.replace('id="1"', 'id="2"')],
                                   ["Still checking."])
        await a.run(f"Follow work.md. Run `{self.cmd}` to verify.")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual(len(self.bodies), 5)
        self.assertEqual(len(a.context.records), 2)
        self.assertEqual(self.answer(), "")

    async def test_varying_process_output_alone_cannot_extend_the_same_missing_check(self):
        (self.root / "guide.md").write_text("Start with a diagnosis.", encoding="utf-8")
        a = await self.setup_agent(["Preparing."], ['<tf-python id="1">print("clock 1")</tf-python>'],
                                   ["Checking."], ['<tf-python id="2">print("clock 2")</tf-python>'],
                                   ["Checking again."])
        await a.run(f"Follow guide.md. Run `{self.cmd}` to verify.")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual(len(self.bodies), 5)
        self.assertEqual(self.answer(), "")

    async def test_first_failed_attempt_supplies_a_diagnosis_but_repeating_it_is_not_progress(self):
        cmd = f"{self.python} -B -m unittest missing_example"
        call = f'<tf-bash id="1" cmd="{cmd}"/>'
        agent = await self.setup_agent(["Preparing."], [call], ["Checking the diagnostic."],
                                       [call.replace('id="1"', 'id="2"')], ["Still checking."])
        await agent.run(f"Run `{cmd}` to verify.")
        self.assertEqual(agent.stopped_reason, "incomplete_response")
        self.assertEqual([r.exit_code for r in agent.context.records], [1, 1])
        self.assertEqual(len(self.bodies), 5)
        self.assertEqual(self.answer(), "")

    async def test_smaller_test_gap_does_not_consume_the_next_investigation(self):
        files = '<tf-list_files id="1"/>'
        first = f'<tf-bash id="2" cmd="{self.python} -V"/>'
        read = '<tf-read id="3" path="test_build.py" />'
        second = f'<tf-bash id="4" cmd="{self.cmd}"/>'
        a = await self.setup_agent([files], ["Checking."], [first], ["First check passed."],
                                   [read], ["Read the second check."], [second], [FIXED])
        await a.run(f"运行 `{self.python} -V` 验收。运行 `{self.cmd}` 验收。")
        self.assertEqual(self.answer(), FIXED)
        self.assertNotIn("receipt:1", self.bodies[4]["messages"][-1]["content"])
        self.assertIn("receipt:3", self.bodies[6]["messages"][-1]["content"])
        self.assertEqual([r.tool for r in a.context.records], ["list_files", "bash", "read", "bash"])

    async def test_two_checks_allow_repair_of_only_the_unsatisfied_one(self):
        cmds = [self.python + " -V", self.cmd]
        first, second = [f'<tf-bash id="{i}" cmd="{cmd}" />' for i, cmd in enumerate(cmds, 1)]
        agent = await self.setup_agent(["Done."], [first], ["Done."], [second], ["Verified."])
        await agent.run(f"用 `{cmds[0]}` 验收。确保 `{self.cmd}` 通过。")
        self.assertEqual(agent.last_answer, "Verified.")
        self.assertEqual([r.cmd for r in agent.context.records], cmds)
        self.assertEqual(self.answer(), "Verified.")

    async def test_verification_in_a_sibling_folder_does_not_confirm_the_requested_project(self):
        (self.root / "other").mkdir()
        (self.root / "other" / "test_build.py").write_bytes(self.test_file.read_bytes())
        test = f'<tf-bash id="1" cwd="other" cmd="{self.cmd}" />'
        agent = await self.setup_agent([test], [SUCCESS], [test.replace('other', '.').replace('"1"', '"2"')], [FIXED])
        await agent.run(f"Run `{self.cmd}` to verify.")
        self.assertEqual(agent.last_answer, FIXED)
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual([r.path for r in agent.context.records], ["other", "."])

    async def test_a_failed_verification_cannot_be_certified_with_text_alone(self):
        cmd = f"{self.python} -B -m unittest not_a_real_test"
        agent = await self.setup_agent([f'<tf-bash id="1" cmd="{cmd}" />'], [SUCCESS], ["All green."])
        await agent.run(f"确保 `{cmd}` 通过。")
        self.assertEqual(agent.stopped_reason, "incomplete_response")
        self.assertIn("exit_code=1", agent.last_error)
        self.assertIsNone(agent.last_answer)
        self.assertNotIn(SUCCESS, self.answer())
        self.assertEqual(len(agent.context.records), 1)

    async def test_verify_command_does_not_request_another_approval_after_denial(self):
        test = '<tf-bash id="1" cmd="python -V" />'
        agent = await self.setup_agent([test], ["Not run."], security={"approval_mode": "request_all"})
        agent.approval_handler = AsyncMock(return_value=False)
        await agent.run("用 `python -V` 验收。")
        self.assertEqual(agent.stopped_reason, "delivery_verification_failed")
        self.assertEqual(len(self.bodies), 2)
        agent.approval_handler.assert_awaited_once()
        self.assertIsNone(agent.last_answer)

    async def test_a_later_write_does_not_reopen_a_denied_verification(self):
        check = f'<tf-bash id="1" cmd="{self.cmd}" />'
        a = await self.setup_agent([check], [WRITE + "Saved."], ["Done."],
                                   security={"approval_mode": "request_all"})
        a.approval_handler = AsyncMock(side_effect=lambda name, args: name != "bash")
        await a.run(f"Run `{self.cmd}` to verify.")
        self.assertEqual(self.out.read_bytes(), b"passed")
        self.assertEqual([r.status for r in a.context.records], ["failed", "success"])
        self.assertEqual(len(self.bodies), 2)
        self.assertEqual(a.stopped_reason, "delivery_verification_failed")

    async def test_guide_reproduction_sample_and_cancelled_tests_do_not_request_commands(self):
        (self.root / "rules.md").write_text("Ensure `npm test` passes.", encoding="utf8")
        for task in ("Follow rules.md.", "Do not run `npm test` to verify.", "先用 `npm test` 复现问题。",
                     "Can you explain how to run `npm test` to verify?", "Example.\n```\nEnsure `npm test` passes.\n```"):
            with self.subTest(task=task):
                agent = await self.setup_agent(["Ready."])
                await agent.run(task)
                self.assertEqual(agent.last_answer, "Ready.")
                self.assertFalse(agent.context.records)
        agent = await self.setup_agent(["Starting."], ["Stopped."])
        agent.steering_source = steering("取消验收。")
        await agent.run("确保 `npm test` 通过。")
        self.assertEqual(agent.last_answer, "Stopped.")
        self.assertFalse(agent.context.records)


class DeliveryReceiptTests(DecisionFixture):
    async def test_an_id_inside_another_row_or_in_unchanged_context_cannot_bind_the_answer(self):
        for index, excerpt in enumerate(("P-10,draft", "P-10,root,open,Other\nC-2,P-10,draft")):
            name = f"items-{index}.csv"
            data = "id,parent,status,name\nP-10,root,open,Other\nC-2,P-10,draft,Right\n"
            (self.root / name).write_bytes(data.encode())
            a = await self.setup_agent([f'<tf-read id="1" path="{name}"/>'],
                [f'<tf-edit id="2" path="{name}"><old>{excerpt}</old>'
                 f'<new>{excerpt.replace("draft", "sent")}</new></tf-edit>Right'])
            await a.run("Update the child record for P-10. Return only the name.")
            self.assertEqual(a.last_answer, "Right")
            self.assertEqual(len(self.bodies), 2)

    async def test_a_newly_committed_version_can_have_a_second_independent_conflict(self):
        def peer(e):
            if e["type"] == "tool_completed" and e['tool'] == "write":
                self.out.write_bytes(b"peer-" + e['id'].encode())
        a = await self.setup_agent([WRITE + "First."], ['<tf-read id="3" path="ok.txt"/>'],
                                   ['<tf-write id="4" path="ok.txt">revision two</tf-write>Second.'],
                                   ['<tf-read id="5" path="ok.txt"/>'], [FIXED], on_event=peer)
        await a.run("Finish the work.")
        self.assertEqual(a.last_answer, FIXED)
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(self.out.read_bytes(), b"peer-4")
    async def test_scalar_from_a_uniquely_addressed_edited_row_uses_the_verified_version(self):
        for index, (sep, ext, prompt, header, reply) in enumerate([
            ("\t", "tsv", "调整 P-95 的组别。只答该项的工号。", "编号\t组别\t工号", "X-09"),
            (",", "csv", "Move P-95 to team B. Reply with only the name.", "id,team,name", "Ada, West"),
        ]):
            with self.subTest(ext=ext):
                path = f"team.{ext}"
                old = sep.join(["P-95", "A"])
                new = sep.join(["P-95", "B"])
                data = header + "\r\n" + old + sep + ('"Ada, West"' if index else reply) + "\r\n"
                target = self.root / path
                target.write_bytes(data.encode("utf-8-sig"))
                agent = await self.setup_agent(
                    [f'<tf-read id="1" path="{path}"/>'],
                    [f'<tf-edit id="2" path="{path}"><old>{old}</old><new>{new}</new></tf-edit>Other'],
                    [reply])
                await agent.run(prompt)
                self.assertEqual(self.answer(), reply)
                self.assertEqual(agent.last_answer, reply)
                self.assertEqual([r.tool for r in agent.context.records], ["read", "edit"])
                self.assertEqual(target.read_bytes(), data.replace(old, new).encode("utf-8-sig"))
                self.assertIn("表格", self.bodies[-1]["messages"][-1]["content"])

    async def test_an_edited_cell_is_not_its_old_value(self):
        path = self.root / "stock.tsv"
        path.write_bytes("code\t物料号\nP-10\tC44\n".encode())
        a = await self.setup_agent(['<tf-read id="1" path="stock.tsv"/>'],
            ['<tf-edit id="2" path="stock.tsv"><old>P-10\tC44</old><new>P-10\tC55</new></tf-edit>C44'],
            ["C55"])
        await a.run("更新 P-10。只回复现在的物料号。")
        self.assertEqual(self.answer(), "C55")
        self.assertEqual(len(self.bodies), 3)

    async def test_ambiguous_table_or_prior_value_does_not_create_an_answer_key(self):
        for i, (header, body, task) in enumerate([
            ("id,count,name", "P-93,1,Jo\nP-93,2,Sam", "Edit P-93. Return only the name."),
            ("id,name,name", "P-93,1,Jo", "Edit P-93. Return only the name."),
            ("id,count,name", "P-93,1,Jo", "Edit P-93. Return only the original name."),
            ("id,count,name", "P-93,1,Jo", "Edit P-930. Return only the name."),
            ("id,count,name", "P-93,1,Jo\nP-94,3,Sam", "Edit P-93. Return only P-94's name."),
            ("id,count,name", "P-93,1,Jo", "Edit P-93. Return only the team name."),
        ]):
            with self.subTest(task=task):
                f = f"table{i}.csv"
                (self.root / f).write_bytes((header + "\n" + body + "\n").encode())
                a = await self.setup_agent([f'<tf-read id="1" path="{f}"/>'],
                    [f'<tf-edit id="2" path="{f}"><old>P-93,1</old><new>P-93,4</new></tf-edit>Old'])
                await a.run(task)
                self.assertEqual(self.answer(), "Old")
                self.assertEqual(len(self.bodies), 2)

    async def test_postcheck_does_not_read_a_protected_config_or_repeat_a_committed_write(self):
        a = await self.setup_agent(['<tf-write id="1" path="config.json">{}</tf-write>' + SUCCESS])
        await a.run("Save settings.")
        self.assertEqual((self.root / "config.json").read_bytes(), b"{}")
        self.assertEqual(a.stopped_reason, "delivery_verification_failed")
        self.assertEqual([(r.tool, r.status) for r in a.context.records], [("write", "success")])
        self.assertIn("unverified", a.last_error)
        self.assertNotIn(SUCCESS, self.answer())
        self.assertEqual(len(self.bodies), 1)

    async def test_revoked_read_access_cannot_turn_a_written_file_into_an_unchecked_success(self):
        def changed(event):
            if event["type"] == "tool_completed" and event["tool"] == "write":
                a.executor.allowed_paths = [str(self.root / "other")]

        a = await self.setup_agent([WRITE + SUCCESS], on_event=changed)
        await a.run("Create ok.txt.")
        self.assertEqual(a.stopped_reason, "delivery_verification_failed")
        self.assertIn("ok.txt", a.last_error)
        self.assertIsNone(a.last_answer)
        self.assertNotIn(SUCCESS, self.answer())
        self.assertEqual(len(self.bodies), 1)

    async def test_resume_of_an_interrupted_write_rechecks_its_bytes_without_replaying_it(self):
        first = await self.setup_agent([WRITE + '<tf-read id="2" path="build.log" />'], max_run_turns=1)
        await first.run("Finish the build.")
        self.assertEqual(first.stopped_reason, "max_run_turns")
        self.out.write_bytes(b"review")
        second = await self.setup_agent([SUCCESS], ['<tf-read id="3" path="ok.txt" />'], [FIXED])
        second.load_snapshot(first.to_snapshot())
        await second.run("继续。")
        self.assertEqual(second.last_answer, FIXED)
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(self.out.read_bytes(), b"review")
        self.assertEqual([r.tool for r in second.context.records], ["write", "read", "read"])

    async def test_steering_retires_an_unverified_claim_before_persisting_the_answer(self):
        agent = await self.setup_agent([WRITE + SUCCESS], [FIXED])

        agent.steering_source = steering("Keep it local.")
        await agent.run("Create ok.txt.")
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual([m["content"] for m in agent.messages if m.get("_thinkflow_rejected")], [SUCCESS])

    async def test_steering_can_release_a_file_after_an_earlier_script(self):
        script = '<tf-python id="1">print(42)</tf-python>'
        agent = await self.setup_agent([script], [WRITE + "Saved."])
        agent.steering_source = steering("Review passed.")
        await agent.run("Only update ok.txt after review.")
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(agent.last_answer, "Saved.")

    async def test_an_unwritable_destination_does_not_prompt_for_a_policy_violation(self):
        a = await self.setup_agent(["Permission denied."], security={'write_roots': ['allowed']})
        await a.run("Create outside.txt.")
        self.assertEqual(a.last_answer, "Permission denied.")
        self.assertEqual(len(self.bodies), 1)

    async def test_an_explicit_resume_preserves_missing_outputs_and_reply_shape(self):
        a = await self.setup_agent(["Done."], max_auto_continues=0)
        await a.run("Create ok.txt. Return only JSON with keys id and state.")
        b = await self.setup_agent(['{"id":1,"state":"ok"}'], [WRITE + 'Done.'],
                                   ['{"id":1,"state":"ok"}'])
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(b.last_answer, '{"id":1,"state":"ok"}')
        self.assertEqual(self.out.read_bytes(), b'passed')
        self.assertEqual(len(self.bodies), 3)

    async def test_cancelled_older_request_cannot_erase_a_later_frozen_input_on_resume(self):
        self.out.write_bytes(b'draft')
        cmd = """<tf-python id="1">from pathlib import Path
Path("ok.txt").write_bytes(b'early')</tf-python>"""
        a = await self.setup_agent(["Starting."], [cmd], max_run_turns=2)
        a.steering_source = steering("取消原任务，不要修改 ok.txt，运行生成器。")
        await a.run("创建 other.txt。")
        state = a.to_snapshot()
        self.assertTrue(state["delivery"]["frozen"])
        b = await self.setup_agent(["Done."])
        b.load_snapshot(state)
        await b.run("继续。")
        self.assertEqual(b.stopped_reason, "delivery_verification_failed")
        self.assertIn("ok.txt", b.last_error)
        self.assertIsNone(b.last_answer)
        self.assertEqual(self.answer(), "")

    async def test_post_correction_output_version_survives_a_status_question(self):
        a = await self.setup_agent(["Starting."], [WRITE + '<tf-read id="3" path="build.log"/>'],
                                   max_run_turns=2)
        a.steering_source = steering("取消原任务，创建 ok.txt。")
        await a.run("创建 other.txt。")
        b = await self.setup_agent(["In progress."])
        b.load_snapshot(a.to_snapshot())
        await b.run("进度如何？")
        self.assertEqual(b.last_answer, "In progress.")
        self.out.write_bytes(b"peer")
        c = await self.setup_agent(["Done."], ['<tf-read id="4" path="ok.txt"/>'], [FIXED])
        c.load_snapshot(b.to_snapshot())
        await c.run("继续。")
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(self.out.read_bytes(), b"peer")

    async def test_an_interrupted_generator_cannot_lose_its_pre_run_baseline(self):
        self.out.write_bytes(b'draft')
        cmd = """<tf-python id="1">from pathlib import Path
Path("ok.txt").write_bytes(b'early')</tf-python>"""
        a = await self.setup_agent([cmd], max_run_turns=1)
        await a.run("Do not update ok.txt until approval. Run the generator.")
        b = await self.setup_agent(["Done."])
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(b.stopped_reason, "delivery_verification_failed")
        self.assertIn("ok.txt", b.last_error)
        self.assertIsNone(b.last_answer)

    async def test_a_preamble_before_the_last_action_is_not_an_answer_field(self):
        result = '{"id":1,"state":"ok"}'
        a = await self.setup_agent(["Checking.\n"+WRITE+result])
        await a.run("Return only JSON with keys id and state.")
        self.assertEqual(a.last_answer, result)
        self.assertEqual(self.answer(), result)
        self.assertEqual(len(self.bodies), 1)

    async def test_recreated_missing_output_can_be_verified_after_a_peer_edit(self):
        a = await self.setup_agent(["Done."], [WRITE + SUCCESS], ['<tf-read id="3" path="ok.txt"/>'],
                                   [FIXED], on_event=self.replace_output)
        await a.run("Create ok.txt.")
        self.assertEqual(a.last_answer, FIXED)
        self.assertEqual(self.out.read_bytes(), b"review")

    async def test_a_check_can_witness_a_changed_output_through_a_relative_alias(self):
        check = '<tf-check id="3">{"path":"temp/../ok.txt","contains":"review"}</tf-check>'
        agent = await self.setup_agent([WRITE + check + FIXED], on_event=self.replace_output)
        await agent.run("Check the generated output.")
        self.assertEqual(agent.last_answer, FIXED)
        self.assertEqual(len(self.bodies), 1)

    async def test_missing_named_creation_is_checked_before_releasing_the_claim(self):
        for wire, task in [('openai', 'Please create report.json.'), ('anthropic', '请新建 report.json。')]:
            with self.subTest(wire=wire):
                path = wire + ".json"
                fixed = '<tf-write id="1" path="' + path + '">{}</tf-write>' + FIXED
                agent = await self.setup_agent([SUCCESS], [fixed], protocol=wire)
                await agent.run(task.replace("report.json", path))
                self.assertEqual((self.root / path).read_bytes(), b'{}')
                self.assertEqual(agent.last_answer, FIXED)
                self.assertEqual(self.answer(), FIXED)
                self.assertIn("missing", json.dumps(self.bodies[1]))
                self.assertEqual(len(self.bodies), 2)

    async def test_questions_conditions_examples_and_readonly_do_not_require_writes(self):
        for task in ("How to create report.json?", "Create report.json if tests fail.",
                     "请说明如何创建 report.json。", "若检查未通过，才创建 report.json。",
                     "Note the example.\n```text\nCreate report.json.\n```"):
            with self.subTest(task=task):
                agent = await self.setup_agent(["Skipped."])
                await agent.run(task)
                self.assertEqual(agent.last_answer, "Skipped.")
        agent = await self.setup_agent(["Read-only."], security={"profile": "read-only"})
        await agent.run("Create report.json.")
        self.assertEqual(agent.last_answer, "Read-only.")

    async def test_questions_after_progress_are_not_hidden_by_delivery_checks(self):
        question = "Which target?"
        first = WRITE + tag(3, "update_plan", plan(status="blocked")) + question
        agent = await self.setup_agent([first])
        await agent.run("Create next.json.")
        self.assertEqual(agent.stopped_reason, "awaiting_input")
        self.assertIn(question, self.answer())
        self.assertEqual(len(self.bodies), 1)

    async def test_only_explicit_json_key_lists_require_an_exact_object(self):
        correct = '{"cost":42,"sku":"x"}'
        for index, (task, wrong) in enumerate([
            ("最后只回复包含 cost 和 sku 的 JSON 对象。", '{"cost":42,"sku":"x","extra":0}'),
            ("Reply with only a JSON object with keys cost and sku.", '{"cost":42}'),
            ("仅输出含 `cost`、`sku` 的 JSON 对象。", '{"sku":"x","cost":40,"cost":42}'),
            ("Return only JSON with the keys cost, sku.", '```json\n' + correct + '\n```'),
        ]):
            with self.subTest(task=task):
                write = WRITE.replace("ok.txt", f"work-{index}")
                agent = await self.setup_agent([write + wrong], [correct])
                await agent.run(task)
                self.assertEqual(self.answer(), correct)
                self.assertEqual(agent.last_answer, correct)
                self.assertEqual([r.tool for r in agent.context.records], ["write"])
                self.assertEqual(len(self.bodies), 2)
                self.assertNotIn("_thinkflow_rejected", json.dumps(self.bodies[1]))
                self.assertEqual([m['content'] for m in agent.messages if m.get('_thinkflow_rejected')], [wrong])

    async def test_json_is_not_an_implicit_mode_or_a_global_retry(self):
        for task in ("Explain JSON.", "Show JSON with room for additional keys.",
                     "请说明这个示例。\n> 最后只回复包含 a 和 b 的 JSON 对象。"):
            agent = await self.setup_agent(["Prose."])
            await agent.run(task)
            self.assertEqual(agent.last_answer, "Prose.")
        agent = await self.setup_agent(["bad"], ["bad again"], ["Next."])
        await agent.run("最后只回复包含 a 和 b 的 JSON 对象。")
        self.assertEqual(agent.stopped_reason, "incomplete_response")
        self.assertEqual(self.answer(), "")
        await agent.run("Then explain.")
        self.assertEqual(agent.last_answer, "Next.")

    async def test_scalar_repair_keeps_the_write_and_only_delivers_the_checked_answer(self):
        for i, (request, wrong, right) in enumerate([
            ("最后只答表达式的整数结果。", "计算结果如下\n\n-18", "-18"),
            ("请只回复总价，以分为单位。", "120, 3850", "3850"),
            ("完成了吗？只需回复负责人的姓名。", "李芷\n\n（已经完成。）", "李芷"),
            ("只回复最后采用的编号。", "编号：B-71", "B-71"),
            ("Reply with only the new count.", "There are 23.", "23"),
            ("Return just the new owner's name.", "Done.\n\nAda West", "Ada West"),
            ("Reply with the tag alone.", "Saved.\n\nv1.2.0", "v1.2.0"),
        ]):
            with self.subTest(request=request):
                agent = await self.setup_agent([WRITE.replace("ok.txt", f"{i}.txt") + wrong], [right])
                await agent.run(request)
                self.assertEqual(agent.last_answer, right)
                self.assertEqual(self.answer(), right)
                self.assertEqual(len(self.bodies), 2)
                self.assertEqual([r.tool for r in agent.context.records], ["write"])
                self.assertEqual((self.root / f"{i}.txt").read_bytes(), b'passed')
                self.assertEqual([m["content"] for m in agent.messages if m.get("_thinkflow_rejected")], [wrong])

    async def test_minor_unit_answer_requires_the_verified_scale_on_both_protocols(self):
        source = "public static final int LIMIT_FEN = 10400;\npublic static final int OTHER_FEN = 2100;"
        code = "public static final int LIMIT_FEN = 8325;\npublic static final int OTHER_FEN = 500;"
        pairs = [dict(old_text=a, new_text=b) for a, b in zip(source.splitlines(), code.splitlines())]
        for use_native in (False, True):
            path = "Plan.java"
            (self.root / path).write_text(source, encoding="utf-8")
            read = '<tf-read id="1" path="Plan.java"/>'
            body = "".join("<old>{old_text}</old><new>{new_text}</new>".format(**part) for part in pairs)
            edit = f'<tf-edit id="2" path="{path}">{body}</tf-edit>'
            streams = [[read], [edit + "83.25"], ["8325"]]
            if use_native:
                streams = [{"tool_calls": [native("read-a", "read", path=path)]},
                           {"tool_calls": [native("set-a", "edit", path=path, edits=pairs)]},
                           ["83.25"], ["8325"]]
            a = await self.setup_agent(*streams, enable_native_tools=use_native)
            await a.run("把额度改成 83.25 元，手续费改成 5 元。最后只答额度的分值。")
            self.assertEqual(a.last_answer, "8325")
            self.assertEqual(self.answer(), "8325")
            self.assertEqual([r.tool for r in a.context.records], ["read", "edit"])
            self.assertEqual((self.root / path).read_text(encoding="utf-8"), code)

    async def test_ordinary_unit_conversion_never_selects_an_answer_from_a_sentence(self):
        for filename, content, user, raw, final in (
            ("store.json", '{"minCents": 6200}', "Set the minimum to $62. Return only the minimum in cents.", "62", "6200"),
            ("time.py", "TIMEOUT_MS = 4200", "超时改为 4.2 秒。只答超时，以毫秒为单位。", "4.2", "4200"),
            ("load.js", "const maxGrams = 14000;", "限重改成 14 公斤。只答限重的克数。", "14", "14000"),
        ):
            a = await self.setup_agent([f'<tf-write id="1" path="{filename}">{content}</tf-write>' + raw], [final])
            await a.run(user)
            self.assertEqual(self.answer(), final)
            self.assertEqual([r.tool for r in a.context.records], ["write"])

    async def test_equal_amounts_unrelated_literals_and_calculations_do_not_prove_a_scale(self):
        for i, (body, task) in enumerate([
            ('{"totalFen":6400,"feeFen":64}', "限额改为 64 元。只答手续费的分值。"),
            ('{"total":6400}', "限额改为 64 元。只答手续费的分值。"),
            ('{"totalFen":6400}', "订单金额 64 元，按计费规则计算折扣。只答折扣的分值。"),
            ('{"totalFen":6400}', "限额改为 64 元。只答原来的分值。"),
            ('{"totalFen":6400}', "记录学员成绩。只答竞赛分值。"),
        ]):
            a = await self.setup_agent([f'<tf-write id="1" path="p{i}.json">{body}</tf-write>64'])
            await a.run(task)
            self.assertEqual(a.last_answer, "64")
            self.assertEqual(len(self.bodies), 1)

    async def test_explicit_top_level_json_key_uses_only_the_delivered_value(self):
        for i, (body, task, expected) in enumerate([
            ('{"编号":"X19","组名":"组1"}', "新建 p0.json。只答 p0.json 的编号。", "X19"),
            ('{"tag":"west"}', "Create p1.json. Reply with only the tag.", "west"),
            ('{"组":{"编号":"X19"}}', "新建 p2.json。只答 p2.json 的编号。", "X03"),
            ('{"编号":"X19","编号":"X20"}', "新建 p3.json。只答 p3.json 的编号。", "X03"),
            ('{"编号":"X19"}', "新建 p4.json。只答之前的编号。", "X03"),
        ]):
            a = await self.setup_agent([f'<tf-write id="1" path="p{i}.json">{body}</tf-write>X03'], [expected])
            await a.run(task)
            self.assertEqual(a.last_answer, expected)
            self.assertEqual([r.tool for r in a.context.records], ["write"])

    async def test_finding_a_different_kind_of_reply_defect_allows_one_independent_fix(self):
        a = await self.setup_agent(['<tf-write id="1" path="p.json">{"编号":"X19"}</tf-write>编号：X03'],
                                   ["X03"], ["X19"])
        await a.run("新建 p.json。只答 p.json 的编号。")
        self.assertEqual(self.answer(), "X19")
        self.assertEqual(len(a.context.records), 1)
        b = await self.setup_agent(['<tf-write id="1" path="fee.py">LIMIT_FEN = 8325</tf-write>83.25'],
                                   ["8325 分"], ["8325"])
        await b.run("把额度改成 83.25 元。最后只答额度的分值。")
        self.assertEqual(b.last_answer, "8325")
        self.assertEqual(len(b.context.records), 1)
        c = await self.setup_agent(['<tf-write id="1" path="box.json">{"编号":"X19"}</tf-write>编号：X03'],
                                   ["X03"], ["编号：X03"], ["X03"])
        await c.run("新建 box.json。只答 box.json 的编号。")
        self.assertEqual(c.stopped_reason, "incomplete_response")
        self.assertEqual(len(self.bodies), 3)
        self.assertIsNone(c.last_answer)

    async def test_same_minor_amount_anywhere_in_the_verified_output_prevents_a_unit_guess(self):
        for name, body in (
            ("nested.json", '{"limitFen":6400,"fees":{"feeFen":64}}'),
            ("typed.py", "LIMIT_FEN = 6400\nFEE_FEN: int = 64"),
            ("noted.py", "LIMIT_FEN = 6400\nFEE_FEN = 64  # 手续费"),
            ("prior.py", "LIMIT_FEN = 6400\nFEE_FEN = 64"),
        ):
            a = await self.setup_agent([f'<tf-write id="1" path="{name}">{body}</tf-write>64'])
            await a.run("限额改为 64 元。只答手续费的分值。")
            self.assertEqual(a.last_answer, "64")
            self.assertEqual(len(self.bodies), 1)

    async def test_duration_and_unit_answers_must_be_single_numbers(self):
        for task, wrong, right in [
            ("最后只答新的截单分钟数。", "新的截单分钟数是 1065。", "1065"),
            ("只回复总耗时，以毫秒为单位。", "总计 14.3 毫秒。", "14.3"),
            ("只答剩余分钟数，用整数。", "还有 20 分钟。", "20"),
        ]:
            a = await self.setup_agent([wrong], [right])
            await a.run(task)
            self.assertEqual(a.last_answer, right)
            self.assertEqual(self.answer(), right)
            self.assertIn("不带单位", json.dumps(self.bodies[1], ensure_ascii=False))

    async def test_reply_layout_in_the_same_or_later_clause_takes_precedence(self):
        for task, text in [
            ("只答剩余分钟数，用整数，带单位。", "20 分钟"),
            ("只答带单位的剩余分钟数，用整数。", "20 分钟"),
            ("只答总耗时，以毫秒为单位，保留单位。", "14.3 毫秒"),
            ("只答超时秒数，用逗号分隔。", "10, 20"),
            ("只答截单分钟数，按行输出。", "1065\n1125"),
            ("只答每条任务的分钟数。", "10\n20"),
            ("只答各阶段的超时秒数，用整数。", "60，90"),
            ("只答全部工单的等待天数。", "2、5"),
            ("只答这 3 组测试的耗时，以毫秒为单位。", "15、17、24"),
            ("只答最小/最大分钟数。", "4/16"),
        ]:
            with self.subTest(task=task):
                a = await self.setup_agent([text])
                await a.run(task)
                self.assertEqual(self.answer(), text)
                self.assertEqual(len(self.bodies), 1)

    async def test_integer_is_a_requested_format_not_a_word_in_the_question(self):
        for task in ("最后只答非整数分钟数。", "只答该整数对应的耗时，以毫秒为单位。", "只答除以整数后的秒数。"):
            with self.subTest(task=task):
                a = await self.setup_agent(["14.3"])
                await a.run(task)
                self.assertEqual(a.last_answer, "14.3")
        for task in ("只答续费分值，用整数表示。", "只答剩余分钟数，用整数即可。", "只答秒数，用整数输出。",
                     "最后只答一个整数。源表用逗号分隔。"):
            with self.subTest(task=task):
                a = await self.setup_agent(["1.5"], ["2"])
                await a.run(task)
                self.assertEqual(self.answer(), "2")

    async def test_cell_evidence_has_to_match_the_requested_representation(self):
        for unit in (" 分钟", ""):
            path = self.root / "schedule.csv"
            path.write_bytes(("id,分钟数\nA1,10" + unit + "\n").encode())
            old, new = "A1,10" + unit, "A1,20" + unit
            edit = f'<tf-edit id="2" path="schedule.csv"><old>{old}</old><new>{new}</new></tf-edit>'
            a = await self.setup_agent(['<tf-read id="1" path="schedule.csv"/>'],
                                       [edit + ("20 分钟" if unit else "21")], ["20"])
            await a.run("把 A1 的时长改为 20 分钟。最后只答 A1 的分钟数。")
            self.assertEqual(self.answer(), "20")
            self.assertEqual([r.tool for r in a.context.records], ["read", "edit"])
            self.assertEqual(path.read_bytes(), ("id,分钟数\n" + new + "\n").encode())

    async def test_number_lists_in_the_question_do_not_cancel_a_scalar_result(self):
        for task, text, answer in [
            ("最后只答营业从 500 到 600，预约分别是 550 到 590、510 到 570 的剩余空闲分钟数，用整数。",
             "空闲为 500 到 510 和 590 到 600。\n\n20", "20"),
            ("只答分值分别为 12、14、18 的平均值，用整数表示。", "合计 44，四舍五入后为 15。", "15"),
            ("只答开始时间为 12，结束时间为 40 的时长，以秒为单位。", "时长 28 秒。", "28"),
        ]:
            with self.subTest(task=task):
                a = await self.setup_agent([text], [answer])
                await a.run(task)
                self.assertEqual(self.answer(), answer)
                self.assertEqual(len(self.bodies), 2)

    async def test_result_lists_and_separate_actions_survive_numbered_inputs(self):
        a = await self.setup_agent(["6，7"])
        await a.run("只答时长分别为 360、420 的两段分钟数，用整数。")
        self.assertEqual(self.answer(), "6，7")
        b = await self.setup_agent(["3"], [WRITE + "3"])
        await b.run("只答结果，创建 ok.txt，最后只答整数。")
        self.assertEqual(self.out.read_bytes(), b"passed")
        self.assertEqual(self.answer(), "3")

    async def test_a_narrower_number_can_drop_its_unit_without_replaying_work(self):
        for protocol in ("openai", "anthropic"):
            a = await self.setup_agent([WRITE.replace("ok.txt", protocol) + "超重 401 克的续费为 220 分。"],
                                       ["220 分"], ["220"], protocol=protocol)
            await a.run("最后只答超重 401 克的续费分值。")
            self.assertEqual(a.last_answer, "220")
            self.assertEqual(self.answer(), "220")
            self.assertEqual([r.tool for r in a.context.records], ["write"])
            self.assertEqual(len(self.bodies), 3)

    async def test_ambiguous_numbers_are_never_selected_or_retried_indefinitely(self):
        for before, after in [("650，7200", "7200 和 650"), ("220 分", "应收 220 分。"),
                              ("650，7200", "没有结论")]:
            a = await self.setup_agent([before], [after])
            await a.run("最后只答预览环境的新门槛，以分为单位。")
            self.assertEqual(a.stopped_reason, "incomplete_response")
            self.assertEqual(self.answer(), "")
            self.assertEqual(len(self.bodies), 2)

    async def test_explicit_reply_after_a_tool_survives_length_and_optional_prose(self):
        expected = '{"id":1,"state":"ok"}'
        for length in (False, True):
            for require in (False, True):
                with self.subTest(length=length, require=require):
                    prefix = "Checking.\n" + WRITE.replace("ok.txt", f"draft-{length}-{require}.txt")
                    scripts = ([Stream(choice({"content": prefix + expected[:8]}, "length"), "[DONE]"),
                                [expected[8:]]] if length else [[prefix + expected]])
                    agent = await self.setup_agent(*scripts, tool_protocol={"require_final_response": require})
                    await agent.run("Return only JSON with keys id and state.")
                    self.assertEqual(agent.last_answer, expected)
                    self.assertEqual(self.answer(), expected)
                    self.assertEqual(len(self.bodies), len(scripts))

    async def test_only_an_explicit_single_value_restricts_prose(self):
        for task, answer in [
            ("只回复一个整数。", "-135"),
            ("只回复调整后的数值。", "0.75"),
            ("只回答两个整数，分两行。", "3\n7"),
            ("只答设备甲与设备乙的分钟数。", "10、20"),
            ("只答甲及乙的小时数。", "1，2"),
            ("只答前后两段的秒数。", "45\n53"),
            ("只回复每个项目的姓名。", "周一\n张二"),
            ("只回复前 3 名。", "1. 张三\n2. 李四\n3. 王五"),
            ("只回复以逗号分隔的数字。", "1, 2, 3"),
            ("Return only JSON with the key count.", '{"count": 5}'),
            ("请说明如何只回答整数。", "先核对。\n再作答。"),
            ("Return only code.", "def f():\n    return 1"),
            ("Give just the first and last name.", "First: Sara\nLast: West"),
            ("Only if there is new data, reply with just the count.", "Not available."),
            ("~~~text\n只回复整数。\n~~~\n解释这个示例。", "示例要求整数。"),
        ]:
            with self.subTest(task=task):
                agent = await self.setup_agent([answer])
                await agent.run(task)
                self.assertEqual(self.answer(), answer)
                self.assertEqual(len(self.bodies), 1)

    async def test_single_json_field_and_name_are_not_interchangeable_with_free_text(self):
        for request, wrong, right in [
            ("Return only JSON with the key count.", "5", '{"count": 5}'),
            ("Reply with only a JSON object with keys count.", "5", '{"count": 5}'),
            ("只回复最后采用的编号。", "编号: B-71", "B-71"),
            ("Reply with only the new owner's name.", "The new owner's name is Ada West.", "Ada West"),
        ]:
            with self.subTest(request=request):
                a = await self.setup_agent([wrong], [right])
                await a.run(request)
                self.assertEqual(self.answer(), right)

    async def test_steering_can_retract_its_previous_single_value_instruction(self):
        for request, change in [
            ("Reply with only the count.", "Please continue, don't reply with only the count."),
            ("Reply with the tag alone.", "Don't reply with the tag alone, explain it."),
        ]:
            with self.subTest(request=request):
                agent = await self.setup_agent(["7"], ["Details.\nSeven finished."])
                agent.steering_source = steering(change)
                await agent.run(request)
                self.assertEqual(agent.last_answer, "Details.\nSeven finished.")

    async def test_user_can_revise_an_answer_condition_and_failed_repairs_stop(self):
        a = await self.setup_agent(["Wrong."], ["Still wrong."], ["Normal answer."])
        await a.run("只回复整数。")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual(self.answer(), "")
        self.assertEqual(len(self.bodies), 2)
        await a.run("给我说明一下。")
        self.assertEqual(a.last_answer, "Normal answer.")
        b = await self.setup_agent(["8"], ["分成两组。\n每组 4 人。"])
        b.steering_source = steering("不用只答整数了，请说明分组方式。")
        await b.run("只答整数。")
        self.assertEqual(b.last_answer, "分成两组。\n每组 4 人。")

    async def test_generator_modifying_a_reserved_file_cannot_claim_a_clean_delivery(self):
        self.out.write_bytes(b'draft')
        cmd = """<tf-python id="1">from pathlib import Path
Path("ok.txt").write_text("early", encoding="utf8")</tf-python>"""
        agent = await self.setup_agent([cmd], [SUCCESS])
        await agent.run("Do not update ok.txt until approval. Run the generator.")
        self.assertEqual(self.out.read_bytes(), b"early")
        self.assertEqual(agent.stopped_reason, 'delivery_verification_failed')
        self.assertIn('ok.txt', agent.last_error)
        self.assertIsNone(agent.last_answer)
        self.assertNotIn(SUCCESS, self.answer())
        self.assertEqual(len(self.bodies), 2)

    async def test_untouched_and_initially_absent_future_files_are_not_script_errors(self):
        cmd = '<tf-python id="1">print(42)</tf-python>'
        agent = await self.setup_agent([cmd], ['42'])
        await agent.run("Do not update ok.txt and build.log until approval. Run the generator.")
        self.assertEqual(agent.last_answer, '42')
        self.assertEqual(len(self.bodies), 2)
        self.assertFalse(self.out.exists())

    def replace_output(self, event):
        if event["type"] == "tool_completed" and event["tool"] == "write":
            stat = self.out.stat()
            self.out.write_bytes(b"review")
            os.utime(self.out, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    async def test_peer_replacement_requires_evidence_not_another_claim(self):
        for wire in ("openai", "anthropic"):
            with self.subTest(protocol=wire):
                target = self.root / wire
                target.mkdir()
                self.out = target / 'ok.txt'
                write = WRITE.replace('ok.txt', wire + '/ok.txt')
                agent = await self.setup_agent(
                    [write + SUCCESS], ["Still there."], protocol=wire, on_event=self.replace_output)
                await agent.run('Write a receipt.')
                self.assertEqual(self.out.read_bytes(), b"review")
                self.assertEqual(agent.stopped_reason, "incomplete_response")
                self.assertIsNone(agent.last_answer)
                self.assertEqual(self.answer(), "")
                self.assertEqual(len(self.bodies), 2)
                self.assertIn('ok.txt', agent.unfinished_request()['missing'])
                self.assertEqual([r.status for r in agent.context.records], ['success'])

    async def test_reread_allows_a_truthful_answer_without_replaying_the_write(self):
        agent = await self.setup_agent([WRITE + SUCCESS], ['<tf-read id="3" path="ok.txt"/>'],
                                       [FIXED], on_event=self.replace_output)
        await agent.run('Publish and check.')
        self.assertEqual(self.out.read_bytes(), b'review')
        self.assertEqual(agent.last_answer, FIXED)
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(agent.stopped_reason, "completed")
        self.assertEqual([r.tool for r in agent.context.records], ["write", "read"])
        self.assertIn('changed', json.dumps(self.bodies[1]))
        self.assertIn('review', json.dumps(self.bodies[2]))
        self.assertEqual(len(self.bodies), 3)

    async def test_latest_revision_of_each_output_wins_without_an_extra_request(self):
        combined = (WRITE + '<tf-append id="3" path="ok.txt">.</tf-append>'
                    '<tf-copy id="4" path="ok.txt" dest="out/new.txt"/>' + SUCCESS)
        agent = await self.setup_agent([combined])
        await agent.run('Make the files.')
        self.assertEqual(self.answer(), SUCCESS)
        self.assertEqual(agent.last_answer, SUCCESS)
        self.assertEqual(self.out.read_bytes(), b"passed.")
        self.assertEqual((self.root / "out/new.txt").read_bytes(), b"passed.")
        self.assertEqual(len(self.bodies), 1)

    async def test_final_check_runs_after_host_verification_and_obeys_budget(self):
        async def external_check():
            self.out.rename(self.root / 'moved-by-peer.txt')
        agent = await self.setup_agent([WRITE + SUCCESS], max_auto_continues=0)
        await agent.run("Mark.", check_completion=external_check)
        self.assertEqual(agent.stopped_reason, 'incomplete_response')
        self.assertIn("missing", agent.last_error)
        self.assertIsNone(agent.last_answer)
        self.assertNotIn(SUCCESS, self.answer())
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual((self.root / 'moved-by-peer.txt').read_bytes(), b'passed')

    async def test_native_and_text_in_one_frame_wait_for_the_same_file(self):
        call = native("a", path="ok.txt", content="passed")
        first = Stream(choice({'content': SUCCESS, 'tool_calls': [call]}, 'tool_calls'), '[DONE]')
        agent = await self.setup_agent(first, ["Written."], ['<tf-read id="3" path="ok.txt"/>'],
                                       [FIXED], enable_native_tools=True, on_event=self.replace_output)
        await agent.run('Publish.')
        self.assertEqual(self.out.read_bytes(), b'review')
        self.assertEqual([r.tool for r in agent.context.records], ["write", "read"])
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(agent.last_answer, FIXED)

    async def test_checked_generator_change_is_not_a_delivery_conflict(self):
        check = '<tf-check id="3">{"path":"ok.txt","contains":"review"}</tf-check>'
        agent = await self.setup_agent([WRITE + check + FIXED], on_event=self.replace_output)
        await agent.run("Check the generated output.")
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(self.out.read_bytes(), b'review')
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(agent.last_answer, FIXED)

    async def test_peer_edit_between_two_requests_is_a_new_input(self):
        agent = await self.setup_agent([WRITE + SUCCESS], ["Noted."])
        await agent.run('Mark.')
        self.out.write_bytes(b"review")
        await agent.run('Take note.')
        self.assertEqual(agent.last_answer, 'Noted.')
        self.assertEqual(len(self.bodies), 2)
        self.assertTrue(any(e['type'] == 'workspace_changed' for e in self.events))
