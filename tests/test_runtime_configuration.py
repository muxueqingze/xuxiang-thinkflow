"""Provider switching and workspace assembly preserve configuration scope."""
import contextlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.cli import main, switch_model
from src.configuration import Configuration, redact_config
from src.model_registry import merge_active_provider
from src.parser import Command
from src.runtime import build_agent_config, build_provider_profiles, create_agent


class RuntimeConfigurationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='thinkflow-runtime-config-'))).resolve()
        self.enterContext(patch('src.cli.renderer.render_info'))
        self.error = self.enterContext(patch('src.cli.renderer.render_error'))

    def profiles(self, config):
        return {profile.name: profile for profile in build_provider_profiles(config)}

    def provider_config(self):
        return {'active_provider': 'first', 'providers': {
            'first': {'api_key': 'first-secret', 'base_url': 'https://first.invalid', 'model': 'first'},
            'keyless': {'base_url': 'https://keyless.invalid', 'model': 'second'},
            'own': {'api_key': 'own-secret', 'base_url': 'https://own.invalid', 'model': 'third'}}}

    async def test_profile_key_never_reaches_keyless_provider_after_switch(self):
        config = merge_active_provider(self.provider_config())
        for values in (config, merge_active_provider(config)):
            profiles = self.profiles(values)
            self.assertEqual(profiles['first'].api_key, 'first-secret')
            self.assertEqual(profiles['keyless'].api_key, '')
            self.assertEqual(profiles['own'].api_key, 'own-secret')
        agent = create_agent(config, '', str(self.root), event_sink=lambda _: None)
        self.addAsyncCleanup(agent.close)
        switch_model(agent, 'keyless/second')
        self.assertEqual(agent.config.provider.api_key, '')
        self.assertNotIn('first-secret', str(agent.client.headers))
        selected = merge_active_provider(config, 'keyless')
        self.assertEqual(selected.get('api_key', ''), '')

    def test_global_key_is_inherited_without_reusing_active_profile_key(self):
        raw = {**self.provider_config(), 'api_key': 'global-secret'}
        for config in (raw, merge_active_provider(raw), merge_active_provider(merge_active_provider(raw))):
            with self.subTest(merged='_active_provider_merged' in config):
                profiles = self.profiles(config)
                self.assertEqual(profiles['keyless'].api_key, 'global-secret')
                self.assertEqual(profiles['own'].api_key, 'own-secret')
                self.assertNotIn('global-secret', json.dumps(redact_config(config)))
        selected = merge_active_provider(merge_active_provider(raw), 'keyless')
        self.assertEqual(selected['api_key'], 'global-secret')

    def test_layered_global_key_and_invocation_override_remain_global(self):
        for global_layer in ({}, {'api_key': 'global-secret'}):
            for override in ({}, {'api_key': 'invocation-secret'}):
                with self.subTest(global_layer=bool(global_layer), override=bool(override)):
                    config, _ = Configuration(self.root, [('user', global_layer),
                        ('project', self.provider_config())]).resolve(override, use_env=False)
                    profiles = self.profiles(config)
                    self.assertEqual(profiles['first'].api_key, override.get('api_key', 'first-secret'))
                    self.assertEqual(profiles['keyless'].api_key, override.get('api_key', global_layer.get('api_key', '')))
                    self.assertEqual(profiles['own'].api_key, 'own-secret')
                    shown = json.dumps(redact_config(config))
                    for secret in ('first-secret', 'global-secret', 'invocation-secret', 'own-secret'):
                        self.assertNotIn(secret, shown)

    def test_environment_key_is_global_even_with_an_active_profile_key(self):
        with patch.dict(os.environ, {'THINKFLOW_API_KEY': 'environment-secret'}):
            config, _ = Configuration(self.root, [('user', self.provider_config())]).resolve()
        profiles = self.profiles(config)
        self.assertEqual(profiles['first'].api_key, 'first-secret')
        self.assertEqual(profiles['keyless'].api_key, 'environment-secret')
        self.assertEqual(profiles['own'].api_key, 'own-secret')

    def test_cli_key_overrides_survive_provider_switches(self):
        config_path = self.root / 'config.json'
        cases = (
            (None, ['--api-key', 'cli-secret'], 'cli-secret', 'cli-secret'),
            ('global-secret', ['--api-key', 'cli-secret'], 'cli-secret', 'cli-secret'),
            ('global-secret', [], 'first-secret', 'global-secret'),
            ('global-secret', ['--set', 'api_key=set-secret'], 'set-secret', 'set-secret'),
            ('global-secret', ['--api-key', 'cli-secret', '--set', 'api_key=set-secret'],
             'set-secret', 'set-secret'),
        )
        for global_key, arguments, active_key, inherited_key in cases:
            with self.subTest(global_key=global_key, arguments=arguments):
                raw = self.provider_config()
                if global_key is not None:
                    raw['api_key'] = global_key
                config_path.write_text(json.dumps(raw), encoding='utf-8')

                async def check_switches(agent, *_args, **_kwargs):
                    self.assertEqual(agent.config.provider.api_key, active_key)
                    for selection, expected in (('keyless/second', inherited_key),
                                                ('own/third', 'own-secret'), ('first/first', active_key)):
                        switch_model(agent, selection)
                        self.assertEqual(agent.config.provider.api_key, expected)
                        self.assertEqual(agent.client.headers['Authorization'], f'Bearer {expected}')

                argv = ['thinkflow', '--config', str(config_path), '--cwd', str(self.root),
                        '--prompt', 'fixture', '--no-autosave', '--no-context', '--no-system-prompt',
                        *arguments]
                with patch.dict(os.environ, {'THINKFLOW_HOME': str(self.root / 'home')}, clear=True), \
                        patch('sys.argv', argv), patch('src.cli.single_run', side_effect=check_switches) as run:
                    main()
                run.assert_awaited_once()
        self.error.assert_not_called()

    def test_empty_profile_tool_lists_replace_global_lists(self):
        raw = {'active_provider': 'selected', 'native_tools': ['read'], 'disabled_native_tools': ['bash'],
               'providers': {'selected': {'native_tools': [], 'disabled_native_tools': []}}}
        merged = merge_active_provider(raw)
        for key in ('native_tools', 'disabled_native_tools'):
            self.assertEqual(merged[key], [])
        for config in (raw, merged):
            runtime = build_agent_config(config, system_prompt='')
            profile = runtime.provider.provider_profiles[0]
            self.assertEqual(profile.native_tools, [])
            self.assertEqual(profile.disabled_native_tools, [])

    def test_flat_empty_tool_lists_and_invocation_lists_keep_precedence(self):
        raw = {'active_provider': 'selected', 'native_tools': [], 'disabled_native_tools': [],
               'providers': {'selected': {'native_tools': ['read'], 'disabled_native_tools': ['bash']}}}
        profile = self.profiles(raw)['selected']
        self.assertEqual(profile.native_tools, [])
        self.assertEqual(profile.disabled_native_tools, [])
        raw['providers']['selected'] = {'native_tools': [], 'disabled_native_tools': []}
        override = {'native_tools': ['read'], 'disabled_native_tools': ['bash']}
        resolved, _ = Configuration(self.root, [('user', raw)]).resolve(override, use_env=False)
        profile = self.profiles(resolved)['selected']
        self.assertEqual(profile.native_tools, ['read'])
        self.assertEqual(profile.disabled_native_tools, ['bash'])

    async def test_relative_workspace_defaults_allow_its_files_only(self):
        workspace = self.root / 'project'
        workspace.mkdir()
        (self.root / 'outside.txt').write_text('outside')
        with contextlib.chdir(self.root):
            for config, cwd in (({'cwd': 'project'}, None), ({}, 'project')):
                with self.subTest(explicit_cwd=cwd):
                    agent = create_agent(config, '', cwd, event_sink=lambda _: None)
                    try:
                        self.assertEqual(agent.config.cwd, str(workspace))
                        self.assertEqual(agent.executor.cwd, str(workspace))
                        self.assertEqual(agent.executor.allowed_paths, [str(workspace)])
                        filename = f'inside-{cwd is not None}.txt'
                        result = await agent.executor.execute(Command('write', 'write', path=filename, content='inside'))
                        self.assertTrue(result.success, result.error)
                        result = await agent.executor.read(filename)
                        self.assertTrue(result.success, result.error)
                        self.assertEqual(result.content, 'inside')
                        outside = await agent.executor.read('../outside.txt')
                        self.assertFalse(outside.success)
                    finally:
                        await agent.close()

    async def test_model_delimiters_only_select_configured_providers(self):
        agent = create_agent(merge_active_provider(self.provider_config()), '', str(self.root), event_sink=lambda _: None)
        self.addAsyncCleanup(agent.close)
        for model in ('vendor/model', 'model:latest', 'vendor/model:latest'):
            with self.subTest(model=model):
                switch_model(agent, model)
                self.assertEqual(agent.config.provider.model, model)
                self.assertEqual(agent.config.provider.profile_name, 'first')
                self.assertEqual(agent.config.provider.base_url, 'https://first.invalid')
        for selection, model in (('own/vendor/model', 'vendor/model'), ('KEYLESS:model:latest', 'model:latest'),
                                 ('first:vendor/model', 'vendor/model')):
            with self.subTest(selection=selection):
                switch_model(agent, selection)
                self.assertEqual(agent.config.provider.model, model)
                self.assertEqual(agent.config.provider.profile_name, selection.split('/')[0].split(':')[0].lower())
        self.error.assert_not_called()


if __name__ == '__main__':
    unittest.main()
