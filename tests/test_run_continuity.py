"""Admission, host verification and interruption share the same run boundary."""
import asyncio
import json
from unittest.mock import AsyncMock

from src import Command, ExecutionResult
from src.session import SessionStore
from test_decision_checks import DecisionFixture
from test_stream_completion_regression import Stream, native_write


class RunContinuity(DecisionFixture):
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
                                      max_run_seconds=0.2)
        done = asyncio.Event()
        async def check():
            try:
                await asyncio.Future()
            finally:
                done.set()
        await asyncio.wait_for(agent.run("Create.", check_completion=check), 2)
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
