"""Long-running plan transitions through the real stream and command queue."""
from tests.decision_fixture import DecisionFixture
from tests.stream_fixtures import Stream, choice, native_write, plan, tag


class LongPlanTests(DecisionFixture):
    async def test_a_length_stop_on_a_repeated_preamble_uses_the_open_plan_budget(self):
        phrase = "将从当前版本继续工作，核对后再交付。"
        storm = Stream(choice({"content": "准备" + phrase * 214}), choice({"content": phrase * 94}, "length"), "[DONE]")
        first = tag(1, "update_plan", plan()) + '<tf-write id="2" path="entry">ready</tf-write>'
        last = ('<tf-write id="3" path="next">ok</tf-write>' +
                tag(4, "update_plan", plan("completed", ["2", "3"])).rstrip() + "Delivered.")
        a = await self.setup_agent([first], storm, [last])
        await a.run("Prepare a pair.")
        self.assertTrue(storm.closed)
        self.assertEqual(a.last_answer, "Delivered.")
        self.assertNotIn(phrase, self.answer())
        self.assertNotIn(phrase, str(self.bodies[-1]))
        self.assertEqual([r.tool for r in a.context.records], ["update_plan", "write", "write", "update_plan"])
        self.assertIn("repeated_progress", [e["kind"] for e in self.events if e["type"] == "provider_protocol_error"])

    async def test_repeating_prose_cannot_extend_plan_or_corrupt_a_payload_or_free_answer(self):
        value = "按原样输出这句话。" * 650
        start = tag(1, "update_plan", plan()) + '<tf-read id="2" path="build.log"/>'
        a = await self.setup_agent([start], [value], [value], max_auto_continues=None)
        await a.run("Inspect and run the tests.")
        self.assertEqual(a.stopped_reason, "incomplete_plan")
        self.assertEqual(len(self.bodies), 3)
        self.assertNotIn(value, self.answer())
        pending = tag(1, "update_plan", plan("pending")) + '<tf-read id="2" path="build.log"/>'
        loops = [Stream(choice({"content": value}, "length"), "[DONE]") for _ in range(3)]
        no_edit = await self.setup_agent([pending], *loops, max_auto_continues=2)
        await no_edit.run("Inspect build.log.")
        self.assertEqual(no_edit.stopped_reason, "incomplete_plan")
        self.assertNotIn(value, self.answer())
        self.assertEqual(len(self.bodies), 3)
        for proto in ("openai", "anthropic"):
            with self.subTest(protocol=proto):
                filename = proto + ".txt"
                example = "~~~text\n" + value + "\n~~~"
                b = await self.setup_agent([start], [example],
                    [f'<tf-write id="3" path="{filename}">', value, "</tf-write>" +
                     tag(4, "update_plan", plan("completed", ["3"])).rstrip(), value], protocol=proto)
                await b.run(f"Create {filename}.")
                self.assertEqual((self.root / filename).read_text(encoding="utf-8"), value)
                self.assertIn(example, str(self.bodies[-1]["messages"][-3:]).replace("\\n", "\n"))
                self.assertEqual(b.last_answer, value)
                self.assertFalse(any(e.get("kind") == "repeated_progress" for e in self.events))
        c = await self.setup_agent([value])
        await c.run("Repeat the text.")
        self.assertEqual(c.last_answer, value)

    async def test_repeated_text_before_the_final_plan_update_still_delivers_in_full(self):
        value = "按原样输出这句话。" * 650
        first = tag(1, "update_plan", plan()) + '<tf-write id="2" path="note">ready</tf-write>'
        a = await self.setup_agent([first], [value, tag(3, "update_plan", plan("completed", ["2"]))])
        await a.run("Write a note and repeat the phrase verbatim.")
        self.assertEqual(a.last_answer.strip(), value)
        self.assertIn(value, self.answer())
        self.assertEqual(a.task_plan["steps"][0]["status"], "completed")
        self.assertEqual(len(self.bodies), 2)

    async def test_a_repeating_tail_after_a_committed_action_keeps_the_receipt_without_replay(self):
        phrase = "我会先核对工作簿，然后再继续。"
        start = tag(1, "update_plan", plan()) + '<tf-touch id="2" path="note"/>'
        writing = Stream(choice({"reasoning_content": '<tf-append id="3" path="note">once</tf-append>'}),
                         choice({"content": "检查 `note`。" + phrase * 1301}, "length"), "[DONE]")
        finish = tag(4, "update_plan", plan("completed", ["3"])).rstrip() + "Saved."
        a = await self.setup_agent([start], writing, [finish])
        await a.run("Prepare a note.")
        self.assertEqual((self.root / "note").read_bytes(), b"once")
        self.assertEqual(a.last_answer, "Saved.")
        self.assertNotIn(phrase, str(self.bodies[-1]))
        self.assertNotIn(phrase, self.answer())
        self.assertEqual(sum(r.tool == "append" for r in a.context.records), 1)
        self.assertIn("receipt:3", str(self.bodies[-1]))

    async def test_repeated_inline_examples_and_simultaneous_native_calls_are_data(self):
        data = "这里是一个占位符。" * 570
        first = tag(1, "update_plan", plan()) + '<tf-touch id="2" path="note"/>'
        call = native_write('tool_calls')
        call['choices'][0]['delta']['content'] = data
        b = await self.setup_agent([first], ["`", data, "`"],
                                   Stream(choice({"content": "Example."}), call, '[DONE]'),
                                   [tag(4, "update_plan", plan("completed", ["write-1"])).rstrip() + "Saved."],
                                   enable_native_tools=True)
        await b.run("Write a note.")
        self.assertFalse(any(e.get("kind") == "repeated_progress" for e in self.events))
        self.assertIn(data, str(self.bodies[2]["messages"]))
        self.assertEqual((self.root / "result.txt").read_bytes(), b"saved")
        self.assertEqual(b.last_answer, "Saved.")

    async def test_plan_diagnostics_use_the_registered_fields_and_preserve_the_failure_barrier(self):
        for body in ("<steps>[]</steps>", "<![CDATA[{}]]>", "<json>{}</json>"):
            with self.subTest(wrapper=body):
                invalid = f'<tf-update_plan id="1">{body}</tf-update_plan><tf-touch id="2" path="too-early"/>'
                fixed = tag(3, "update_plan", {"explanation": "No edits.", "steps": []}) + "Stopped."
                a = await self.setup_agent([invalid], [fixed])
                await a.run("Review only.")
                self.assertFalse((self.root / "too-early").exists())
                self.assertEqual(a.context.records[0].status, "failed")
                result = a.context.records[0].error
                self.assertIn("explanation", result)
                self.assertIn("steps", result)
                self.assertIn("CDATA", result)
                self.assertNotIn(body, result)
                self.assertEqual(a.task_plan, {"explanation": "No edits.", "steps": []})

    async def test_a_real_subtest_can_explain_the_next_repair_once_per_written_version(self):
        import os
        cmd = ("python" if os.name == "nt" else "python3") + " -B -m unittest -q"
        (self.root / "test_check.py").write_text(
            "import pathlib, unittest\nclass Check(unittest.TestCase):\n"
            "    def test_tip(self): self.assertEqual(pathlib.Path('tip').read_bytes(), b'1')\n")
        write = tag(1, "update_plan", plan()) + '<tf-write id="2" path="tip">0</tf-write>'
        failing = '<tf-python id="3">raise ValueError("expected revision 1, got 0")</tf-python>'
        correction = '<tf-edit id="4" path="tip"><old>0</old><new>1</new></tf-edit>'
        check = f'<tf-bash id="5" cmd="{cmd}"/>'
        last = tag(6, "update_plan", plan("completed", ["4", "5"])).rstrip() + "Verified."
        a = await self.setup_agent([write], ["Checking."], ["I will probe the branch."],
                                   [failing], ["The tip calculation is wrong."], [correction + check], [last])
        await a.run(f"Fix the branch. Run `{cmd}` to verify.")
        self.assertEqual(a.last_answer, "Verified.")
        self.assertEqual([r.exit_code for r in a.context.records if r.tool in ("python", "bash")], [1, 0])
        self.assertEqual([r.tool for r in a.context.records].count("write"), 1)

    async def test_diagnosis_after_reopening_a_written_plan_can_still_advance_once(self):
        write = tag(1, "update_plan", plan()) + '<tf-write id="2" path="tip">0</tf-write>'
        a = await self.setup_agent([write], max_run_turns=1)
        await a.run("Fix the branch.")
        b = await self.setup_agent(["Checking."], ["I will probe the branch."],
                                   ['<tf-python id="3">raise ValueError("wrong tip")</tf-python>'],
                                   ["I found the error."],
                                   ['<tf-edit id="4" path="tip"><old>0</old><new>1</new></tf-edit>' +
                                    tag(5, "update_plan", plan("completed", ["4"])).rstrip() + "Fixed."])
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        self.assertEqual(b.last_answer, "Fixed.")
        self.assertEqual((self.root / "tip").read_bytes(), b'1')
        self.assertEqual([r.tool for r in b.context.records].count("write"), 1)

    async def test_changing_a_failed_probe_without_changing_the_file_does_not_keep_a_plan_alive(self):
        first = tag(1, "update_plan", plan()) + '<tf-write id="2" path="tip">0</tf-write>'
        a = await self.setup_agent([first], ["Checking."], ["Probing."],
                                   ['<tf-python id="3">raise ValueError("wrong tip")</tf-python>'], ["Found it."],
                                   ['<tf-python id="4">raise ValueError("still wrong")</tf-python>'], ["Again."],
                                   max_run_turns=9)
        await a.run("Fix the branch.")
        self.assertEqual(a.stopped_reason, "incomplete_plan")
        self.assertEqual(len(self.bodies), 7)
        self.assertEqual([r.tool for r in a.context.records].count("python"), 2)

    async def test_stalled_plan_can_recover_from_its_write_receipts_without_replaying_them(self):
        first = tag(1, "update_plan", plan()) + '<tf-write id="2" path="one.txt">1</tf-write>First.'
        done = ('<tf-write id="3" path="two.txt">2</tf-write>' +
                tag(4, "update_plan", plan("completed", ["2", "3"])).rstrip() + "Delivered.")
        agent = await self.setup_agent([first], ["I will proceed."], ["Next."], [done])
        await agent.run("Make a pair.")
        self.assertEqual(agent.last_answer, "Delivered.")
        self.assertEqual([r.tool for r in agent.context.records], ["update_plan", "write", "recall", "write", "update_plan"])
        body = str(self.bodies[-1]["messages"][-3:])
        self.assertIn("request:1:receipts", body)
        self.assertIn("one.txt", body)
        self.assertEqual((self.root / "two.txt").read_bytes(), b'2')

    async def test_compacted_survey_can_resume_at_the_first_edit_using_its_own_receipts(self):
        survey = plan("completed", ["1"])
        survey["steps"][0].update(title="Survey", acceptance="Read the build log.")
        survey["steps"].append(dict(plan()["steps"][0], id="save"))
        a = await self.setup_agent(['<tf-read id="1" path="build.log"/>'],
                                   [tag(2, "update_plan", survey) + "Ready."], max_run_turns=2)
        await a.run("Read the build log and prepare a handoff.")
        a.compact(force=True)
        snap = a.to_snapshot()
        self.assertTrue(a.conversation.summary)
        survey["steps"][1].update(status="completed", evidence=["3"])
        finish = ('<tf-write id="3" path="handoff">done</tf-write>' +
                  tag(4, "update_plan", survey).rstrip() + "Saved.")
        b = await self.setup_agent(["Starting."], ["Now saving."], [finish])
        b.load_snapshot(snap)
        await b.run("继续。")
        self.assertEqual(b.last_answer, "Saved.")
        self.assertEqual([r.tool for r in b.context.records], ["read", "update_plan", "recall", "write", "update_plan"])
        self.assertEqual(b.context.records[2].ref, "request:1:receipts")
        self.assertIn("build.log", str(self.bodies[-1]["messages"][-3:]))
        self.assertEqual((self.root / "handoff").read_bytes(), b"done")

    async def test_a_survey_can_use_a_confirmed_page_before_file_or_command_checks(self):
        import os
        self.log.write_bytes(b"checked\nunread\n")
        cmd = "python -V" if os.name == "nt" else "python3 -V"
        for task in ("Inspect the heading.", "Create handoff.txt.", f"Ensure `{cmd}` passes."):
            with self.subTest(task=task):
                survey = plan("completed", ["1"])
                survey["steps"].append(dict(plan()["steps"][0], id="next"))
                a = await self.setup_agent(['<tf-read id="1" path="build.log" offset="1" limit="1"/>'],
                                           [tag(2, "update_plan", survey) + "Ready."], max_run_turns=2)
                await a.run(task)
                a.compact(force=True)
                self.assertFalse(a.context.records[0].output_revision)
                b = await self.setup_agent(*(["Soon."] for _ in range(8)), max_run_turns=8)
                b.load_snapshot(a.to_snapshot())
                await b.run("Continue.")
                self.assertIn(b.stopped_reason, ("incomplete_plan", "incomplete_response"))
                self.assertEqual([r.tool for r in b.context.records], ["read", "update_plan", "recall"])
                self.assertEqual(b.context.records[-1].ref, "request:1:receipts")
                self.assertNotIn("unread", str(self.bodies))

    async def test_survey_index_requires_progress_and_never_keeps_a_stalled_plan_alive(self):
        from unittest.mock import AsyncMock
        for variant in ("survey", "unconfirmed", "uncompacted", "custom-read", "custom-recall", "seen"):
            with self.subTest(variant=variant):
                survey = plan("completed", ["1"]) if variant != "unconfirmed" else plan("pending", ["1"])
                survey["steps"].append(dict(plan()["steps"][0], id="next"))
                a = await self.setup_agent(['<tf-read id="1" path="build.log"/>'],
                                           [tag(2, "update_plan", survey) + "Ready."], max_run_turns=2)
                await a.run("Inspect and prepare a summary.")
                if variant != "uncompacted":
                    a.compact(force=True)
                b = await self.setup_agent(["Soon."], ["Starting."], ["Next."], max_auto_continues=None)
                b.load_snapshot(a.to_snapshot())
                custom = AsyncMock()
                if variant.startswith("custom-"):
                    name = variant.removeprefix("custom-")
                    b.tool_registry.register(b.tool_registry.registration(name), custom, pass_call_id=False)
                if variant == "seen":
                    await b.run("Continue.")
                    a = b
                    b = await self.setup_agent(["Still starting."], ["Soon."])
                    b.load_snapshot(a.to_snapshot())
                await b.run("Continue.")
                self.assertEqual(b.stopped_reason, "incomplete_plan")
                self.assertEqual(len(self.bodies), 3 if variant == "survey" else 2)
                self.assertEqual(sum(r.tool == "recall" for r in b.context.records), variant in ("survey", "seen"))
                custom.assert_not_called()

    async def test_receipt_recovery_is_bounded_and_respects_host_overrides(self):
        from unittest.mock import AsyncMock
        for overridden in (False, True):
            first = tag(1, "update_plan", plan()) + f'<tf-touch id="2" path="once-{overridden}"/>Starting.'
            agent = await self.setup_agent([first], ["Will finish."], ["Next."], ["Soon."])
            custom = AsyncMock()
            if overridden:
                agent.tool_registry.register(agent.tool_registry.registration("recall"), custom, pass_call_id=False)
            await agent.run("Prepare.")
            self.assertEqual(agent.stopped_reason, "incomplete_plan")
            self.assertEqual(len(self.bodies), 3 if overridden else 4)
            custom.assert_not_called()

    async def test_restoring_a_plan_with_a_missing_project_check_recalls_the_right_request(self):
        import os
        cmd = ("python" if os.name == "nt" else "python3") + " -V"
        first = tag(1, "update_plan", plan()) + '<tf-touch id="2" path="new-file"/>Starting.'
        agent = await self.setup_agent([first], max_run_turns=1)
        await agent.run(f"Prepare. Ensure `{cmd}` passes.")
        b = await self.setup_agent(["Next."], ["I will verify."], [f'<tf-bash id="3" cmd="{cmd}"/>'],
                                   [tag(4, "update_plan", plan("completed", ["2", "3"])).rstrip() + "Verified."])
        b.load_snapshot(agent.to_snapshot())
        await b.run("Continue.")
        self.assertEqual(b.last_answer, "Verified.")
        self.assertEqual([r.ref for r in b.context.records if r.tool == "recall"], ["request:1:receipts"])
        self.assertEqual([r.exit_code for r in b.context.records if r.tool == "bash"], [0])

    async def test_repeated_stall_rebuilds_an_already_compacted_plan_from_the_original_task(self):
        first = tag(1, "update_plan", plan()) + '<tf-write id="2" path="one.txt">1</tf-write>First.'
        a = await self.setup_agent(["Earlier."], [first], ["Next."], ["I_WILL_DO_IT."], ["Soon."])
        await a.run("Background material.")
        a.compact(force=True)
        task = "Prepare the pair, preserving the original headings."
        await a.run(task)
        self.assertEqual(a.stopped_reason, "incomplete_plan")
        request = a.build_request_body(a.build_system_prompt())
        current = self.bodies[-1]["messages"]
        self.assertTrue(any(task in str(m) for m in current))
        self.assertIn("request:2:receipts", str(current))
        self.assertFalse(any(m["role"] == "assistant" and "I_WILL_DO_IT" in str(m) for m in current))
        self.assertTrue(request["messages"])
        b = await self.setup_agent([tag(3, "update_plan", plan("completed", ["2"])).rstrip() + "Done."])
        b.load_snapshot(a.to_snapshot())
        await b.run("Continue.")
        self.assertEqual(b.last_answer, "Done.")
        self.assertEqual(b.conversation.original_text("request:2"), task)
        self.assertIn(task, str(self.bodies[-1]))
        self.assertFalse(any(m["role"] == "assistant" and "Soon." in str(m) for m in self.bodies[-1]["messages"]))
        self.assertEqual([r.tool for r in b.context.records].count('write'), 1)

    async def test_a_new_write_can_supply_its_own_index_and_running_out_of_turns_is_distinct(self):
        first = tag(1, "update_plan", plan()) + '<tf-touch id="2" path="first"/>Ready.'
        a = await self.setup_agent([first.replace('path="first"', 'path="limited"')],
                                   ["Next."], ["Next."], max_run_turns=3)
        await a.run("Prepare.")
        self.assertEqual(a.stopped_reason, "max_run_turns")
        self.assertNotIn("recall", [r.tool for r in a.context.records])
        last = tag(4, "update_plan", plan("completed", ["2", "3"])).rstrip() + "Finished."
        b = await self.setup_agent([first], ["Next."], ["Next."],
                                   ['<tf-touch id="3" path="second"/>Next.'], ["Next."], [last])
        await b.run("Finish both.")
        self.assertEqual(b.last_answer, "Finished.")
        self.assertEqual([r.tool for r in b.context.records].count("recall"), 2)
        self.assertIn("second", str(self.bodies[-1]["messages"][-3:]))

    async def test_a_plan_update_does_not_publish_an_unverified_json_answer(self):
        first = tag(1, "update_plan", plan()) + '{"id":0,"state":"done"}'
        call = '<tf-write id="2" path="report.txt">ok</tf-write>'
        reply = '{"id":2,"state":"saved"}'
        last = call + tag(3, "update_plan", plan("completed", ["2"])).rstrip() + reply
        a = await self.setup_agent([first], [last])
        await a.run("Create report.txt. Return only JSON with keys id and state.")
        self.assertEqual(a.last_answer, reply)
        self.assertEqual(self.answer(), reply)
        self.assertEqual((self.root / "report.txt").read_bytes(), b"ok")

    async def test_real_delivery_gap_gets_priority_over_another_empty_plan_reminder(self):
        agent = await self.setup_agent(
            [tag(1, "update_plan", plan()) + "Preparing."], ["Next."], ["Next."],
            ['<tf-write id="2" path="report.txt">ok</tf-write>' +
             tag(3, "update_plan", plan("completed", ["2"])).rstrip() + "Saved."])
        await agent.run("Create report.txt.")
        self.assertEqual(agent.last_answer, "Saved.")
        self.assertEqual((self.root / "report.txt").read_bytes(), b"ok")
        self.assertIn("report.txt", agent.conversation.original_text("request:1"))
        self.assertIn("missing", str(self.bodies[3]["messages"][-1]))
        self.assertEqual([r.tool for r in agent.context.records], ["update_plan", "write", "update_plan"])

    async def test_resume_keeps_a_plan_started_by_the_interrupted_assignment(self):
        agent = await self.setup_agent([tag(1, "update_plan", plan()) + "Preparing."], max_run_turns=1)
        await agent.run("Prepare.")
        b = await self.setup_agent(["Next."], ["Next."])
        b.load_snapshot(agent.to_snapshot())
        await b.run("继续。")
        self.assertEqual(b.stopped_reason, "incomplete_plan")
        self.assertIsNone(b.last_answer)

    async def test_plain_plan_json_is_an_answer_without_an_implicit_tool_call(self):
        import json
        example = json.dumps(plan(), ensure_ascii=False)
        agent = await self.setup_agent([example])
        await agent.run('Show a JSON example of a plan.')
        self.assertEqual(agent.last_answer, example)
        self.assertEqual(agent.task_plan['steps'], [])
        self.assertEqual(agent.context.records, [])

    async def test_distinct_observations_between_plan_prompts_are_progress(self):
        for protocol in ('openai', 'anthropic'):
            with self.subTest(protocol=protocol):
                (self.root / 'notes').write_text("details")
                agent = await self.setup_agent(
                    [tag('1', 'update_plan', plan()) + '<tf-read id="2" path="build.log" />'],
                    ['First check done.'],
                    ['<tf-read id="3" path="notes" />'],
                    ['Second check done.'],
                    [tag('4', 'update_plan', plan('completed', ['2', '3'])).rstrip() + 'Verified.'],
                    protocol=protocol,
                )
                await agent.run("Check both files.")
                self.assertEqual(agent.stopped_reason, 'completed')
                self.assertEqual(agent.last_answer, 'Verified.')
                self.assertEqual(len(self.bodies), 5)

    async def test_a_new_id_alone_cannot_keep_an_open_plan_running(self):
        for command in ('<tf-read id="3" path="build.log" />', '<tf-read id="3" path="missing" />'):
            with self.subTest(command=command):
                agent = await self.setup_agent(
                    [tag('1', 'update_plan', plan()) + '<tf-read id="2" path="build.log" />'],
                    ['Waiting.'], [command], ['Waiting.'],
                    max_auto_continues=None, max_run_turns=6,
                )
                await agent.run('Inspect.')
                self.assertEqual(agent.stopped_reason, 'incomplete_plan')
                self.assertEqual(len(self.bodies), 4)

    async def test_same_read_on_another_wire_does_not_extend_a_plan(self):
        call = {'index': 0, 'id': 'other-reader', 'type': 'function',
                'function': {'name': 'read', 'arguments': '{"path":"build.log"}'}}
        agent = await self.setup_agent(
            [tag('1', 'update_plan', plan()) + '<tf-read id="2" path="build.log" />'],
            ['Waiting.'], Stream(choice({'tool_calls': [call]}, 'tool_calls'), '[DONE]'), ['Waiting.'], ['Again.'],
            enable_native_tools=True, max_auto_continues=None, max_run_turns=5,
        )
        await agent.run("Inspect.")
        self.assertEqual(agent.stopped_reason, 'incomplete_plan')
        self.assertEqual(len(self.bodies), 4)
        self.assertEqual([r.status for r in agent.context.records], ['success'] * 3)

    async def test_verifying_a_new_version_advances_the_same_step(self):
        agent = await self.setup_agent(
            [tag('1', 'update_plan', plan()) + '<tf-read id="2" path="build.log" />'],
            ['Read.'], ['<tf-write id="3" path="build.log">new</tf-write>'],
            ['<tf-read id="4" path="build.log" />'], ['Rechecked.'],
            [tag('5', 'update_plan', plan('completed', ['3', '4'])) + 'Done.'],
        )
        await agent.run("Update and verify.")
        self.assertEqual(self.log.read_bytes(), b'new')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(agent.task_plan['steps'][0]['evidence'], ['3', '4'])
        self.assertEqual(len(self.bodies), 6)

    async def test_native_result_turn_does_not_lose_the_work_before_the_next_answer(self):
        agent = await self.setup_agent(
            [tag('1', 'update_plan', plan()) + '<tf-read id="2" path="build.log" />'],
            ['Ready.'], Stream(native_write('tool_calls'), '[DONE]'), ['Saved.'],
            [tag('3', 'update_plan', plan('completed', ['write-1'])).rstrip() + 'Verified.'],
            enable_native_tools=True,
        )
        await agent.run("Read and save.")
        self.assertEqual((self.root / 'result.txt').read_text(), 'saved')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(agent.last_answer, 'Verified.')
        self.assertEqual(len(self.bodies), 5)

    async def test_distinct_identical_appends_each_advance_the_open_step(self):
        def append(identifier):
            return f'<tf-append id="{identifier}" path="ok.txt">X</tf-append>'

        a = await self.setup_agent(
            [tag('1', 'update_plan', plan()) + append('2')],
            [append('3')],
            [append('4') + tag('5', 'update_plan', plan('completed', ['2', '3', '4'])) + 'Done.'],
            require_final_response=True,
        )
        await a.run('Append X on each of three passes.')
        self.assertEqual(a.stopped_reason, 'completed')
        self.assertEqual(self.out.read_bytes(), b'XXX')
        self.assertEqual(len(self.bodies), 3)
        self.assertEqual(a.task_plan['steps'][0]['evidence'], ['2', '3', '4'])

    async def test_steering_releases_old_continuation_and_waiting_state(self):
        for status in ('in_progress', 'blocked'):
            with self.subTest(status=status):
                previous = plan(status)
                a = await self.setup_agent(
                    [tag('1', 'update_plan', previous) + 'Working.'], ['Cancelled.'],
                    require_final_response=True,
                )
                incoming = iter([[{'prompt': 'Cancel the task and reply Cancelled.'}]])

                async def steer():
                    return next(incoming, [])

                a.steering_source = steer
                await a.run('Start the plan.')
                self.assertEqual(len(self.bodies), 2)
                self.assertEqual(a.stopped_reason, 'completed')
                self.assertEqual(a.last_answer, 'Cancelled.')
                self.assertEqual(a.task_plan, previous)
