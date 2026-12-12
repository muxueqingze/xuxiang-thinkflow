"""A conflict may carry a fresh observation, never a silent second mutation."""
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from src import create_agent, ExecutionResult
from src.tool_registry import ToolSpec
from test_stream_state import Wire
from test_stream_completion_regression import choice, Stream


EDIT = '<tf-edit id="1" path="a"><old>draft</old><new>ready</new></tf-edit>'
REVIEW = EDIT.replace('id="1"', 'id="2"') + 'Updated.'
EXTERNAL = b'# external\ndraft\n'


class ConflictRefresh(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name, "a")

    async def scenario(self, *, enabled=True, protocol="openai", first=EDIT, second=REVIEW, partial=False,
                       prepare=None, limit=200_000, replacement=EXTERNAL):
        self.events, self.bodies = [], []
        self.path.write_bytes(b'draft\nold\n')
        config = {"model":"fixture", "provider":protocol, "base_url":"https://fixture.invalid", "max_tokens":4096,
                  "context":{"enabled":False}, "enable_native_tools":isinstance(first, Stream)}
        if enabled is not None:
            config["tool_protocol"] = {"refresh_on_conflict": enabled}
        agent = create_agent(config, cwd=str(self.path.parent), event_sink=self.events.append)
        self.addAsyncCleanup(agent.close)
        await agent.client.aclose()
        await agent.executor.read('a', limit=1 if partial else None)
        self.path.write_bytes(replacement)
        agent.executor.max_read_chars = limit
        if prepare:
            prepare(agent)
        def request(req):
            self.bodies.append(json.loads(req.content))
            self.assertEqual(self.path.read_bytes(), replacement)
            reply = [first, second, "Stopped."][len(self.bodies)-1]
            return httpx.Response(200, stream=reply if isinstance(reply, Stream) else Wire([reply], protocol))
        agent.client = httpx.AsyncClient(base_url="https://fixture.invalid", transport=httpx.MockTransport(request))
        await agent.run("Update the draft. Keep other changes.")
        return agent

    async def test_feedback_and_new_decision_share_the_same_request(self):
        for protocol in ("openai", "anthropic"):
            with self.subTest(protocol=protocol):
                a = await self.scenario(protocol=protocol)
                self.assertEqual(len(self.bodies), 2)
                self.assertEqual([r.status for r in a.context.records], ["conflict","success","success"])
                payload = json.dumps(self.bodies[1], ensure_ascii=False)
                self.assertIn("# external", payload)
                self.assertIn("revision_conflict", payload)
                self.assertNotIn("thinkflow_reads", payload)
                self.assertEqual(self.path.read_bytes(), b'# external\nready\n')
                self.assertEqual([e["channel"] for e in self.events if e["type"] == "tool_started"],
                                 ["text", "refresh", "text"])

    async def test_native_error_keeps_error_flag_and_receives_one_observation(self):
        edit = choice({"tool_calls":[{"id":"edit-1","index":0,"function":{"name":"edit",
                       "arguments":json.dumps({"path":"a","old_text":"draft","new_text":"ready"})}}]}, "tool_calls")
        agent = await self.scenario(first=Stream(edit, "[DONE]"))
        sent = self.bodies[1]["messages"][-1]
        self.assertEqual(sent["role"], "tool")
        self.assertIn('status="conflict"', sent["content"])
        self.assertEqual(sent["content"].count("# external"), 1)
        self.assertEqual([r.injected for r in agent.context.records[:2]], [1,1])
        self.assertEqual(self.path.read_bytes(), b'# external\nready\n')

    async def test_no_refresh_by_default_for_range_or_for_explicit_compare(self):
        for options in ({"enabled":None}, {"partial":True}, {"first":EDIT.replace('path=', 'match="file" path=')}):
            with self.subTest(options=options):
                a = await self.scenario(second="Stopped.", **options)
                self.assertEqual([r.status for r in a.context.records], ["conflict"])
                self.assertNotIn("# external", json.dumps(self.bodies[1]))
                self.assertEqual(self.path.read_bytes(), EXTERNAL)

    async def test_limited_feedback_never_grants_an_unseen_edit(self):
        a = await self.scenario(limit=4)
        self.assertTrue(a.context.records[1].truncated)
        self.assertEqual([r.status for r in a.context.records], ["conflict","success","conflict"])
        self.assertEqual(self.path.read_bytes(), EXTERNAL)

    async def test_unknown_refresh_stops_before_request_and_write(self):
        async def uncertain(fields):
            return ExecutionResult(False, "read", status="unknown", error="custom observation unsettled")
        def override(agent):
            agent.tool_registry.register(ToolSpec("read", "custom", {}), uncertain)
        a = await self.scenario(prepare=override, second='<tf-write id="2" path="other">oops</tf-write>')
        self.assertEqual([r.status for r in a.context.records], ["conflict", "unknown"])
        self.assertEqual(a.stopped_reason, "unconfirmed_side_effect")
        self.assertEqual(len(self.bodies), 1)
        self.assertFalse((self.path.parent / "other").exists())

    async def test_no_unrequested_refresh_at_terminal_budget_or_after_steering(self):
        for limit in ("max_run_turns", "max_consecutive_failures", "steering"):
            with self.subTest(limit=limit):
                async def steer():
                    a.steering_source = None
                    return [{"prompt":"Stop, do not read anything more."}]
                def prepare(agent):
                    nonlocal a
                    a = agent
                    if limit == "steering":
                        agent.steering_source = steer
                    else:
                        setattr(agent.config, limit, 1)
                a = await self.scenario(prepare=prepare, second="Stopped.")
                self.assertEqual([r.status for r in a.context.records], ["conflict"])
                self.assertFalse(a.executor.has_pending_reads)
                self.assertEqual(len(self.bodies), 2 if limit == "steering" else 1)

    async def test_refresh_respects_host_authorization_and_tool_policy(self):
        async def blocked(command, fields):
            return "no read" if command.tool == "read" else ""
        def override(agent):
            agent._authorize_tool = blocked
        a = await self.scenario(second="Stop.", prepare=override)
        self.assertEqual([r.status for r in a.context.records], ["conflict","failed"])
        self.assertIn("no read", json.dumps(self.bodies[1]))
        self.assertNotIn("# external", json.dumps(self.bodies[1]))
        def unavailable(agent):
            agent.tool_registry.register(ToolSpec("read","custom",{},available=lambda:False), blocked)
        a = await self.scenario(second="Stop.", prepare=unavailable)
        self.assertEqual([r.status for r in a.context.records], ["conflict"])
        self.assertEqual(self.path.read_bytes(), EXTERNAL)
