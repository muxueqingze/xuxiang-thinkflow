"""Admission, host verification and interruption share the same run boundary."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

from src import Command, ExecutionResult
from src.session import SessionStore
from tests.decision_fixture import DecisionFixture
from tests.stream_fixtures import Stream, native_write


class RunContinuity(DecisionFixture):
    async def test_default_run_can_finish_a_160_turn_job_without_automatic_retries(self):
        self.log.write_text("".join(f"row {n}\n" for n in range(1, 159)), encoding="utf8")
        steps = [[f'<tf-read id="{n if n < 128 else n+2}" path="build.log" offset="{n}" limit="1"/>']
                 for n in range(1, 159)]
        steps.insert(127, ['<tf-write id="128" path="ok.txt">checkpoint</tf-write><tf-read id="129" path="ok.txt"/>'])
        a = await self.setup_agent(*steps, ["Finished."])
        await a.run("Work through the trace.")
        self.assertEqual(a.stopped_reason, "completed")
        self.assertEqual(a.last_answer, "Finished.")
        self.assertEqual(len(self.bodies), 160)
        self.assertEqual(self.out.read_bytes(), b"checkpoint")
        self.assertEqual(len([r for r in a.context.records if r.tool == "write"]), 1)
        self.assertEqual(self.events[-1]["auto_continues"], 0)
        self.assertGreater(a.compaction_count, 0)

    async def test_default_failure_budget_is_consecutive_and_explicit_caps_still_win(self):
        for limits, count, reason in [({}, 8, 'max_consecutive_failures'),
                                      ({'max_run_turns': 2}, 2, 'max_run_turns'),
                                      ({'max_consecutive_failures': None}, 10, 'completed')]:
            with self.subTest(limits=limits):
                missing = [[f'<tf-read id="{n}" path="not-here"/>'] for n in range(1, 10)]
                a = await self.setup_agent(*missing, ["Unavailable."], **limits)
                await a.run("Read a missing input.")
                self.assertEqual(a.stopped_reason, reason)
                self.assertEqual(len(self.bodies), count)

    async def test_run_finished_counts_completed_turns_independently_of_session_attempts(self):
        agent = await self.setup_agent(["Recovered."])
        send = agent._send_stream_request
        started = asyncio.Event()
        async def hang(*args, **kwargs):
            started.set()
            await asyncio.Future()
        agent._send_stream_request = hang
        pending = asyncio.create_task(agent.run("Start."))
        await asyncio.wait_for(started.wait(), 2)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        agent._send_stream_request = send
        await agent.run("Resume.")
        finished = [e for e in self.events if e["type"] == "run_finished"]
        self.assertEqual([(e["stopped_reason"], e["turns"]) for e in finished],
                         [("cancelled", 0), ("completed", 1)])
        self.assertEqual([turn.turn for turn in agent.usage.turns], [1, 2])

    async def test_length_continuation_keeps_code_layout_after_switching_protocols(self):
        first, second = "if x:\n", "    x = 1  \n\n\n    y = 2\n"
        a = await self.setup_agent(Stream({"choices":[{"delta":{"content":first}, "finish_reason":"length"}]}),
                                   [second])
        await a.run("Finish the function.")
        self.assertEqual(a.last_answer, first + second)
        b = await self.setup_agent(["OK"], protocol="anthropic")
        b.load_snapshot(a.to_snapshot())
        await b.run("Keep the original whitespace.")
        saved = "".join(m["content"] for m in self.bodies[0]["messages"] if m["role"] == "assistant")
        self.assertEqual(saved, first + second)

    async def test_host_recall_works_when_unsolicited_model_calls_are_disabled(self):
        agent = await self.setup_agent(Stream(native_write("tool_calls")), ["No action."],
                                      enable_native_tools=False)
        await agent.run("Do not write.")
        self.assertNotIn("tools", self.bodies[0])
        self.assertFalse((self.root / "result.txt").exists())
        self.assertEqual(agent.context.records, [])
        result = await agent._execute_traditional_result("recall", {"ref": "request:1"})
        self.assertIn("Do not write.", result.content)

    async def test_steered_handoff_survives_checkpoint_restart_and_a_new_request(self):
        store = SessionStore(str(self.root / "live.json"), cwd=str(self.root))
        agent = await self.setup_agent(
            ['<tf-append id="1" path="ok.txt">A</tf-append>Created.'],
            ['<tf-append id="2" path="ok.txt">B</tf-append><tf-read id="3" path="ok.txt"/>'],
            max_run_turns=2)
        store.bind(agent)
        agent.steering_source = AsyncMock(return_value=[{"prompt": "Add the second part."}])
        checkpoints = []
        def capture(event):
            if event["type"] == "tool_completed" and event["id"] == "2":
                checkpoints.append(SessionStore(str(store.path)).load())
        agent.events.observers.append(capture)
        # An unrelated earlier request must not enter this handoff.
        history = agent.conversation
        history.record_request(0, "Earlier", "Earlier")
        agent.messages.extend([{"role": "user", "content": "Earlier"}, {"role": "assistant", "content": "Done."}])
        agent.context.current_request = history.current_ref
        agent.context.record(Command("0", "write", path="other"), ExecutionResult(True, "write"))
        await agent.run("Start the report.")
        self.assertEqual(agent.stopped_reason, "max_run_turns")
        self.assertEqual(self.out.read_bytes(), b"AB")
        current = store.load()
        self.assertEqual([s["unfinished"]["reason"] for s in [*checkpoints, current]],
                         ["interrupted", "max_run_turns"])
        for state in [*checkpoints, current]:
            restored = await self.setup_agent(["Acknowledged."])
            restored.load_snapshot(state)
            restored.compact(force=True)
            pending = restored.unfinished_request()
            self.assertEqual(pending["recent_writes"], ["receipt:2", "receipt:3"])
            self.assertEqual(pending["first_request_ref"], "request:2")
            self.assertEqual(pending["request_ref"], "request:3")
            await restored.run("Only tell me where we paused.")
            self.assertIn("receipt:2", json.dumps(self.bodies[0]))
            wire = json.dumps(self.bodies[0]["messages"], ensure_ascii=False)
            self.assertIn("first_request_ref", wire)
            self.assertEqual(self.out.read_bytes(), b"AB")
            self.assertIsNone(restored.unfinished_request())

    async def test_explicit_resume_keeps_initial_files_and_latest_correction_across_two_stops(self):
        first = await self.setup_agent(["Starting."], ["Not done."], max_run_turns=2)
        first.steering_source = AsyncMock(return_value=[{
            "prompt": "Return only JSON with keys count and status."
        }])
        await first.run("Create result.txt.")
        self.assertEqual(first.stopped_reason, "max_run_turns")
        again = await self.setup_agent(['{"count":1,"status":"ok"}'], max_run_turns=1)
        again.load_snapshot(first.to_snapshot())
        await again.run("继续。")
        self.assertEqual(again.stopped_reason, "max_run_turns")
        self.assertIn("result.txt", again.unfinished_request()["missing"])
        self.assertEqual(again.unfinished_request()["first_request_ref"], "request:1")
        final = await self.setup_agent(['<tf-write id="1" path="result.txt">ok</tf-write>Done.'],
                                       ['{"count":1,"status":"ok"}'])
        final.load_snapshot(again.to_snapshot())
        final.compact(force=True)
        await final.run("Resume.")
        self.assertEqual(final.last_answer, '{"count":1,"status":"ok"}')
        self.assertEqual((self.root / "result.txt").read_bytes(), b"ok")
        self.assertIsNone(final.unfinished_request())

    async def test_status_question_between_a_stop_and_resume_does_not_consume_the_assignment(self):
        first = await self.setup_agent(['<tf-write id="1" path="ok.txt">first</tf-write>'
                                        '<tf-read id="2" path="build.log" />'], max_run_turns=1)
        await first.run("不要修改 config.json。创建 final.txt。")
        paused = await self.setup_agent(["One file ready."])
        paused.load_snapshot(first.to_snapshot())
        await paused.run("现在进度到哪了？")
        self.assertEqual(paused.last_answer, "One file ready.")
        self.assertIsNone(paused.unfinished_request())
        self.out.write_bytes(b"peer")
        final = await self.setup_agent(['<tf-write id="3" path="config.json">{}</tf-write>Done.'],
                                       ['<tf-write id="4" path="final.txt">final</tf-write>Done.'],
                                       ['<tf-read id="5" path="ok.txt"/>'], ["Kept the peer edit."])
        final.load_snapshot(paused.to_snapshot())
        final.compact(force=True)
        await final.run("继续，保留同事的新修改。")
        self.assertFalse((self.root / "config.json").exists())
        self.assertEqual(self.out.read_bytes(), b"peer")
        self.assertEqual(final.last_answer, "Kept the peer edit.")
        self.assertEqual((self.root / "final.txt").read_bytes(), b"final")
        self.assertEqual(len(self.bodies), 4)

    async def test_a_new_assignment_after_a_question_releases_the_interrupted_one(self):
        first = await self.setup_agent(["Paused."], max_run_turns=1)
        await first.run("不要修改 ok.txt。创建 report.md。")
        second = await self.setup_agent(["Paused."], ['<tf-write id="1" path="ok.txt">new</tf-write>Done.'],
                                        ["Other work."])
        second.load_snapshot(first.to_snapshot())
        await second.run("What is the current status?")
        await second.run("New assignment. Create ok.txt.")
        await second.run("Continue.")
        self.assertEqual(second.last_answer, "Other work.")
        self.assertEqual(self.out.read_bytes(), b"new")
        self.assertFalse((self.root / "report.md").exists())

    async def test_status_query_with_a_process_does_not_end_a_paused_delivery(self):
        state = SessionStore(str(self.root / 'paused.json'), cwd=str(self.root))
        first = await self.setup_agent(["Paused."], max_run_turns=1)
        await first.run("不要改 config.json。创建 result.md。只回复整数。")
        self.assertIsNotNone(first.unfinished_request())
        state.save(first.to_snapshot())
        second = await self.setup_agent(['<tf-python id="1">print("status")</tf-python>'], ["Working."])
        second.load_snapshot(state.load())
        await second.run("还有多少工作？")
        self.assertEqual(second.last_answer, "Working.")
        self.assertEqual(second.context.records[-1].status, "success")
        state.save(second.to_snapshot())
        final = await self.setup_agent(['<tf-write id="2" path="config.json">bad</tf-write>3'],
                                       ['<tf-write id="3" path="result.md">ok</tf-write>Count: 3'], ["3"])
        final.load_snapshot(state.load())
        final.compact(force=True)
        await final.run("继续。")
        self.assertFalse((self.root / "config.json").exists())
        self.assertEqual((self.root / "result.md").read_bytes(), b"ok")
        self.assertEqual(final.last_answer, "3")
        self.assertEqual(self.answer(), "3")

    async def test_a_progress_question_never_unlocks_a_held_file(self):
        first = await self.setup_agent(["Paused."], max_run_turns=1)
        await first.run("不要修改 ok.txt。创建 report.md。")
        second = await self.setup_agent(['<tf-write id="1" path="ok.txt">new</tf-write>Ready.'], ["In progress."])
        second.load_snapshot(first.to_snapshot())
        await second.run("What is the current status?")
        self.assertEqual(second.last_answer, "In progress.")
        self.assertFalse(self.out.exists())
        self.assertIn("delivery_deferred", second.context.records[-1].error)

    async def test_resume_can_include_a_new_requirement_in_the_same_message(self):
        agent = await self.setup_agent(["Done."], max_run_turns=1)
        await agent.run("Create first.txt.")
        b = await self.setup_agent(['<tf-write id="1" path="second.txt">2</tf-write>Ready.'],
                                   ['<tf-write id="2" path="first.txt">1</tf-write>Both.'])
        b.load_snapshot(agent.to_snapshot())
        await b.run("Continue. Create second.txt.")
        self.assertEqual(b.last_answer, "Both.")
        self.assertEqual([r.path for r in b.context.records], ["second.txt", "first.txt"])

    async def test_single_deadline_covers_waiting_for_user_steering(self):
        agent = await self.setup_agent(["Done."], max_run_seconds=0.15)
        closed = asyncio.Event()
        async def read_input():
            try:
                await asyncio.Future()
            finally:
                closed.set()
        agent.steering_source = read_input
        await asyncio.wait_for(agent.run("Start."), 2)
        self.assertTrue(closed.is_set())
        self.assertEqual(agent.stopped_reason, "max_run_seconds")
        self.assertIsNone(agent.last_answer)
        self.assertEqual(len(self.bodies), 1)

    async def test_host_timeout_is_distinct_from_the_agent_deadline(self):
        agent = await self.setup_agent(["unused"], max_run_seconds=None)
        agent._run_one_turn = AsyncMock(side_effect=TimeoutError("host clock"))
        with self.assertRaisesRegex(TimeoutError, "host clock"):
            await agent.run("Start.")
        self.assertEqual(agent.last_error, "host clock")
        self.assertEqual(agent.unfinished_request()["reason"], "error")

    async def test_async_acceptance_and_sync_contract_recheck_real_output(self):
        agent = await self.setup_agent(
            ['<tf-write id="1" path="ok.txt">draft</tf-write>Ready.'],
            ['<tf-append id="2" path="ok.txt">!</tf-append>Updated.'],
            ["READY"])
        checks = []
        async def verify_file():
            content = await asyncio.to_thread(self.out.read_bytes)
            checks.append(("disk", content))
            if not content.endswith(b"!"):
                return "Missing the final exclamation mark."
        def verify_reply():
            checks.append(("reply", agent.last_answer))
            if agent.last_answer != "READY":
                return "Reply with the release code."
        await agent.run("Complete the release.", check_completion=[verify_file, verify_reply])
        self.assertEqual(agent.stopped_reason, "completed")
        self.assertEqual(agent.last_answer, "READY")
        self.assertEqual(checks, [("disk", b"draft"), ("disk", b"draft!"), ("reply", "Updated."),
                                  ("disk", b"draft!"), ("reply", "READY")])
        self.assertEqual(self.out.read_bytes(), b"draft!")
        self.assertEqual(len(self.bodies), 3)
        self.assertEqual(len(agent.context.records), 2)

    async def test_verifier_cleanup_and_committed_work_survive_budget(self):
        agent = await self.setup_agent(['<tf-append id="1" path="ok.txt">A</tf-append>Saved.'],
                                      max_run_seconds=30)
        budget = asyncio.timeout(agent.config.max_run_seconds)
        done = asyncio.Event()
        async def check():
            # Expire the real asyncio deadline in the validator, not during a
            # slow thread-pool startup or file flush on a busy workstation.
            budget.reschedule(asyncio.get_running_loop().time())
            try:
                await asyncio.Future()
            finally:
                done.set()
        with patch("src.agent_loop.asyncio.timeout", return_value=budget):
            await asyncio.wait_for(agent.run("Create.", check_completion=check), 30)
        self.assertTrue(budget.expired())
        self.assertTrue(done.is_set())
        self.assertEqual(agent.stopped_reason, "max_run_seconds")
        self.assertEqual(agent.unfinished_request()["recent_writes"], ["receipt:1"])
        self.assertEqual(self.out.read_bytes(), b"A")
        self.assertIsNone(agent.last_answer)
        self.assertEqual(len(self.bodies), 1)

    async def test_correction_arriving_during_host_check_precedes_repair(self):
        agent = await self.setup_agent(["Initial."], ["Cancelled."])
        incoming = []
        async def steering():
            return [incoming.pop()] if incoming else []
        agent.steering_source = steering
        async def check():
            await asyncio.sleep(0)
            incoming.append({"prompt": "Cancel the old delivery."})
            return "EXPIRED_ACCEPTANCE"
        await agent.run("Create.", check_completion=check)
        self.assertEqual(len(self.bodies), 2)
        self.assertEqual(agent.last_answer, "Cancelled.")
        self.assertNotIn("EXPIRED_ACCEPTANCE", json.dumps(self.bodies))
        self.assertEqual(agent.conversation.current_input, "Cancel the old delivery.")
        self.assertEqual(len([e for e in self.events if e["type"] == "steering_applied"]), 1)
