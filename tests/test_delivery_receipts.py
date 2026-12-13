"""A successful write is historical evidence. The delivered bytes may have changed."""
import json
import os
from unittest.mock import AsyncMock

from src import Command
from src.delivery import direct_arguments
from tests.decision_fixture import DecisionFixture, WRITE, SUCCESS, FIXED
from tests.stream_fixtures import Stream, choice, native, plan, steering, tag


class NamedVerificationTests(DecisionFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.python = "python" if os.name == "nt" else "python3"
        self.cmd = f"{self.python} -B -m unittest -q"
        self.test_file = self.root / "test_build.py"
        self.test_file.write_text("import unittest\nclass Build(unittest.TestCase):\n"
                                  "    def test_build(self): self.assertEqual(3 * 7, 21)\n", encoding="utf8")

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
