"""Local plugin commands through the ordinary streamed tool and receipt paths."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

import httpx

from src.agent_loop import AgentConfig, AgentLoop
from src.interfaces import InterfaceConfig
from src.provider import ProviderConfig


NAME = "read_note"
ARGS = {"note": "output-27"}
TAG = '<tf-read_note id="1">{"note":"output-27"}</tf-read_note>'
EXAMPLE = TAG.replace('id="1"', 'id="9"')
MARKDOWN = f'Example `{EXAMPLE}`\n\n~~~xml\n{EXAMPLE}\n~~~\n'


def stream_response(provider_format, pieces):
    if provider_format == "anthropic":
        frames = []
        for index, (channel, text) in enumerate(pieces):
            kind = "text" if channel == "content" else "thinking"
            frames.append({"type": "content_block_start", "index": index,
                           "content_block": {"type": kind, kind: ""}})
            frames.append({"type": "content_block_delta", "index": index,
                           "delta": {"type": kind + "_delta", kind: text}})
            frames.append({"type": "content_block_stop", "index": index})
        frames.append({"type": "message_stop"})
    else:
        frames = [{"choices": [{"delta": {channel: text}}]} for channel, text in pieces]
        frames.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    return httpx.Response(200, text="".join("data: " + json.dumps(frame) + "\n\n" for frame in frames))


class PluginTextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        plugin = self.root / "notes"
        plugin.mkdir()
        (plugin / "thinkflow-plugin.json").write_text(json.dumps({
            "api_version": 1, "name": "notes", "tools": [{
                "name": NAME, "description": "Echo a note",
                "parameters": {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]},
                "command": ["python", "-c", "import sys,json; print('receipt:' + json.load(sys.stdin)['note'])"],
            }],
        }), encoding="utf-8")

    def agent(self, provider_format="openai"):
        provider = ProviderConfig(base_url="http://fixture.test", model="fixture", format=provider_format,
                                  enable_native_tools=False, max_tokens=2048)
        agent = AgentLoop(AgentConfig(cwd=str(self.root), interfaces=InterfaceConfig(plugins=["notes"]),
                                      provider=provider, require_final_response=True), event_sink=lambda _: None)
        self.addAsyncCleanup(agent.close)
        agent.config.security.approval_mode = "request_all"
        agent.approval_handler = AsyncMock(return_value=True)
        return agent

    async def test_stream_feedback_markdown_and_restored_receipt(self):
        for provider_format, live_channel in (("openai", "reasoning_content"), ("anthropic", "content")):
            with self.subTest(provider_format=provider_format):
                agent = self.agent(provider_format)
                events, requests = [], []
                agent.events.observers.append(events.append)

                def respond(request):
                    requests.append(json.loads(request.content))
                    if len(requests) == 1:
                        pieces = [("reasoning_content", MARKDOWN)]
                        if live_channel == "content":
                            pieces.append(("content", MARKDOWN + TAG + "Speculative answer."))
                        else:
                            pieces.extend([("content", MARKDOWN), (live_channel, TAG[:7]), (live_channel, TAG[7:])])
                    else:
                        self.assertEqual(len(requests), 2)
                        self.assertIn("receipt:output-27", json.dumps(requests[-1]["messages"]))
                        pieces = [("content", "Finished.")]
                    return stream_response(provider_format, pieces)

                await agent.client.aclose()
                agent.client = httpx.AsyncClient(base_url="http://fixture.test", transport=httpx.MockTransport(respond))
                await agent.run("Use the notes plugin.")
                self.assertEqual(agent.stopped_reason, "completed")
                self.assertEqual(len(requests), 2)
                system = json.dumps(requests[0].get("system", requests[0]["messages"][0]), ensure_ascii=False)
                self.assertIn("Echo a note", system)
                self.assertNotIn("tools", requests[0])
                visible = "".join(e["text"] for e in events if e["type"] == "text_delta")
                self.assertEqual(visible, MARKDOWN + "Finished.")
                agent.approval_handler.assert_awaited_once_with(NAME, ARGS)
                self.assertEqual([(r.id, r.tool, r.flow, r.risk, r.status) for r in agent.context.records],
                                 [("1", NAME, "confirm", "high", "success")])
                restored = self.agent(provider_format)
                restored.load_snapshot(agent.to_snapshot())
                replay = await restored._execute_command(restored.text_parser.feed(TAG)[0])
                self.assertTrue(replay.success)
                self.assertIn("receipt:output-27", replay.stdout)
                restored.approval_handler.assert_not_awaited()

    async def test_profile_changes_filter_text_and_native_calls_and_prompt(self):
        agent = self.agent()
        self.assertIn(NAME, agent.build_system_prompt())
        provider = agent.config.provider
        provider.native_tools = ["read"]
        self.assertNotIn(NAME, agent.build_system_prompt())
        denied = await agent._execute_command(agent.parser.feed(TAG)[0])
        self.assertFalse(denied.success)
        self.assertIn("disabled", denied.error)
        provider.enable_native_tools = True
        provider.native_tools = [NAME]
        self.assertNotIn(NAME, agent.build_system_prompt())
        self.assertEqual([t["function"]["name"] for t in agent._openai_provider_tools()], [NAME])
        self.assertEqual([t["name"] for t in agent._anthropic_provider_tools()], [NAME])
        provider.disabled_native_tools = [NAME]
        refused = await agent._execute_traditional_result(NAME, ARGS, tool_id="call_denied")
        self.assertFalse(refused.success)
        self.assertEqual(agent._openai_provider_tools(), [])
        provider.disabled_native_tools = []
        agent.config.security.read_only = True
        readonly = await agent._execute_command(agent.parser.feed(TAG.replace('id="1"', 'id="2"'))[0])
        self.assertFalse(readonly.success)
        self.assertIn("read-only", readonly.error)
        agent.approval_handler.assert_not_awaited()
        agent.config.security.read_only = False
        agent.approval_handler.return_value = False
        rejected = await agent._execute_command(agent.parser.feed(TAG.replace('id="1"', 'id="3"'))[0])
        self.assertFalse(rejected.success)
        self.assertIn("APPROVAL DENIED", rejected.error)
        agent.approval_handler.assert_awaited_once_with(NAME, ARGS)

    async def test_json_object_required_and_no_legacy_plugin_spelling(self):
        agent = self.agent()
        invalid = await agent._execute_command(agent.text_parser.feed('<tf-read_note id="2">[]</tf-read_note>')[0])
        self.assertFalse(invalid.success)
        self.assertIn("JSON", invalid.error)
        agent.approval_handler.assert_not_awaited()
        parser = type(agent.parser)(True, plugin_tools=(NAME,))
        commands = parser.feed('<read_note id="9">{}</read_note><tf-read_note_extra id="5"/> ' + TAG)
        self.assertEqual([(c.id, c.tool) for c in commands], [("1", NAME)])
