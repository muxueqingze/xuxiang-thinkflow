"""Opt-in manifests, effective settings and selected tool schemas."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from src.runtime import create_agent, effective_config
from src.tool_registry import ToolSpec
from src.desktop_catalog import runtime_catalog


class PluginPackageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pack = self.root / "note tools"
        self.pack.mkdir()
        self.config = {"model": "fixture", "base_url": "https://fixture.invalid",
                       "context": {"enabled": False}, "interfaces": {"plugins": ["note tools"]}}
        self.tool = {"name": "note_lookup", "description": "Look up a ticket",
                     "parameters": {"type": "object", "properties": {}}, "command": ["python", "./lookup.py"]}

    def manifest(self, tools, version=1):
        (self.pack / "thinkflow-plugin.json").write_text(json.dumps({
            "api_version": version, "name": "notes", "tools": tools}), encoding="utf8")

    def agent(self, config):
        agent = create_agent(config, cwd=str(self.root), event_sink=lambda _: None)
        self.addAsyncCleanup(agent.close)
        return agent

    def test_explicit_directory_skills_and_portable_configuration(self):
        self.manifest([self.tool])
        guide = self.pack / "skills" / "fixture-notes" / "SKILL.md"
        guide.parent.mkdir(parents=True)
        guide.write_text("---\nname: fixture-notes\ndescription: Example\n---\nReceipt guide body", encoding="utf8")
        config = {**self.config, "tool_protocol": {"require_final_response": False}}
        shown = effective_config(config, cwd=str(self.root))
        self.assertEqual(shown['interfaces']['plugins'], ["note tools"])
        self.assertEqual(shown['interfaces']['custom_tools'], [])
        self.assertFalse(shown['tool_protocol']['require_final_response'])
        agent = self.agent(shown)
        catalog = runtime_catalog(agent)
        item = next(tool for tool in catalog['tools'] if tool['name'] == 'note_lookup')
        self.assertEqual((item['plugin'], item['text_protocol'], item['flow']), ('notes', True, 'confirm'))
        self.assertEqual(catalog['plugins'], [{'name': 'notes', 'directory': str(self.pack.resolve())}])
        self.assertIn('Receipt guide body', agent.skill_manager.read_skill('fixture-notes'))
        self.assertNotIn('Receipt guide body', agent.build_system_prompt())
        empty = self.agent({**config, 'interfaces': {'plugins': []}})
        self.assertFalse(empty.tool_registry.has('note_lookup'))
        self.assertNotIn('note_lookup', empty.build_system_prompt())

    def test_manifest_errors_identify_the_package(self):
        for name, version, expected in [('read', 1, 'already registered'), ('bad.name', 1, 'invalid tool name'),
                                        ('note_lookup', 2, 'api_version')]:
            with self.subTest(name=name, version=version):
                self.manifest([{**self.tool, 'name': name}], version)
                with self.assertRaisesRegex(ValueError, 'thinkflow-plugin.json.*' + expected):
                    self.agent(self.config)
        self.manifest([self.tool, self.tool])
        with self.assertRaisesRegex(ValueError, 'already registered: note_lookup'):
            self.agent(self.config)

    async def test_filter_before_rendering_and_respect_sdk_overrides(self):
        for protocol in ('openai', 'anthropic'):
            agent = self.agent({**self.config, 'interfaces': {'web': {'enabled': False}, 'skills': {'enabled': False}},
                                'provider': protocol, 'max_tokens': 512, 'enable_native_tools': True,
                                'native_tools': ['read']})
            dynamic = Mock(return_value='hidden text')
            availability = Mock(return_value=True)

            async def handler(args, *, call_id):
                return call_id

            agent.tool_registry.register(ToolSpec('custom', dynamic, {}, pass_call_id=True, available=availability), handler)
            self.assertEqual(await agent.tool_registry.execute('custom', {}, call_id='abc'), 'abc')
            availability.assert_called_once_with()
            availability.reset_mock()  # The following projections must not inspect excluded tools.
            agent.build_request_body(agent.build_system_prompt())
            dynamic.assert_not_called()
            availability.assert_not_called()
            agent.config.provider.native_tools = []
            agent.config.provider.disabled_native_tools = ['custom']
            wire = json.dumps(agent.build_request_body(agent.build_system_prompt()))
            for hidden in ('hidden text', 'image_generate', 'web_search', 'list_skills'):
                self.assertNotIn(hidden, wire)
            dynamic.assert_not_called()
            availability.assert_not_called()
            agent.tool_registry.register(ToolSpec('image_generate', 'SDK renderer', {}), handler, pass_call_id=True)
            agent.config.provider.native_tools = ['image_generate']
            self.assertIn('SDK renderer', json.dumps(agent.build_request_body(agent.build_system_prompt())))
