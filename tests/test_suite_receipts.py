"""Project test evidence and delivery reports for ordinary assignments."""
import os

from src import Command, ExecutionResult
from tests.decision_fixture import ProjectCheckFixture, WRITE
from tests.stream_fixtures import steering


class ProjectSuiteTests(ProjectCheckFixture):
    async def test_default_run_does_not_publish_a_test_pass_contradicted_by_its_own_receipt(self):
        failing = f'<tf-bash id="3" cmd="{self.cmd} nonexistent_test_module"/>'
        a = await self.setup_agent([WRITE + failing], ["All tests passed."], ["Tests failed during import."])
        await a.run("Prepare the project and test the change.")
        self.assertEqual(a.last_answer, "Tests failed during import.")
        self.assertNotIn("All tests passed", self.answer())
        self.assertEqual([r.tool for r in a.context.records], ["write", "bash"])
        self.assertIn("receipt:2", self.bodies[-1]["messages"][-1]["content"])
        self.assertIn("exit_code=1", self.bodies[-1]["messages"][-1]["content"])

    async def test_model_chosen_test_run_has_to_precede_no_later_package_edit(self):
        test = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([test], [WRITE + "单元测试全部通过。"],
                                   [test.replace('"3"', '"4"')], ["最新版的单元测试全部通过。"])
        await a.run("修改项目后验证。")
        self.assertEqual(self.answer(), "最新版的单元测试全部通过。")
        self.assertEqual([r.tool for r in a.context.records], ["bash", "write", "bash"])

    async def test_nested_project_receipts_match_whole_components_and_write_order(self):
        agent = await self.setup_agent()
        proof = agent._delivery
        key = agent._scope.output_path
        ctx = agent.context
        ctx.current_request = "request:1"
        paths = ("sub/work/one", "sub/two", "sub-extra/three", "应用 四/file")
        roots = (".", "sub", "sub/work", "sub-extra", "应用 四", "other")
        for i, path in enumerate(paths):
            proof.revisions[key(str(self.root / path))] = str(i)
        for i, root in enumerate(roots):
            ctx.record(Command(str(i), "bash", cmd=self.cmd, cwd=root),
                       ExecutionResult(True, "bash", exit_code=0))
            if i in (1, 2, 4):
                ctx.record(Command(str(10 + i), "copy", path=paths[3], dest=paths[{1: 0, 2: 1, 4: 2}[i]]),
                           ExecutionResult(True, "copy"))
        evidence, _ = proof._test_evidence(ctx.records, {"request:1"})
        groups = proof._suite_versions(evidence)
        self.assertEqual({t.path: edit.id if edit else None for t, edit in evidence.values()},
                         {".": "14", "sub": "12", "sub/work": None, "sub-extra": "14", "应用 四": None})
        for root, versions in groups.items():
            self.assertEqual(versions, {p: v for p, v in proof.revisions.items() if p.is_relative_to(root)})

    async def test_a_sibling_suite_cannot_hide_an_unresolved_failure_in_another_changed_package(self):
        for sub in ("red", "green"):
            folder = self.root / sub
            folder.mkdir()
            (folder / "test_build.py").write_bytes(self.test_file.read_bytes())
        writes = WRITE.replace("ok.txt", "red/file") + WRITE.replace('id="2"', 'id="4"').replace("ok.txt", "green/file")
        fail = f'<tf-bash id="5" cwd="red" cmd="{self.cmd} missing_test"/>'
        success = f'<tf-bash id="6" cwd="green" cmd="{self.cmd}"/>'
        a = await self.setup_agent([writes + fail], [success], max_run_turns=2)
        await a.run("Fix both packages and run tests.")
        self.assertEqual([r.exit_code for r in a.context.records if r.tool == "bash"], [1, 0])
        self.retire_with_read_batch(a, output="x" * 600)
        snap = a.to_snapshot()
        for claim in ("All tests passed.", "测试全部通过。", "已修复两处，测试全部通过。",
                      "验证结果：全部测试已通过。", "Fixed both packages, all tests passed."):
            with self.subTest(claim=claim):
                b = await self.setup_agent([claim], ["Green tests passed. The red package failed."])
                b.load_snapshot(snap)
                await b.run("Continue.")
                self.assertEqual(b.last_answer, "Green tests passed. The red package failed.")
                self.assertIn("receipt:3", self.bodies[-1]["messages"][-1]["content"])
        c = await self.setup_agent([success.replace('"6"', '"5000"').replace("green", "red")], ["All tests passed."])
        c.load_snapshot(snap)
        await c.run("Continue.")
        self.assertEqual(c.last_answer, "All tests passed.")
        self.assertEqual(len(self.bodies), 2)

    async def test_plain_test_request_cannot_borrow_the_only_run_from_an_untouched_neighbor(self):
        (self.root / "east").mkdir()
        (self.root / "east-extra").mkdir()
        (self.root / "east-extra/test_build.py").write_bytes(self.test_file.read_bytes())
        (self.root / "east-extra/check.py").write_bytes(b"assert 1 + 1 == 2")
        for index, invocation in enumerate((f'<tf-bash id="3" cwd="east-extra" cmd="{self.cmd}"/>',
                                             f'<tf-bash id="3" cwd="east-extra" cmd="{self.python} -B check.py"/>',
                                             '<tf-python id="3" cwd="east-extra">assert 1 + 1 == 2</tf-python>')):
            with self.subTest(call=invocation):
                write = WRITE.replace("ok.txt", f"east/out{index}")
                a = await self.setup_agent([write + invocation], max_run_turns=1)
                await a.run("Update east and run tests.")
                self.assertEqual(a.context.records[-1].exit_code, 0)
                self.retire_with_read_batch(a)
                b = await self.setup_agent(["All tests passed."], ["Tests were not run for east."])
                b.load_snapshot(a.to_snapshot())
                await b.run("Continue.")
                self.assertEqual(b.last_answer, "Tests were not run for east.")
                self.assertNotIn("All tests passed.", self.answer())

    async def test_unrelated_process_does_not_displace_a_matching_custom_check(self):
        for folder in ("pkg", "pkg-extra"):
            (self.root / folder).mkdir()
        (self.root / "pkg/check.py").write_bytes(b"from pathlib import Path\nassert Path('ok.txt').is_file()")
        check = f'<tf-bash id="3" cwd="pkg" cmd="{self.python} -B check.py"/>'
        other = '<tf-python id="4" cwd="pkg-extra">raise ValueError("another project")</tf-python>'
        a = await self.setup_agent([WRITE.replace("ok.txt", "pkg/ok.txt") + check], [other], max_run_turns=2)
        await a.run("Change pkg and run tests.")
        self.assertEqual([r.exit_code for r in a.context.records if r.tool != "write"], [0, 1])
        self.retire_with_read_batch(a)
        b = await self.setup_agent(["Pkg tests passed."])
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        self.assertEqual(b.last_answer, "Pkg tests passed.")

    async def test_custom_runners_and_test_directories_share_the_owning_project_scope(self):
        for relative in ("pkg/src", "pkg/tests", "pkg/e2e", "docs"):
            (self.root / relative).mkdir(parents=True)
        body = "from pathlib import Path\nassert any((Path(__file__).resolve().parents[1] / 'src').glob('app*'))"
        (self.root / "pkg/tests/check.py").write_text(body, encoding="utf8")
        (self.root / "pkg/e2e/test_build.py").write_bytes(self.test_file.read_bytes())
        for i, (cwd, command) in enumerate((("pkg", f"{self.python} -B tests/check.py"),
                                            ("pkg/tests", f"{self.python} -B check.py"),
                                            ("pkg/e2e", self.cmd))):
            with self.subTest(cwd=cwd):
                write = WRITE.replace("ok.txt", f"pkg/src/app{i}")
                check = f'<tf-bash id="3" cwd="{cwd}" cmd="{command}"/>'
                docs = f'<tf-touch id="4" path="docs/v{i}"/>'
                a = await self.setup_agent([write + check], [docs + "Tests passed."], ["Not verified."])
                await a.run("Update pkg and run tests.")
                self.assertEqual(a.context.original_receipt("3").exit_code, 0)
                self.assertEqual(a.last_answer, "Tests passed.")
                edit = WRITE.replace("ok.txt", f"pkg/src/late{i}")
                b = await self.setup_agent([check], [edit + "All tests passed."], ["Tests were not rerun."])
                await b.run("Change pkg and run tests.")
                self.assertEqual(b.last_answer, "Tests were not rerun.")

    async def test_two_custom_checks_keep_both_results_when_restored_after_a_long_read_batch(self):
        for name in ("a", "b"):
            (self.root / name).mkdir()
            (self.root / name / "verify.py").write_text(f"raise SystemExit({int(name == 'a')})")
        calls = [f'<tf-write id="{i}" path="{name}/app">x</tf-write>'
                 f'<tf-bash id="{i + 1}" cwd="{name}" cmd="{self.python} -B verify.py"/>'
                 for name, i in (("a", 1), ("b", 3))]
        a = await self.setup_agent(*([call] for call in calls), max_run_turns=2)
        await a.run("Update the projects and run tests.")
        self.assertEqual([r.exit_code for r in a.context.records if r.tool == "bash"], [1, 0])
        self.retire_with_read_batch(a)
        b = await self.setup_agent(["All tests passed."], ["Only B passed. A failed."])
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        self.assertEqual(b.last_answer, "Only B passed. A failed.")
        self.assertIn("receipt:2", str(self.bodies[-1]["messages"][-1]))

    async def test_denied_rerun_cannot_turn_an_old_test_into_a_current_result(self):
        a = await self.setup_agent([f'<tf-bash id="1" cmd="{self.cmd}"/>'], [WRITE], max_run_turns=2)
        await a.run("Edit and run tests.")
        a.context.current_request = "request:1"
        a.context.record(Command("3", "bash", cmd=self.cmd), ExecutionResult.refusal("bash", "Approval declined"))
        a.context.records[-1].injected = 1
        b = await self.setup_agent(["Done."], ["Tests were not rerun."])
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        self.assertEqual(b.last_answer, "Tests were not rerun.")
        self.assertEqual(len(b.context.records), 3)

    async def test_a_targeted_green_test_cannot_hide_a_different_failure_in_the_same_directory(self):
        (self.root / "test_second.py").write_bytes(self.test_file.read_bytes())
        broken = ('<tf-write id="1" path="test_first.py">import unittest\n'
                  'class A(unittest.TestCase):\n    def test_one(self): self.assertEqual(1, 0)\n</tf-write>')
        fail = f'<tf-bash id="2" cmd="{self.cmd} test_first"/>'
        green = f'<tf-bash id="3" cmd="{self.cmd} test_second"/>'
        a = await self.setup_agent([broken + fail], [green], max_run_turns=2)
        await a.run("Fix and run the tests.")
        self.assertEqual([r.exit_code for r in a.context.records if r.tool == "bash"], [1, 0])
        self.retire_with_read_batch(a, output="r" * 600)
        snap = a.to_snapshot()
        b = await self.setup_agent(["All tests passed."], ["Only the second module passed."])
        b.load_snapshot(snap)
        await b.run("Continue.")
        self.assertEqual(b.last_answer, "Only the second module passed.")
        self.assertIn("receipt:2", self.bodies[-1]["messages"][-1]["content"])
        fix = '<tf-edit id="6000" path="test_first.py"><old>1, 0</old><new>1, 1</new></tf-edit>'
        c = await self.setup_agent([fix + fail.replace('"2"', '"6001"')],
                                   [green.replace('"3"', '"6002"')], ["All tests passed."])
        c.load_snapshot(snap)
        await c.run("Continue.")
        self.assertEqual(c.last_answer, "All tests passed.")
        self.assertEqual(len(self.bodies), 3)

    async def test_root_discovery_after_a_repair_supersedes_the_old_subproject_failure(self):
        (self.root / "pkg").mkdir()
        (self.root / "pkg/__init__.py").write_bytes(b"")
        write = ('<tf-write id="1" path="pkg/test_feature.py">import unittest\n'
                 'class Feature(unittest.TestCase):\n    def test_build(self): self.assertEqual(0, 1)\n</tf-write>')
        check = f'<tf-bash id="2" cwd="pkg" cmd="{self.cmd}"/>'
        fix = '<tf-edit id="3" path="pkg/test_feature.py"><old>0, 1</old><new>1, 1</new></tf-edit>'
        a = await self.setup_agent([write + check], [fix], max_run_turns=2)
        await a.run("Fix the failing package test and verify it.")
        self.assertEqual(a.context.original_receipt("2").exit_code, 1)
        snap = a.to_snapshot()
        for suffix, expected in ((" test_build", "Only the root test passed."), ("", "All tests passed.")):
            with self.subTest(suffix=suffix):
                b = await self.setup_agent([f'<tf-bash id="4" cmd="{self.cmd}{suffix}"/>'],
                                           ["All tests passed."], ["Only the root test passed."])
                b.load_snapshot(snap)
                await b.run("Continue.")
                self.assertEqual(b.last_answer, expected)
                outcome = b.context.original_receipt("4")
                self.assertEqual(outcome.exit_code, 0)
                self.assertIn("Ran 1 test" if suffix else "Ran 2 tests", outcome.stderr)

    async def test_a_new_output_version_can_repair_a_second_premature_claim(self):
        cmd = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        claim = "Tests passed."
        a = await self.setup_agent([WRITE + claim], [cmd], [WRITE.replace("ok.txt", "guide.md").replace('"2"', '"4"') + claim],
                                   [cmd.replace('"3"', '"5"')], ["All tests passed."])
        await a.run("Edit the project and run tests.")
        self.assertEqual(self.answer(), "All tests passed.")
        self.assertEqual([r.tool for r in a.context.records], ["write", "bash", "write", "bash"])
        b = await self.setup_agent([WRITE.replace("ok.txt", "later") + claim], [claim])
        await b.run("Update and run tests.")
        self.assertEqual(b.stopped_reason, "incomplete_response")
        self.assertEqual(len(self.bodies), 2)

    async def test_a_reread_after_restart_does_not_move_a_self_selected_test_to_new_bytes(self):
        call = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + call], max_run_turns=1)
        await a.run("Edit the project, run tests and report.")
        self.retire_with_read_batch(a)
        snap = a.to_snapshot()
        for changed in (False, True):
            if changed:
                self.out.write_bytes(b"new bytes")
            b = await self.setup_agent(['<tf-read id="5000" path="ok.txt"/>'], ["Tests passed."],
                                       ["The previous version passed, the new version is untested."])
            b.load_snapshot(snap)
            await b.run("Continue.")
            self.assertEqual(len(self.bodies), 3 if changed else 2)
            self.assertEqual(b.last_answer, "The previous version passed, the new version is untested."
                             if changed else "Tests passed.")

    async def test_help_is_not_a_test_result(self):
        for i, flag in enumerate(("-h", "--help")):
            a = await self.setup_agent([WRITE.replace("ok.txt", f"help{i}.txt") +
                                        f'<tf-bash id="3" cmd="{self.cmd} {flag}"/>'],
                                       ["Tests passed."], ["Only help was displayed."])
            await a.run("Make a change and run tests.")
            self.assertEqual(a.context.records[-1].exit_code, 0)
            self.assertEqual(a.last_answer, "Only help was displayed.")

    async def test_successful_process_with_an_empty_test_suite_cannot_support_a_pass_claim(self):
        for prefix in ("ℹ", "#"):
            with self.subTest(reporter=prefix):
                a = await self.setup_agent([WRITE], max_run_turns=1)
                await a.run("Update and run tests.")
                out = f"{prefix} tests 0\n{prefix} suites 0\n{prefix} pass 0\n{prefix} fail 0\n"
                a.context.current_request = "request:1"
                a.context.record(Command("3", "bash", cmd="node --test"),
                                 ExecutionResult(True, "bash", stdout=out, exit_code=0))
                a.context.records[-1].injected = 1
                for clipped in (False, True):
                    if clipped:
                        a.context.compact_history(payload_budget=0)
                    b = await self.setup_agent(["All tests passed."], ["No tests were discovered."])
                    b.load_snapshot(a.to_snapshot())
                    await b.run("Continue.")
                    self.assertEqual(b.last_answer, "No tests were discovered.")
                    self.assertIn("receipt:2", self.bodies[-1]["messages"][-1]["content"])
                    self.assertEqual(b.context.records[-1].exit_code, 0)

    async def test_only_an_unqualified_success_claim_conflicts_with_a_failed_run(self):
        failed = f'<tf-bash id="3" cmd="{self.cmd} nonexistent_test_module"/>'
        for n, (answer, correction) in enumerate((
                ("3 tests passed, 1 failed.", False),
                ("3 个测试通过，另有 1 个失败。", False),
                ("An earlier build was slow. All tests passed.", True),
                ("测试全部通过。尚未覆盖 Linux。", True),
                ("单元测试通过，但还有集成测试失败。", False))):
            with self.subTest(answer=answer):
                a = await self.setup_agent([WRITE.replace("ok.txt", f"r{n}.txt") + failed],
                                           [answer], ["Tests failed."])
                await a.run("Edit and verify.")
                self.assertEqual(a.last_answer, "Tests failed." if correction else answer)
                self.assertEqual([r.tool for r in a.context.records], ["write", "bash"])

    async def test_a_version_probe_does_not_substitute_for_test_evidence(self):
        version = f'<tf-bash id="3" cmd="{self.python} -V"/>'
        failed = f'<tf-bash id="4" cmd="{self.cmd} nonexistent_test_module"/>'
        for n, extra in enumerate(("", failed)):
            with self.subTest(failed=bool(extra)):
                steps = [[WRITE.replace("ok.txt", f"v{n}.txt") + (extra or version)]]
                if extra:
                    steps.append([version])
                a = await self.setup_agent(*steps, ["Tests passed."], ["No passing test run."])
                await a.run(f"Edit and run the tests. Run `{self.python} -V` to verify.")
                self.assertEqual(a.last_answer, "No passing test run.")
                self.assertEqual([r.tool for r in a.context.records], ["write", "bash"] + ["bash"] * n)

    async def test_a_factual_limitation_or_a_different_package_is_not_a_false_pass_claim(self):
        for n, answer in enumerate(("旧版本测试全部通过，修改后未复验。", "Tests failed.", "尚未执行测试。")):
            a = await self.setup_agent([f'<tf-bash id="1" cmd="{self.cmd}"/>'],
                                       [WRITE.replace("ok.txt", f"out{n}.txt") + answer])
            await a.run("Check and edit.")
            self.assertEqual(a.last_answer, answer)
            self.assertEqual(len(self.bodies), 2)
        (self.root / "sibling").mkdir()
        b = await self.setup_agent([f'<tf-bash id="1" cmd="{self.cmd}" cwd="sibling"/>'],
                                   [WRITE + "Sibling tests passed."])
        await b.run("Verify sibling, then change the root marker.")
        self.assertEqual(b.last_answer, "Sibling tests passed.")

    async def test_plain_test_requests_need_an_actual_run_or_a_factual_explanation(self):
        check = f'<tf-bash id="4" cmd="{self.cmd}"/>'
        for i, (task, premature) in enumerate((
                ("修完跑一下测试。", "已修改。接下来我会跑测试。"),
                ("修改项目，然后运行单元测试。", "完成了。"),
                ("Make this change and run the tests.", "Done."),
                ("Please run tests.", "All tests passed."))):
            with self.subTest(task=task):
                write = WRITE.replace("ok.txt", f"out{i}") if i != 3 else ""
                a = await self.setup_agent([write + premature], [check], ["Verified locally."])
                await a.run(task)
                self.assertEqual(self.answer(), "Verified locally.")
                self.assertEqual([r.tool for r in a.context.records], (["write"] if write else []) + ["bash"])
                self.assertEqual(a.context.records[-1].exit_code, 0)
        for answer in ("已修改，未运行测试。", "Tests were not run because the runner is missing.",
                       "没有可用的测试。", "No tests were found.", "No passing test run.",
                       "The latest changes remain untested."):
            b = await self.setup_agent([answer])
            await b.run("Run the tests.")
            self.assertEqual(b.last_answer, answer)
            self.assertEqual(len(self.bodies), 1)

    async def test_a_completed_previous_task_cannot_supply_a_run_for_the_next_repair(self):
        previous = f'<tf-bash id="1" cmd="{self.cmd}"/>'
        a = await self.setup_agent([previous], ["Tests passed."])
        await a.run("Run tests.")
        a.compact(force=True)
        preview = "我定位到了两处缺陷。先读完整实现，确认校验逻辑。"
        b = await self.setup_agent([preview], ['<tf-read id="2" path="build.log"/>'],
                                   ['<tf-write id="3" path="fix">ok</tf-write>' + previous.replace('"1"', '"4"')],
                                   ["修改后测试通过。"])
        b.load_snapshot(a.to_snapshot())
        await b.run("独立验收发现两处缺陷。请按仓库规范修复，补上回归，完成后跑一下测试，保留已有覆盖。")
        self.assertEqual(b.last_answer, "修改后测试通过。")
        self.assertNotIn(preview, self.answer())
        self.assertEqual([r.request_ref for r in b.context.records if r.tool == "bash"], ["request:1", "request:2"])

    async def test_before_the_first_edit_a_new_inspection_can_advance_a_missing_test_once(self):
        task = "请按项目说明修复，完成后跑一下测试。"
        read = '<tf-read id="1" path="build.log"/>'
        more = '<tf-read id="2" path="test_build.py"/>'
        bad = '<tf-grep id="3">{"pattern":"sample"}extra</tf-grep>'
        save = WRITE.replace('"2"', '"4"') + f'<tf-bash id="5" cmd="{self.cmd}"/>'
        a = await self.setup_agent([read], ["准备检查测试。"], [more + bad], ["找到一个问题。"], [save], ["测试通过。"])
        await a.run(task)
        self.assertEqual(a.last_answer, "测试通过。")
        self.assertEqual([r.status for r in a.context.records], ["success", "success", "failed", "success", "success"])
        for repeat in (True, False):
            with self.subTest(same=repeat):
                again = more.replace("test_build.py", "build.log") if repeat else more
                b = await self.setup_agent([read], ["Next."], [again], ["Soon."],
                                           ['<tf-list_files id="3"/>'], ["Starting."], max_auto_continues=None)
                await b.run(task)
                self.assertEqual(b.stopped_reason, "incomplete_response")
                self.assertEqual(len(self.bodies), 4 if repeat else 6)
                self.assertEqual(self.answer(), "")

    async def test_source_investigation_can_cross_files_before_the_first_edit(self):
        # An opening progress message, one batch of source and tests, then a new entry point.
        (self.root / 'main.py').write_bytes(b'from helper import run\nrun()\n')
        batch = ('<tf-read id="1" path="build.log"/>'
                 '<tf-read id="2" path="test_build.py" offset="1" limit="1"/>')
        entry = '<tf-read id="3" path="main.py" offset="1" limit="1"/>'
        save = WRITE.replace('"2"', '"4"') + f'<tf-bash id="5" cmd="{self.cmd}"/>'
        task = "请修复交接，补齐回归，做完跑一下测试。"
        a = await self.setup_agent(["核对分支。"], [batch], ["还需核对入口。"], [entry],
                                   ["发现分叉问题。"], [save], ["已修好，测试通过。"])
        await a.run(task)
        self.assertEqual(a.last_answer, "已修好，测试通过。")
        self.assertEqual([r.tool for r in a.context.records], ["read", "read", "read", "write", "bash"])
        self.assertEqual(self.answer(), a.last_answer)

    async def test_reformatting_or_paging_one_source_cannot_keep_investigation_alive(self):
        (self.root / 'copy.py').write_bytes(self.test_file.read_bytes())
        read = '<tf-read id="1" path="test_build.py" offset="1" limit="1"/>'
        for path, offset in (('./test_build.py', 2), ('copy.py', 1)):
            with self.subTest(path=path):
                again = f'<tf-read id="2" path="{path}" offset="{offset}" limit="1"/>'
                a = await self.setup_agent(["Next."], [read], ["Read."], [again], ["More."],
                                           max_auto_continues=None)
                await a.run("请补回归，做完跑一下测试。")
                self.assertEqual(a.stopped_reason, "incomplete_response")
                self.assertEqual(self.answer(), "")

    async def test_a_new_version_after_an_edit_conflict_can_advance_a_prior_investigation(self):
        self.out.write_text("draft")

        def peer(event):
            if event["type"] == "tool_completed" and event["id"] == "1":
                self.out.write_text("updated draft")

        read = '<tf-read id="1" path="ok.txt"/>'
        edit = '<tf-edit id="2" path="ok.txt"><old>draft</old><new>ready</new></tf-edit>'
        fix = edit.replace('"2"', '"3"') + f'<tf-bash id="4" cmd="{self.cmd}"/>'
        a = await self.setup_agent(["Next."], [read], ["Reviewed."], [edit], ["Applying the fix."],
                                   [fix], ["Tests passed."], on_event=peer)
        await a.run("Fix the project and run the tests.")
        self.assertEqual(a.last_answer, "Tests passed.")
        self.assertEqual(self.out.read_text(), "updated ready")
        self.assertEqual([r.status for r in a.context.records],
                         ["success", "conflict", "success", "success", "success"])

    async def test_changing_the_spelling_of_a_source_does_not_replenish_progress(self):
        from unittest.mock import patch
        before = '<tf-read id="1" path="test_build.py" offset="1" limit="1"/>'
        after = '<tf-read id="2" path="~/test_build.py" offset="2" limit="1"/>'
        with patch.dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root)):
            a = await self.setup_agent(["Next."], [before], ["Next."], [after], ["Next."], ["Not run."])
            await a.run("Run the tests.")
        self.assertEqual([r.status for r in a.context.records], ["success", "success"])
        self.assertEqual(len(self.bodies), 5)
        self.assertEqual(a.stopped_reason, "incomplete_response")

    async def test_reopened_investigation_does_not_spend_the_same_read_twice(self):
        read = '<tf-read id="1" path="test_build.py"/>'
        a = await self.setup_agent([read], max_run_turns=1)
        await a.run("跑一下测试。")
        a.compact(force=True)
        b = await self.setup_agent(["准备检查。"], [read.replace('"1"', '"2"')], ["准备复核。"], ["未运行测试。"])
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(b.conversation.assignment_refs, ["request:1", "request:2"])
        self.assertEqual(len(self.bodies), 3)
        self.assertEqual(b.stopped_reason, "incomplete_response")

    async def test_requested_tests_precede_the_single_host_repair(self):
        run = f'<tf-bash id="1" cmd="{self.cmd}"/>'
        fix = WRITE + run.replace('"1"', '"3"')
        a = await self.setup_agent(["准备验收。"], [run], ["自测通过。"], [fix], ["已修复并复验。"])
        calls = []

        def business():
            calls.append(len(a.context.records))
            if not self.out.exists():
                return "导入样例未通过。"

        await a.run("检查能否交付，跑一下测试，有问题就修好。", check_completion=business)
        self.assertEqual(calls, [1, 3])
        self.assertEqual(a.last_answer, "已修复并复验。")
        self.assertEqual(self.answer(), a.last_answer)

    async def test_a_fresh_read_after_a_conflict_advances_the_pending_check_once(self):
        path = self.root / 'helper.txt'
        path.write_text('draft')
        edit = '<tf-edit id="4" path="helper.txt"><old>draft</old><new>ready</new></tf-edit>'
        test = f'<tf-bash id="6" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + "Next."], [edit], ["Now I can fix this."],
                                   [edit.replace('"4"', '"5"') + test], ["Tests passed."])
        await a.executor.read('helper.txt')
        path.write_text('source: draft')
        await a.run("Update the project and run the tests.")
        self.assertEqual(self.answer(), "Tests passed.")
        self.assertEqual([(r.tool, r.status) for r in a.context.records],
                         [("write", "success"), ("edit", "conflict"), ("read", "success"),
                          ("edit", "success"), ("bash", "success")])
        self.assertEqual(path.read_bytes(), b"source: ready")

    async def test_plain_continue_extends_the_tested_delivery_without_repeating_it(self):
        check = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + check], ["Tests passed."])
        await a.run("修好项目并运行测试。")
        self.assertIsNone(a.unfinished_request())
        a.compact(force=True)
        previous = a.to_snapshot()
        b = await self.setup_agent(["Tests passed."])
        b.load_snapshot(previous)
        await b.run("继续。")
        self.assertEqual(b.conversation.assignment_refs, ["request:1", "request:2"])
        self.assertEqual(self.answer(), "Tests passed.")
        self.assertEqual([r.tool for r in b.context.records], ["write", "bash"])

        c = await self.setup_agent([WRITE.replace('"2"', '"4"').replace("ok.txt", "more.txt") + "Done."],
                                   [check.replace('"3"', '"5"')], ["Tests passed again."])
        c.load_snapshot(b.to_snapshot())
        await c.run("Continue.")
        self.assertEqual(self.answer(), "Tests passed again.")
        self.assertEqual([r.tool for r in c.context.records], ["write", "bash", "write", "bash"])
        self.assertEqual(c.conversation.assignment_refs, ["request:1", "request:2", "request:3"])
        self.assertEqual(len(c._scope.revisions), 2)

        for text in ("继续。现在只介绍使用方法。", "Continue, but only explain.", "继续吗？", "请介绍测试。"):
            d = await self.setup_agent(["Here is the guide."])
            d.load_snapshot(previous)
            await d.run(text)
            self.assertEqual(d.conversation.assignment_refs, ["request:2"])
            self.assertFalse(d._scope.tests_requested)
            self.assertFalse(d._scope.revisions)
            self.assertEqual(len(self.bodies), 1)

    async def test_a_failed_project_check_needs_a_real_result_instead_of_another_progress_note(self):
        fail = f'<tf-bash id="3" cmd="{self.cmd} missing_module"/>'
        final = f'<tf-bash id="5" cmd="{self.cmd}"/>'
        task = "按规范把工具做完整。做完跑一下测试。"
        for i, preview in enumerate(("只剩一处未抛错。先看对应断言，同时补读使用说明。", "Done.",
                                     "No errors.", "0 errors.", "0 tests failed.", "0 个测试失败。",
                                     "Done, no tests failed.", "已完成，没有测试失败。", "已完成，0 个测试失败。",
                                     "已修复登录失败的问题。", "Fixed the failed check.")):
            with self.subTest(answer=preview):
                write = WRITE.replace("ok.txt", f"result{i}")
                a = await self.setup_agent([write + fail], [preview], [final], ["Tests passed."])
                await a.run(task)
                self.assertEqual(self.answer(), "Tests passed.")
                self.assertIn("exit_code=1", self.bodies[2]["messages"][-1]["content"])
                self.assertEqual([r.exit_code for r in a.context.records if r.tool == "bash"], [1, 0])
        for answer in ("测试失败，依赖缺失。", "3 项通过，1 项失败。", "Tests failed during import.",
                       "2 tests passed, 1 failed.", "The runner returned exit code 1.", "1 error during collection."):
            with self.subTest(answer=answer):
                b = await self.setup_agent([fail], [answer])
                await b.run("Run the tests.")
                self.assertEqual(self.answer(), answer)
                self.assertEqual(len(self.bodies), 2)

    async def test_a_cancelled_test_request_cannot_extend_an_unrelated_delivery(self):
        for i, correction in enumerate(("取消测试。", "取消原任务。最后只回复整数。")):
            with self.subTest(correction=correction):
                write = WRITE.replace("ok.txt", f"cancelled{i}.txt")
                a = await self.setup_agent([write + "Before."], ["7"], ["New task."])
                a.steering_source = steering(correction)
                await a.run("修改项目并运行测试。最后只回复整数。")
                self.assertEqual(a.last_answer, "7")
                self.assertFalse(a._scope.tests_requested)
                snap = a.to_snapshot()
                await a.run("继续。")
                self.assertEqual(a.conversation.assignment_refs, ["request:3"])
                self.assertEqual(a.last_answer, "New task.")
                self.assertFalse(a._scope.revisions)
                b = await self.setup_agent(["New task."])
                b.load_snapshot(snap)
                await b.run("继续。")
                self.assertEqual(b.conversation.assignment_refs, ["request:3"])
                self.assertEqual(b.last_answer, "New task.")

    async def test_a_diagnostic_page_shares_one_budget_between_stdout_and_stderr(self):
        for i, side in enumerate(("stdout", "stderr")):
            with self.subTest(larger=side):
                script = (f'<tf-python id="3">import sys\n'
                          f'print("warning", file=sys.{"stderr" if side == "stdout" else "stdout"})\n'
                          f'print("x" * 12000 + "failure-marker", file=sys.{side})</tf-python>')
                a = await self.setup_agent([WRITE.replace("ok.txt", f"dual{i}") + script], max_run_turns=1)
                await a.run("修好工程，跑测试。")
                a.compact(force=True)
                b = await self.setup_agent(["Done."], ["Done."], ["Tests were not run."])
                b.load_snapshot(a.to_snapshot())
                await b.run("继续。")
                self.assertEqual(self.answer(), "Tests were not run.")
                pages = [r for r in b.context.records if r.tool == "recall"]
                self.assertEqual({p.ref for p in pages}, {"receipt:2:stderr", "receipt:2:stdout"})
                self.assertEqual(sum(p.limit for p in pages), 8000)
                self.assertIn("failure-marker", str(self.bodies[2]["messages"][-3:]))
                self.assertIn("warning", str(self.bodies[2]["messages"][-3:]))
                self.assertEqual([r.tool for r in b.context.records[:2]], ["write", "python"])

    async def test_reporting_zero_failures_requires_a_run(self):
        for answer in ("No tests failed.", "没有测试失败。", "未发现测试失败。", "Windows is untested."):
            a = await self.setup_agent([answer], ["未运行测试。"])
            await a.run("Run tests.")
            self.assertEqual(a.last_answer, "未运行测试。")

    async def test_an_early_sample_check_cannot_finish_a_later_delivery(self):
        (self.root / "samples.py").write_text("print('fixtures OK')\n", encoding="utf8")
        sample = f'<tf-bash id="1" cmd="{self.python} -B samples.py"/>'
        final = f'<tf-bash id="5000" cmd="{self.cmd}"/>'
        for trial, first in enumerate((sample, final.replace('"5000"', '"1"'))):
            with self.subTest(trial=trial):
                write = WRITE.replace("ok.txt", f"later_{trial}.txt")
                a = await self.setup_agent([first], [write], max_run_turns=2)
                await a.run("按仓库里的规范把工具做完整，补齐测试和说明，做完跑一下测试。")
                self.retire_with_read_batch(a, output="read")
                snap = a.to_snapshot()
                preview = "现在我来运行完整的测试套件。"
                b = await self.setup_agent([preview], [final], ["测试全部通过。"])
                b.load_snapshot(snap)
                await b.run("继续。")
                self.assertEqual(b.last_answer, "测试全部通过。")
                self.assertNotIn(preview, self.answer())
                self.assertIn("receipt:1", self.bodies[1]["messages"][-1]["content"])
                self.assertEqual(b.context.records[-1].exit_code, 0)
                c = await self.setup_agent(["修改后未复验。"])
                c.load_snapshot(snap)
                await c.run("继续。")
                self.assertEqual(c.last_answer, "修改后未复验。")

    async def test_a_real_pass_followed_by_an_edit_promise_is_not_the_delivery(self):
        task = "按仓库里的规范把工具做完整，测试和使用说明也补齐，做完跑一下测试。"
        sample = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        final = f'<tf-bash id="6" cmd="{self.cmd}"/>'
        for n, preview in enumerate(("引擎已通过全部样本（含恢复）。接下来写存储层 `history`。",
                                     "样本通过，接下来我会补回归测试。",
                                     "测试通过。接下来把存储层补齐。", "已通过。现在写存储层。",
                                     "测试通过。接下来开始写存储层。",
                                     "要更新的是说明里的测试清单和计数。先取精确原文。",
                                     "Smoke tests passed. Next, I’ll implement persistence.")):
            with self.subTest(preview=preview):
                write = WRITE.replace("ok.txt", f"result{n}")
                a = await self.setup_agent([write + sample], max_run_turns=1)
                await a.run(task)
                a.compact(force=True)
                update = f'<tf-write id="5" path="guide{n}.md">usage</tf-write>'
                b = await self.setup_agent([preview], [update + final], ["文档已更新，测试通过。"])
                b.load_snapshot(a.to_snapshot())
                await b.run("继续。")
                self.assertEqual(self.answer(), "文档已更新，测试通过。")
                self.assertEqual([r.tool for r in b.context.records], ["write", "bash", "write", "bash"])
                self.assertEqual(b.context.records[-1].exit_code, 0)

    async def test_a_failed_test_with_an_explicit_fix_then_rerun_stays_open(self):
        bad = f'<tf-bash id="3" cmd="{self.cmd} nonexistent_test_module"/>'
        task = "请检查能否交付。跑一下测试，有问题就修好并补回归。"
        preview = "剩下 1 项失败是我新测试里的断言写错了。修正断言后重跑整套。"
        update = '<tf-edit id="4" path="ok.txt"><old>passed</old><new>fixed</new></tf-edit>'
        a = await self.setup_agent([WRITE + bad], [preview], [update + f'<tf-bash id="5" cmd="{self.cmd}"/>'],
                                   ["已修正并复验，测试通过。"])
        await a.run(task)
        self.assertEqual(self.answer(), "已修正并复验，测试通过。")
        self.assertEqual([r.exit_code for r in a.context.records if r.tool == "bash"], [1, 0])
        for i, tail in enumerate(("建议修正断言后重跑整套。", "修正断言后重跑整套仍有 1 项失败。",
                                  "修改后重跑了整套。", "如果继续，修正断言后重跑整套。")):
            answer = "测试失败。" + tail
            with self.subTest(tail=tail):
                b = await self.setup_agent([WRITE.replace("ok.txt", f"item{i}") + bad], [answer])
                await b.run(task)
                self.assertEqual(self.answer(), answer)

    async def test_an_edit_promise_cannot_keep_spending_the_same_result(self):
        preview = "样本通过。接下来修改接口。"
        probe = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + probe], [preview], [preview], max_auto_continues=None)
        await a.run("修好并运行测试。")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual(len(self.bodies), 3)
        self.assertEqual(self.answer(), "")
        self.assertEqual([r.tool for r in a.context.records], ["write", "bash"])

    async def test_the_user_decides_on_followups_after_a_successful_check(self):
        check = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        for i, answer in enumerate(("测试通过。下一步建议更新样例。", "测试通过。接下来可以写插件。",
                                     "测试通过。接下来修改接口吗？", "测试通过。接下来写入的数据会自动同步。",
                                     "已更新。现在修改后的接口已通过测试。", "测试通过。现在修改已同步。",
                                     "测试通过。现在修复已完成。", "Tests passed. On retry, we will update the cursor.", "测试通过。示例是“接下来写说明”。",
                                     "测试通过。建议先核对实现。", "测试通过。使用前先读源码。",
                                     "已更新文档。先看源码的位置。", "测试通过。需要您修改。先取精确原文。",
                                     "Tests passed. Next, you can update the samples.",
                                     "Tests passed. I'll add tests if you want.",
                                     "Tests passed. Next I'll suggest optional improvements.")):
            with self.subTest(answer=answer):
                a = await self.setup_agent([WRITE.replace("ok.txt", f"pass{i}") + check], [answer])
                await a.run("修好并运行测试。")
                self.assertEqual(self.answer(), answer)
                self.assertEqual(len(self.bodies), 2)

    async def test_inline_samples_do_not_verify_a_requested_test_delivery(self):
        task = "按规范做完整，把测试和使用说明也补齐，做完跑一下测试。"
        sample = '<tf-python id="3">print("114 examples OK")</tf-python>'
        cli = f'<tf-bash id="3" cmd="{self.python} -B -c &quot;print(114)&quot;"/>'
        final = f'<tf-bash id="6" cmd="{self.cmd}"/>'
        for n, (ask, probe) in enumerate(((task, sample), ("Add regression tests and run the tests.", cli))):
            with self.subTest(task=ask):
                write = WRITE.replace("ok.txt", f"result{n}")
                a = await self.setup_agent([write + probe], max_run_turns=1)
                await a.run(ask)
                self.assertEqual(a.context.records[-1].exit_code, 0)
                self.retire_with_read_batch(a)
                b = await self.setup_agent(["Done."], [final], ["Tests passed."])
                b.load_snapshot(a.to_snapshot())
                await b.run("继续。")
                self.assertEqual(self.answer(), "Tests passed.")
                self.assertEqual(b.context.records[-1].exit_code, 0)
                self.assertIn("临时", self.bodies[1]["messages"][-1]["content"])

    async def test_a_file_name_or_earlier_custom_pass_does_not_promote_a_temporary_probe(self):
        (self.root / 'tests').mkdir()
        for path in ("plain.txt", "tests/conftest.py", "test_tax.py", "billing.spec.ts"):
            with self.subTest(path=path):
                probe = '<tf-python id="3">print("only an example")</tf-python>'
                a = await self.setup_agent([WRITE.replace("ok.txt", path) + probe],
                                           ["Done."], ["只核对了样本，未运行项目测试。"])
                await a.run("做完跑一下测试。")
                self.assertEqual(self.answer(), "只核对了样本，未运行项目测试。")
        (self.root / "verify.py").write_text("assert 1 + 1 == 2")
        check = f'<tf-bash id="3" cmd="{self.python} -B verify.py"/>'
        probe = '<tf-python id="4">raise ValueError("failed after verification")</tf-python>'
        a = await self.setup_agent([WRITE + check], [probe], ["Tests passed."], ["Not rerun."])
        await a.run("Add tests and run tests.")
        self.assertEqual(a.last_answer, "Not rerun.")
        self.assertIn("receipt:3", self.bodies[-1]["messages"][-1]["content"])

    async def test_a_broken_pipeline_cannot_stand_in_for_a_direct_run(self):
        probe = f'<tf-bash id="3" cmd="{self.python} -V | thinkflow_missing_tail"/>'
        final = f'<tf-bash id="4" cmd="{self.cmd}"/>'
        a = await self.setup_agent([WRITE + probe], ["没有 tail，改用另一条命令。"], [final], ["测试通过。"])
        await a.run("实现并运行测试。")
        self.assertEqual(self.answer(), "测试通过。")
        self.assertEqual([r.status for r in a.context.records], ["success", "failed", "success"])
        self.assertIn("复合命令", self.bodies[2]["messages"][-1]["content"])

    async def test_a_progress_note_after_a_run_does_not_replace_a_requested_report(self):
        final = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        preview = "已完成引擎，测试通过，限制是暂未实现存储层。接下来写存储层。"
        ready = "已修复，测试通过。仅支持本地文件。"
        a = await self.setup_agent([WRITE + final], [preview], [ready])
        await a.run("把工具修好并运行测试。最后告诉我测试结果和剩余限制。")
        self.assertEqual(self.answer(), ready)

    async def test_a_compacted_probe_can_surface_its_diagnostic_tail_once_without_reexecution(self):
        sample = '<tf-python id="3">print("begin-marker" + "x" * 12000 + "end-marker")</tf-python>'
        a = await self.setup_agent([WRITE + sample], max_run_turns=1)
        await a.run("Update the tool and run tests.")
        a.compact(force=True)
        snapshot = a.to_snapshot()
        step = f'<tf-bash id="4" cmd="{self.cmd}"/>'
        b = await self.setup_agent(["Done."], ["Done."], [step], ["Tests passed."])
        b.load_snapshot(snapshot)
        await b.run("Continue.")
        self.assertEqual(self.answer(), "Tests passed.")
        self.assertEqual([r.tool for r in b.context.records], ["write", "python", "recall", "bash"])
        page = b.context.records[-2]
        self.assertEqual(page.ref, "receipt:2:stdout")
        self.assertGreater(page.offset, 4000)
        self.assertIn("end-marker", page.stdout)
        self.assertNotIn("begin-marker", page.stdout)
        self.assertIn("end-marker", str(self.bodies[2]["messages"][-2:]))

        c = await self.setup_agent(["Done."], ["Done."], ["Done."], max_auto_continues=None)
        c.load_snapshot(snapshot)
        await c.run("Continue.")
        self.assertEqual(c.stopped_reason, "incomplete_response")
        self.assertEqual(self.answer(), "")
        self.assertEqual([r.tool for r in c.context.records], ["write", "python", "recall"])
        d = await self.setup_agent(["Done."], ["Done."])
        d.load_snapshot(c.to_snapshot())
        await d.run("Continue.")
        self.assertEqual(d.stopped_reason, "incomplete_response")
        self.assertEqual([r.tool for r in d.context.records], ["write", "python", "recall"])

    async def test_stale_check_on_a_compacted_task_can_recover_the_later_write_index(self):
        failed = f'<tf-bash id="1" cmd="{self.cmd} missing_module"/>'
        late = '<tf-python id="3">print("test module was not found")</tf-python>'
        a = await self.setup_agent([failed], [WRITE + late], max_run_turns=2)
        await a.run("修好工程，做完跑一下测试。")
        a.compact(force=True)
        check = f'<tf-bash id="4" cmd="{self.cmd}"/>'
        b = await self.setup_agent(["先核对一下。"], ["继续查看。"], [check], ["测试通过。"])
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(self.answer(), "测试通过。")
        self.assertEqual([r.tool for r in b.context.records], ["bash", "write", "python", "recall", "bash"])
        self.assertEqual(b.context.records[3].ref, "request:1:receipts")
        self.assertEqual([r.exit_code for r in b.context.records if r.tool == "bash"], [1, 0])

    async def test_a_custom_check_after_the_last_edit_can_verify_the_task(self):
        (self.root / "verify.py").write_text(
            "from pathlib import Path\nassert Path('ok.txt').read_bytes() == b'passed'\n", encoding="utf8")
        check = f'<tf-bash id="3" cmd="{self.python} -B verify.py"/>'
        a = await self.setup_agent([WRITE + check], ["Done."])
        await a.run("Update the tool and run tests.")
        self.assertEqual(a.last_answer, "Done.")
        self.assertEqual([r.tool for r in a.context.records], ["write", "bash"])

    async def test_a_directory_listing_is_investigation_not_test_evidence(self):
        listing = "dir" if os.name == "nt" else "ls"
        first = "工程目标已明确。先查看工程结构。"
        preview = "工程有一个测试文件。先用脚本汇总所有参数。"
        a = await self.setup_agent([first], [f'<tf-bash id="1" cmd="{listing}"/>'], [preview],
                                   [WRITE + f'<tf-bash id="3" cmd="{self.cmd}"/>'], ["Tests passed."])
        await a.run("按工程规范把工具做完整，补齐测试和说明，做完跑一下测试。")
        self.assertEqual(a.last_answer, "Tests passed.")
        self.assertEqual(self.answer(), "Tests passed.")
        self.assertEqual([r.tool for r in a.context.records], ["bash", "write", "bash"])
        self.assertEqual([r.exit_code for r in a.context.records if r.tool == "bash"], [0, 0])

    async def test_plain_requests_distinguish_probes_refusals_and_empty_suites_after_clipping(self):
        for cmd, result in (
            ("node -v", ExecutionResult(True, "bash", stdout="v22", exit_code=0)),
            ("pytest --co", ExecutionResult(True, "bash", stdout="1 collected", exit_code=0)),
            ("node --test", ExecutionResult(True, "bash", stdout="# tests 0\n# suites 0\n# pass 0\n# fail 0\n", exit_code=0)),
            (self.cmd, ExecutionResult(True, "bash", stderr="Ran 0 tests in 0.000s\n\nOK\n", exit_code=0)),
            ("python verify.py", ExecutionResult.refusal("bash", "Approval declined")),
        ):
            with self.subTest(cmd=cmd):
                a = await self.setup_agent([WRITE], max_run_turns=1)
                await a.run("修改项目，做完跑一下测试。")
                a.context.current_request = "request:1"
                a.context.record(Command("3", "bash", cmd=cmd), result)
                a.context.records[-1].injected = 1
                a.context.compact_history(payload_budget=0)
                for answer in ("已修改完成。", "All tests passed."):
                    b = await self.setup_agent([answer], ["未运行测试。"])
                    b.load_snapshot(a.to_snapshot())
                    await b.run("继续。")
                    self.assertEqual(b.last_answer, "未运行测试。")


class DeliveryReportTests(ProjectCheckFixture):
    async def test_a_parameter_called_limit_and_a_test_plan_do_not_supply_results(self):
        preview = ("我已核对三份规范与现有实现。现在修正发现的规范偏差（`log` 的 limit 上界、CLI 启动错误、"
                   "交接包类型严格性），并把先前基于错误 API 写的测试改为与规范一致的版本，再补齐交接测试。")
        for phrase in (preview, "我找到了 limit 字段。测试待补。", "The limit is correct. I will add tests.",
                       "We found the issue in the testing code. No limitations."):
            with self.subTest(phrase=phrase):
                full = "修改已保存。单元测试失败，限制是暂时无法导入。"
                a = await self.setup_agent([phrase], [full])
                await a.run("请修复。最后告诉我完成了什么、测试结果和剩余限制。")
                self.assertEqual(self.answer(), full)

    async def test_the_test_request_is_not_inferred_from_a_quote_a_question_or_a_prohibition(self):
        for task in ("如何运行测试？", "不要运行测试。", "请解释怎么运行测试。", "我会运行测试。",
                     "稍后再运行测试。", "只需补齐测试。", "如果修改了配置，再运行测试。",
                     "Tell me how to run tests.", "Do not run tests.", "Run tests later.",
                     "Run tests if needed.", "I will run the tests.", 'Explain "Run tests".',
                     "Add tests.", "The release notes say to run tests."):
            with self.subTest(task=task):
                a = await self.setup_agent(["Noted."])
                await a.run(task)
                self.assertEqual(a.last_answer, "Noted.")
                self.assertEqual(len(self.bodies), 1)
        a = await self.setup_agent(["Starting."], ["Skipped."])
        a.steering_source = steering("Skip the tests.")
        await a.run("Run tests.")
        self.assertEqual(a.last_answer, "Skipped.")

    async def test_named_command_free_test_request_survives_a_checkpoint_and_version_help(self):
        a = await self.setup_agent([WRITE], max_run_turns=1)
        await a.run("请修复，再运行测试。")
        b = await self.setup_agent([f'<tf-bash id="3" cmd="{self.python} -V"/>'], ["Done."],
                                   [f'<tf-bash id="4" cmd="{self.cmd}"/>'], ["Verified."])
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(self.answer(), "Verified.")
        self.assertEqual([r.tool for r in b.context.records], ["write", "bash", "bash"])

    async def test_a_claim_of_actually_running_tests_needs_a_possible_runner(self):
        a = await self.setup_agent([WRITE + "我已运行单元测试，全部通过。"], ["已修改。没有运行测试。"])
        await a.run("修正版本号，运行测试。")
        self.assertEqual(a.last_answer, "已修改。没有运行测试。")
        self.assertEqual([r.tool for r in a.context.records], ["write"])
        b = await self.setup_agent([WRITE.replace("ok.txt", "status.txt") + "Tests passed."])
        await b.run("Create status.txt, then quote the supplied label “Tests passed.”")
        self.assertEqual(b.last_answer, "Tests passed.")

    async def test_rerunning_the_check_does_not_replace_the_requested_report(self):
        task = (f"修好项目。运行 `{self.cmd}` 验收。"
                "最后告诉我实际通过了哪些验证、还有哪些限制。")
        full = "修改已落盘。单元测试通过。当前只验证了本地环境，尚未测远端。"
        a = await self.setup_agent([WRITE + full], [f'<tf-bash id="3" cmd="{self.cmd}"/>'],
                                   ["OK. 1 test passed."], [full])
        await a.run(task)
        self.assertEqual(a.last_answer, full)
        self.assertEqual(self.answer(), full)
        self.assertEqual([r.tool for r in a.context.records], ["write", "bash"])
        self.assertIn("限制", self.bodies[-1]["messages"][-1]["content"])

    async def test_a_promise_to_update_limitations_is_not_a_delivery_report(self):
        task = (f"修好项目，更新文档和遗留限制。请实际运行 `{self.cmd}` 验收。"
                "最后告诉我修复了什么、通过了哪些验证和还有哪些限制。")
        preview = "38 个测试全部通过。现在同步文档与遗留限制：定位两份文档里原来的描述。"
        full = "已更新分支协议。测试通过。目前仅支持本地文件。"
        (self.root / "guide.md").write_text("stale", encoding="utf8")
        check = f'<tf-bash id="3" cmd="{self.cmd}"/>'
        edit = '<tf-edit id="5" path="guide.md"><old>stale</old><new>local</new></tf-edit>'
        a = await self.setup_agent([WRITE + check], [preview], ['<tf-read id="4" path="guide.md"/>'],
                                   [edit + check.replace('"3"', '"6"')], [full])
        await a.run(task)
        self.assertEqual(self.answer(), full)
        self.assertEqual((self.root / "guide.md").read_bytes(), b"local")
        self.assertEqual([r.tool for r in a.context.records], ["write", "bash", "read", "edit", "bash"])
        self.assertEqual([r.exit_code for r in a.context.records if r.tool == "bash"], [0, 0])

    async def test_promised_checks_and_report_headings_do_not_cover_missing_results(self):
        ask = "When done, summarize the tests and remaining limitations."
        full = "Tests passed. Windows is untested. Next I will suggest optional improvements."
        for preview in ("Tests passed. Next I'll update the documentation and remaining limitations.",
                        "I'll run the tests. Windows is untested.", "测试通过，接下来我会整理限制。",
                        "**现在补充测试与限制。**", "Tests and limitations:"):
            with self.subTest(preview=preview):
                a = await self.setup_agent([preview], [full])
                await a.run(ask)
                self.assertEqual(self.answer(), full)
        for answer in ("现在已通过测试。目前仅支持本机。", "测试未运行。限制是没有 Windows 环境。",
                       "**Tests**\n- 8 passed\n**Limitations**\n- Local storage only.", full):
            with self.subTest(answer=answer):
                a = await self.setup_agent([answer])
                await a.run(ask)
                self.assertEqual(a.last_answer, answer)
                self.assertEqual(len(self.bodies), 1)
        preview = "Next I will review tests and limitations."
        a = await self.setup_agent([preview], [preview])
        await a.run(ask)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual(self.answer(), "")
        self.assertEqual(len(self.bodies), 2)

    async def test_diagnosis_and_real_edits_can_precede_a_final_report_without_a_named_command(self):
        task = "修复工程，补齐测试。最后告诉我完成了什么、测试结果和剩余限制。"
        preview = "已修复导入错误。继续冒烟验证。"
        probe = '<tf-python id="3">print("missing column")</tf-python>'
        edit = '<tf-edit id="4" path="ok.txt"><old>passed</old><new>fixed</new></tf-edit>'
        full = "已修正列名。单元测试通过。仅支持本地文件。"
        a = await self.setup_agent([WRITE + preview], [probe], ["发现列名不一致。修复后继续测试。"],
                                   [edit + "列名已改。现在运行测试。"], [f'<tf-bash id="5" cmd="{self.cmd}"/>'], [full])
        await a.run(task)
        self.assertEqual(self.answer(), full)
        self.assertEqual([r.tool for r in a.context.records], ["write", "python", "edit", "bash"])
        self.assertEqual(self.out.read_bytes(), b"fixed")
        self.assertEqual(a.context.records[-1].exit_code, 0)

    async def test_a_different_diagnostic_on_the_same_version_cannot_extend_reports_forever(self):
        task = "Repair and test. When done, summarize tests and limitations."
        a = await self.setup_agent([WRITE + "Checking tests."], ['<tf-python id="3">print(1)</tf-python>'],
                                   ["Investigating tests."], ['<tf-python id="4">print(2)</tf-python>'],
                                   ["Checking tests again."])
        await a.run(task)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual(len(self.bodies), 5)
        self.assertEqual(self.answer(), "")

    async def test_a_compacted_report_stall_can_refocus_on_actual_work_once(self):
        task = "Repair and test the tool. When done, summarize tests and limitations."
        preview = "I need the original source."
        final = "Fixed. Tests not run. Limited to local workbooks."
        a = await self.setup_agent([WRITE + preview], max_run_turns=1)
        await a.run(task)
        a.compact(force=True)
        b = await self.setup_agent([preview], [preview], [final])
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        self.assertEqual(self.answer(), final)
        self.assertEqual([r.tool for r in b.context.records], ["write", "recall"])
        self.assertIn("request:1:receipts", str(self.bodies[-1]))
        self.assertEqual(self.out.read_bytes(), b"passed")

        c = await self.setup_agent([preview], [preview], [preview])
        c.load_snapshot(a.to_snapshot())
        await c.run("Continue.")
        self.assertEqual(c.stopped_reason, "incomplete_response")
        self.assertEqual(len(self.bodies), 3)
        self.assertEqual([r.tool for r in c.context.records], ["write", "recall"])

    async def test_an_explicit_report_can_be_cancelled_or_rephrased(self):
        ask = "When done, summarize the tests and remaining limitations."
        agent = await self.setup_agent(["Tests passed."], ["Verified locally. Windows is still untested."])
        await agent.run(ask)
        self.assertEqual(agent.last_answer, "Verified locally. Windows is still untested.")
        agent = await self.setup_agent(["One moment."], ["OK"])
        agent.steering_source = steering("Skip the report. Just say OK.")
        await agent.run(ask)
        self.assertEqual(agent.last_answer, "OK")
        self.assertEqual(len(self.bodies), 2)
        for normal in ("请在手册里说明测试和限制。", "How should I explain tests and limitations?",
                       "最后说明安装步骤。", "Do not summarize tests or limitations."):
            agent = await self.setup_agent(["Noted."])
            await agent.run(normal)
            self.assertEqual(agent.last_answer, "Noted.")
