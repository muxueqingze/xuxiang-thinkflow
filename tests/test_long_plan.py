"""Long-running plan transitions through the real stream and command queue."""
from tests.decision_fixture import DecisionFixture
from tests.stream_fixtures import Stream, choice, native_write, plan, tag


class LongPlanTests(DecisionFixture):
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
