"""Long-running plan transitions through the real stream and command queue."""
from test_decision_checks import DecisionFixture
from test_stream_state import plan, tag


class LongPlanTests(DecisionFixture):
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
