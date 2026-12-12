"""Offline SDK and subprocess extension contracts, including reload and cancellation."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import SessionStore, ToolSpec, create_agent
from src.agent_loop import AgentLoop
from src.executor import ExecutionCancelled
from src.interfaces import CustomToolConfig
from src.tool_registry import TOOL_FLOW_CONFIRM, TOOL_KIND_EXEC
from test_stream_state import Wire, tag


NAME = "weigh_note"
ARGS = {"note": "第一份清单", "options": {"unit": "件"}}
SCHEMA = {"type": "object", "properties": {
    "note": {"type": "string"}, "options": {"type": "object"}, "hold": {"type": "boolean"}},
    "required": ["note", "options"]}

# Echoing bytes can mask a wrong code page on Windows. Count decoded characters
# inside the interpreter, and separately record how often it actually ran.
PLUGIN = """import json, sys, time
from pathlib import Path
data = json.load(sys.stdin)
with Path("calls.log").open("a", encoding="utf-8") as log:
    print(json.dumps(data), file=log)
print(str(len(data["note"])) + "/" + data["options"].get("unit", "missing"), flush=True)
if data.get("hold"):
    Path("ready").touch()
    time.sleep(30)
"""


class ExtensionContinuity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="extensions-"))).resolve()
        pack = self.root / "weigh"
        pack.mkdir()
        (pack / "entry.py").write_text(PLUGIN, encoding="utf-8")
        (pack / "thinkflow-plugin.json").write_text(json.dumps({
            "api_version": 1, "name": "shipping", "tools": [{
                "name": NAME, "description": "Count a note", "parameters": SCHEMA,
                "command": [sys.executable, "-B", "./entry.py"],
            }]}), encoding="utf-8")
        self.events = []

    def agent(self, *names, native=True, provider="openai", replies=(), approval=None):
        scripts = iter(replies)

        def respond(_request):
            return httpx.Response(200, stream=Wire([next(scripts)], provider))

        config = dict(base_url="https://fixture.invalid", model="offline", provider=provider, max_tokens=2048,
                      enable_native_tools=native, native_tools=list(names), max_retries=0,
                      compaction={"keep_recent_messages": 2}, security={"approval_mode": "request_all"},
                      context={"enabled": False}, interfaces={"plugins": ["weigh"], "skills": {"enabled": False}})
        client = httpx.AsyncClient(base_url=config["base_url"], transport=httpx.MockTransport(respond))
        with patch.object(AgentLoop, "_new_http_client", return_value=client):
            agent = create_agent(config, "", str(self.root), event_sink=self.events.append,
                                 approval_handler=approval or AsyncMock(return_value=True))
        self.addAsyncCleanup(agent.close)
        return agent

    def restore(self, old, *names, **options):
        path = self.root / "sessions" / "live.json"
        SessionStore(str(path)).save(old.to_snapshot(), history=False)
        resumed = self.agent(*names, **options)
        resumed.load_snapshot(SessionStore(str(path)).load())
        return resumed

    def calls(self):
        return [json.loads(line) for line in (self.root / "calls.log").read_text(encoding="utf-8").splitlines()]

    def test_provider_edits_cannot_mutate_another_agent_or_freeze_dynamic_schema(self):
        first = self.agent("read")
        second = self.agent("read")
        properties = first._openai_provider_tools()[0]["function"]["parameters"]["properties"]
        with patch.dict(properties):
            del properties["glob"]
            self.assertIn("glob", second._anthropic_provider_tools()[0]["input_schema"]["properties"])
            self.assertIn("glob", first.tool_registry.schemas(names={"read"})[0]["parameters"]["properties"])
        first.config.provider.native_tools = ["check"]
        old = first._openai_provider_tools()[0]["function"]["parameters"]
        first.file_checks.register("starts", "prefix", str.startswith)
        self.assertNotIn("starts", old["properties"])
        self.assertIn("starts", first._anthropic_provider_tools()[0]["input_schema"]["properties"])

    async def test_handler_can_consume_nested_arguments_without_rewriting_history_or_replay(self):
        calls = []

        async def unpack(data, *, call_id):
            unit = data["options"].pop("unit")
            calls.append((call_id, unit))
            return unit

        agent = self.agent("unpack")
        spec = ToolSpec("unpack", "notes", SCHEMA, pass_call_id=True)
        agent.tool_registry.register(spec, unpack)
        await agent._handle_traditional_tools([{"name": "unpack", "id": "note", "input": json.dumps(ARGS)}])
        saved = agent.messages[-2]["tool_calls"][0]["function"]["arguments"]
        self.assertEqual(json.loads(saved), ARGS)
        resumed = self.restore(agent, "unpack")
        resumed.tool_registry.register(spec, unpack)
        replay = await resumed._execute_traditional_result("unpack", json.loads(saved), tool_id="note")
        self.assertEqual(replay.content, "件")
        self.assertEqual(calls, [("note", "件")])

    async def test_text_plugin_and_native_calls_survive_compaction_without_repeat_execution(self):
        first = self.agent(NAME, native=False, replies=[tag(1, NAME, ARGS), "First.", "Continue."])
        await first.run("Measure.")
        await first.run("Continue.")
        self.assertEqual(first.context.records[0].stdout.strip(), "5/件")
        self.assertTrue(first.compact(force=True).changed)
        resumed = self.restore(first, NAME, provider="anthropic")
        replay = await resumed._execute_command(resumed.text_parser.feed(tag(1, NAME, ARGS))[0])
        self.assertEqual(replay.stdout.strip(), "5/件")
        collision = await resumed._execute_traditional_result(NAME, ARGS, tool_id="1")
        self.assertFalse(collision.success)
        resumed.approval_handler.assert_not_awaited()
        native = await resumed._execute_traditional_result(NAME, ARGS, tool_id="new")
        self.assertEqual(native.stdout.strip(), "5/件")
        self.assertEqual(self.calls(), [ARGS, ARGS])
        resumed.approval_handler.assert_awaited_once_with(NAME, ARGS)

    async def test_cancelled_plugin_keeps_output_and_does_not_restart_on_native_replay(self):
        agent = self.agent(NAME)
        args = {**ARGS, "hold": True}
        task = asyncio.create_task(agent._execute_traditional_result(NAME, args, tool_id="interrupted"))
        try:
            async with asyncio.timeout(8):
                while not (self.root / "ready").exists():
                    await asyncio.sleep(.01)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(agent.context.records[-1].status, "cancelled")
        resumed = self.restore(agent, NAME)
        replay = await resumed._execute_traditional_result(NAME, args, tool_id="interrupted")
        self.assertEqual(replay.status_str, "cancelled")
        self.assertEqual(replay.stdout.strip(), "5/件")
        self.assertIn("5/件", resumed.context.recall(replay.output_refs["stdout"]))
        self.assertEqual(self.calls(), [args])
        resumed.approval_handler.assert_not_awaited()

    async def test_cancel_after_exit_preserves_plugin_confirmation_and_artifact_path(self):
        agent = self.agent("quiet", "image_generate")
        quiet = CustomToolConfig("quiet", "test", {}, [sys.executable, "-B", "-c", "pass"])
        agent.tool_registry.register(ToolSpec("quiet", "test", {}, kind=TOOL_KIND_EXEC),
                                     agent.interfaces.custom_tool_handler(quiet))
        image = agent.config.interfaces.image_generation
        image.enabled, image.provider = True, "command"
        image.command = [sys.executable, "-B", "-c",
                         "import json,pathlib,sys; pathlib.Path(json.load(sys.stdin)['output_path']).write_bytes(b'ok')"]
        target = self.root / "label-FIXTURE_MARKER.txt"
        agent.executor.output_secrets.add("FIXTURE_MARKER")
        shown = str(target).replace("FIXTURE_MARKER", "[REDACTED]")
        settle = agent.executor._settle_output_capture

        for name, args, content in (("quiet", {}, "quiet ok"),
                                    ("image_generate", {"prompt": "fixture", "output_path": str(target)},
                                     "image_generate ok\noutput_path: " + shown)):
            ready, release = asyncio.Event(), asyncio.Event()

            async def pause_cleanup(*params):
                value = await settle(*params)
                ready.set()
                await release.wait()
                return value

            with patch.object(agent.executor, "_settle_output_capture", pause_cleanup):
                task = asyncio.create_task(agent._execute_traditional_result(name, args, tool_id=name))
                try:
                    await asyncio.wait_for(ready.wait(), 8)
                finally:
                    task.cancel()
                    release.set()
                    with self.assertRaises(ExecutionCancelled) as raised:
                        await task
            self.assertTrue(raised.exception.result.success)
            self.assertEqual(raised.exception.result.content, content)
            replay = await agent._execute_traditional_result(name, args, tool_id=name)
            self.assertEqual((replay.status_str, replay.content), ("success", content))
        self.assertEqual(target.read_bytes(), b"ok")

    async def test_sdk_replacement_owns_its_advertised_native_parameters(self):
        for provider in ("openai", "anthropic"):
            agent = self.agent("python", "read", provider=provider)
            for name, arguments in (("python", {"source": "fixture"}), ("read", {"path": 42, "offset": "start"})):
                properties = {k: {"type": "integer" if isinstance(v, int) else "string"} for k, v in arguments.items()}
                schema = {"type": "object", "properties": properties, "required": list(arguments)}
                handler = AsyncMock(return_value="replacement")
                agent.tool_registry.register(ToolSpec(name, "custom", schema), handler)
                self.assertTrue(agent.tool_registry.is_override(name))
                if provider == "openai":
                    shown = {s["function"]["name"]: s["function"]["parameters"] for s in agent._openai_provider_tools()}
                else:
                    shown = {s["name"]: s["input_schema"] for s in agent._anthropic_provider_tools()}
                self.assertEqual(shown[name], schema)
                result = await agent._execute_traditional_result(name, arguments, tool_id=name)
                self.assertTrue(result.success, result.error)
                handler.assert_awaited_once_with(arguments)

    async def test_inactive_or_excluded_sdk_handler_is_not_approved_or_dispatched(self):
        agent = self.agent("ship")
        ready = False
        handler = AsyncMock(return_value="done")
        agent.tool_registry.register(ToolSpec("ship", "dispatch", SCHEMA, kind=TOOL_KIND_EXEC,
                                              flow=TOOL_FLOW_CONFIRM, available=lambda: ready), handler)
        self.assertEqual(agent._openai_provider_tools(), [])
        self.assertFalse((await agent._execute_traditional_result("ship", ARGS, tool_id="offline")).success)
        ready = True
        agent.config.provider.disabled_native_tools = ["ship"]
        self.assertFalse((await agent._execute_traditional_result("ship", ARGS, tool_id="excluded")).success)
        handler.assert_not_awaited()
        agent.approval_handler.assert_not_awaited()
        self.assertEqual([e["status"] for e in self.events if e["type"] == "tool_completed"], ["failed", "failed"])

    async def test_approval_cannot_mutate_the_input_or_native_history(self):
        async def preview(_name, data):
            data["options"].pop("unit")
            return True
        approval = AsyncMock(side_effect=preview)
        agent = self.agent(NAME, approval=approval)
        await agent._handle_traditional_tools([{"id": "call", "name": NAME, "input": json.dumps(ARGS)}])
        approval.assert_awaited_once()
        self.assertEqual(self.calls(), [ARGS])
        self.assertEqual(json.loads(agent.messages[-2]["tool_calls"][0]["function"]["arguments"]), ARGS)

    async def test_current_handler_availability_is_checked_again_after_approval(self):
        for change in ("offline", "replace"):
            with self.subTest(change=change):
                self.events.clear()
                original = AsyncMock(return_value="old")
                replacement = AsyncMock(return_value="new")
                active = True
                spec = ToolSpec("ship", "dispatch", SCHEMA, kind=TOOL_KIND_EXEC, flow=TOOL_FLOW_CONFIRM,
                                available=lambda: active)

                async def approve(name, data):
                    nonlocal active
                    if change == "offline":
                        active = False
                    else:
                        agent.tool_registry.register(spec, replacement)
                    return True

                approval = AsyncMock(side_effect=approve)
                agent = self.agent("ship", approval=approval)
                agent.tool_registry.register(spec, original)
                initial = agent.tool_registry.registration("ship")
                result = await agent._execute_traditional_result("ship", ARGS, tool_id="pending")
                self.assertFalse(result.success)
                self.assertEqual(agent.tool_registry.registration("ship") is initial, change == "offline")
                self.assertEqual(agent.tool_registry.is_available("ship"), change == "replace")
                approval.assert_awaited_once()
                original.assert_not_awaited()
                replacement.assert_not_awaited()
                self.assertEqual(sum(e["type"] == "approval_required" for e in self.events), 1)
