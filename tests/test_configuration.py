"""User defaults, project overrides, CLI edits and the public runtime agree."""
import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.configuration import (Configuration, load_configuration, merge_settings,
                               read_config, redact_config, write_config)
from src.provider import (AnthropicProvider, ProviderConfig, ProviderProfileConfig, anthropic_thinking_options,
                          openai_thinking_options, thinking_kind, thinking_label, thinking_setting)


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='thinkflow-configuration-')
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / 'home'
        self.project = self.root / 'project'
        self.project.mkdir()
        self.environment = patch.dict(os.environ, {'THINKFLOW_HOME': str(self.home)})
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temp.cleanup()
        self.assertFalse(self.root.exists())

    def global_settings(self):
        value = {'active_provider': 'local', 'providers': {'local': {
            'provider': 'openai', 'base_url': 'https://example.test', 'api_key': 'fixture-secret', 'model': 'first'}},
            'context': {'enabled': False}, 'compaction': {'enabled': True, 'max_chars': 150000},
            'native_tools': ['read', 'python']}
        write_config(self.home / 'config.json', value)
        return value

    def test_unknown_execution_policies_fail_when_loaded(self):
        from src.security import SecurityPolicy
        for key, value in (("bash_policy", "always"), ("approval_mode", "request-all")):
            with self.subTest(field=key), self.assertRaisesRegex(ValueError, key):
                SecurityPolicy.from_config({"security": {key: value}}, str(self.project))

    def test_quoted_values_remain_redacted_across_punctuation_and_escapes(self):
        from src.security import SecurityPolicy
        policy = SecurityPolicy()
        source = (r'{"api_key": "alpha \"beta\" gamma", "safe": true}' + "\n"
                  "DB_PASSWORD='test, words here' # demo\npassword=fixture")
        self.assertEqual(policy.redact_text(source),
                         '{"api_key": "[REDACTED]", "safe": true}\n'
                         "DB_PASSWORD='[REDACTED]' # demo\npassword=[REDACTED]")

    def test_starter_config_does_not_pin_permissions_when_switching_profiles(self):
        from src.cli import write_config_template
        from src.runtime import build_agent_config
        path = self.project / "starter.json"
        with patch.dict(os.environ, {"THINKFLOW_API_KEY": "fixture-private-value"}):
            write_config_template(str(path))
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn("fixture-private-value", raw)
        template = json.loads(raw)
        self.assertNotIn("allowed_roots", template["security"])
        for profile in ("read-only", "locked", "balanced", "open"):
            template["security"]["profile"] = profile
            actual = build_agent_config(template, "", str(self.project))
            defaults = build_agent_config({"security": {"profile": profile}}, "", str(self.project))
            self.assertEqual(actual.security, defaults.security)
            self.assertEqual(actual.compaction, defaults.compaction)
            self.assertEqual(actual.interfaces, defaults.interfaces)

    def test_project_inherits_provider_and_replaces_only_requested_settings(self):
        self.global_settings()
        write_config(self.project / '.thinkflow/config.json', {
            'model': 'project-model', 'compaction': {'enabled': False},
            'native_tools': [], 'max_auto_continues': 0, 'max_run_turns': None})
        config, sources = load_configuration(self.project).resolve(use_env=False)
        self.assertEqual(config['model'], 'project-model')
        self.assertEqual(config['api_key'], 'fixture-secret')
        self.assertEqual(config['compaction'], {'enabled': False, 'max_chars': 150000})
        self.assertEqual(config['native_tools'], [])
        self.assertEqual(config['max_auto_continues'], 0)
        self.assertIsNone(config['max_run_turns'])
        self.assertEqual(sources['model'], str(self.project / '.thinkflow/config.json'))
        self.assertEqual(sources['compaction.max_chars'], str(self.home / 'config.json'))
        self.assertNotIn('fixture-secret', json.dumps(redact_config(config)))

    def test_explicit_file_is_isolated_and_missing_or_broken_dedicated_file_is_an_error(self):
        self.global_settings()
        isolated = self.root / 'isolated.json'
        write_config(isolated, {'compaction': {'enabled': False}})
        values, _ = load_configuration(self.project, config_path=isolated).resolve(use_env=False)
        self.assertNotIn('providers', values)
        self.assertNotIn('api_key', values)
        with self.assertRaises(FileNotFoundError):
            load_configuration(self.project, config_path=self.root / 'missing.json')
        write_config(self.project / 'config.json', {'application': 'unrelated'})
        self.assertEqual(len(load_configuration(self.project).layers), 1)
        (self.project / '.thinkflow').mkdir()
        (self.project / '.thinkflow/config.json').write_bytes(b'{broken')
        with self.assertRaises(json.JSONDecodeError):
            load_configuration(self.project)

    def test_profile_selection_invocation_override_and_source_map(self):
        stack = Configuration(self.project, [('user', {
            'active_provider': 'a', 'model': 'flat',
            'providers': {'a': {'model': 'model-a'}, 'b': {'model': 'model-b'}},
            'compaction': {'max_chars': 1000}}), ('project', {'compaction': None})])
        values, sources = stack.resolve({'active_provider': 'b', 'model': 'once'}, use_env=False)
        self.assertEqual(values['model'], 'once')
        self.assertEqual(sources['model'], 'command line')
        self.assertNotIn('compaction.max_chars', sources)
        values, _ = stack.resolve({'active_provider': ''}, use_env=False)
        self.assertEqual(values['model'], 'flat')
        self.assertEqual(values['active_provider'], '')
        self.assertEqual(stack.raw()['active_provider'], 'a')
        values, _ = stack.resolve({'providers': {'a': {'model': 'overridden'}}}, use_env=False)
        self.assertEqual(values['model'], 'overridden')
        env_stack = Configuration(self.project, [('user', {'providers': {'a': {'model': 'A'}}})])
        with patch.dict(os.environ, {'THINKFLOW_ACTIVE_PROVIDER': 'a'}):
            _, origins = env_stack.resolve()
        self.assertEqual(origins['active_provider'], 'env:THINKFLOW_ACTIVE_PROVIDER')

    def test_cli_changes_are_sparse_and_unset_restores_inheritance(self):
        from src.config_cli import main
        self.global_settings()
        def command(*args):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main([*args, '--cwd', str(self.project)]), 0)
            return output.getvalue()
        command('set', 'compaction.max_chars', '9000', '--project')
        self.assertEqual(read_config(self.project / '.thinkflow/config.json'), {'compaction': {'max_chars': 9000}})
        data = json.loads(command('get', 'compaction.max_chars', '--sources'))
        self.assertEqual(data['value'], 9000)
        self.assertEqual(data['source'], str(self.project / '.thinkflow/config.json'))
        command('unset', 'compaction.max_chars', '--project')
        self.assertEqual(json.loads(command('get', 'compaction.max_chars')), 150000)
        self.assertNotIn('fixture-secret', command('show'))
        before = (self.home / 'config.json').read_bytes()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            command('set', 'max_read_chars', 'invalid')
        self.assertEqual((self.home / 'config.json').read_bytes(), before)

    @unittest.skipUnless(shutil.which('node'), 'desktop requires Node.js')
    def test_desktop_and_runtime_accept_the_same_settings_before_handshake(self):
        from src.configuration import RUNTIME_CONFIG_FIELDS
        from src.desktop_service import DEFAULT_CONFIG

        result = subprocess.check_output(['node', '-p', "JSON.stringify(require('./desktop/settings.cjs'))"],
                                         cwd=Path(__file__).resolve().parents[1], timeout=20)
        desktop = json.loads(result)
        self.assertEqual(set(desktop['RUNTIME_CONFIG_FIELDS']), set(RUNTIME_CONFIG_FIELDS))
        self.assertEqual(desktop['DEFAULTS'], {k:v for k,v in DEFAULT_CONFIG.items() if k != 'api_key'})

    def test_public_runtime_has_no_cli_dependency_and_preview_matches_config(self):
        from src.runtime import build_agent_config, effective_config
        sparse = {'security': {'profile': 'read-only'}, 'compaction': {'max_chars': 5000},
                  'context': {'enabled': False}, 'enable_native_tools': False}
        runtime = build_agent_config(sparse, system_prompt='', cwd=str(self.project))
        view = effective_config(sparse, cwd=str(self.project))
        self.assertTrue(runtime.security.read_only)
        self.assertEqual(view['security']['bash_policy'], runtime.security.bash_policy)
        self.assertEqual(view['compaction']['max_chars'], runtime.compaction.max_chars)
        profile = build_agent_config({'active_provider': 'a', 'native_tools': [], 'thinking_mode': 'disabled',
            'providers': {'a': {'native_tools': ['read'], 'thinking_mode': 'enabled'}}}, system_prompt='')
        self.assertEqual(profile.provider.provider_profiles[0].native_tools, [])
        self.assertEqual(profile.provider.provider_profiles[0].thinking_mode, 'disabled')
        for context in ({'files': 7}, {'max_chars': 'invalid'}, {'enabled': 'false'}):
            with self.subTest(context=context), self.assertRaises((ValueError, TypeError)):
                build_agent_config({'context': context}, system_prompt='')
        completed = subprocess.run([sys.executable, '-B', '-c',
            "import sys; import src.runtime; assert 'src.cli' not in sys.modules; print('runtime independent')"],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_import_preserves_host_console_and_cli_chooses_utf8_on_entry(self):
        program = """import os, sys
from src import renderer
os.environ.pop("PYTHONIOENCODING", None)
console = renderer.console
from src.cli import main
assert sys.stdout.encoding == "ascii" and sys.stdout.errors == "strict"
assert renderer.console is console and "PYTHONIOENCODING" not in os.environ
sys.argv = ["thinkflow", "--version"]
main()
"""
        result = subprocess.run([sys.executable, '-B', '-c', program], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, timeout=20, env={**os.environ, 'PYTHONIOENCODING': 'ascii:strict'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('续想 ThinkFlow', result.stdout.decode('utf-8'))

    def test_public_cli_config_runs_without_model_or_credentials(self):
        env = {**os.environ, 'THINKFLOW_HOME': str(self.home), 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUTF8': '1'}
        root = Path(__file__).resolve().parents[1]
        command = [sys.executable, '-B', '-m', 'src.cli', 'config', 'set',
                   'compaction.enabled', 'false', '--project', '--cwd', str(self.project)]
        result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, encoding='utf-8', timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read_config(self.project / '.thinkflow/config.json'), {'compaction': {'enabled': False}})
        self.assertFalse((self.home / 'sessions').exists())


class ThinkingKindTests(unittest.TestCase):
    def test_gateway_deepseek_is_classified_deepseek_without_official_thinking_param(self):
        config = ProviderConfig(base_url="https://api.tokenlab.amd.com/v1",
                                model="DeepSeek-V4.1-Flash", thinking_mode="enabled")
        self.assertEqual(thinking_kind(config), "deepseek")
        options = openai_thinking_options(config)
        self.assertNotIn("thinking", options)
        self.assertIn("reasoning_effort", options)

    def test_official_deepseek_keeps_official_thinking_param(self):
        config = ProviderConfig(base_url="https://api.deepseek.com/v1",
                                model="deepseek-flash", thinking_mode="enabled")
        self.assertEqual(thinking_kind(config), "deepseek")
        self.assertIn("thinking", openai_thinking_options(config))

    def test_non_deepseek_gateway_stays_openai(self):
        config = ProviderConfig(base_url="https://api.tokenlab.amd.com/v1", thinking_mode="enabled")
        for model in ('gpt-6.2-sol', 'notdeepseekish', 'deepseek-ai/other-model'):
            config.model = model
            self.assertEqual(thinking_kind(config), "openai", model)
        config.model = 'vendor/DeepSeek-V4.1-Flash'
        self.assertEqual(thinking_kind(config), "deepseek")

    def test_gateway_deepseek_disabled_sends_explicit_none(self):
        config = ProviderConfig(base_url="https://api.tokenlab.amd.com/v1",
                                model="DeepSeek-V4.1-Flash", thinking_mode="disabled")
        self.assertEqual(openai_thinking_options(config), {"reasoning_effort": "none"})

    def test_official_deepseek_disabled_uses_official_thinking_param(self):
        config = ProviderConfig(base_url="https://api.deepseek.com/v1",
                                model="deepseek-flash", thinking_mode="disabled")
        self.assertEqual(openai_thinking_options(config), {"thinking": {"type": "disabled"}})

    def test_gateway_deepseek_maps_persisted_alias_effort(self):
        config = ProviderConfig(base_url="https://api.tokenlab.amd.com/v1",
                                model="DeepSeek-V4.1-Flash", thinking_mode="enabled",
                                reasoning_effort="xhigh")
        self.assertEqual(openai_thinking_options(config), {"reasoning_effort": "high"})
        self.assertEqual(thinking_setting(config), "high")

    def test_official_deepseek_maps_persisted_alias_effort(self):
        config = ProviderConfig(base_url="https://api.deepseek.com/v1",
                                model="deepseek-flash", thinking_mode="enabled",
                                reasoning_effort="medium")
        options = openai_thinking_options(config)
        self.assertEqual(options["reasoning_effort"], "high")
        self.assertIn("thinking", options)

    def test_persisted_enabled_none_matches_off_in_status_and_request(self):
        for endpoint, options in [('api.deepseek.com', {'thinking': {'type': 'disabled'}}),
                                  ('gateway.test', {'reasoning_effort': 'none'})]:
            with self.subTest(endpoint=endpoint):
                config = ProviderConfig(base_url='https://' + endpoint, model='DeepSeek-V4.1-Flash',
                                        thinking_mode='enabled', reasoning_effort='none')
                self.assertEqual(thinking_setting(config), 'off')
                self.assertEqual(openai_thinking_options(config), options)

    def test_anthropic_adaptive_thinking_options_and_labels(self):
        config = ProviderConfig(format='anthropic', base_url='https://example.test', model='claude',
                                max_tokens=8192, thinking_mode='adaptive', reasoning_effort='low',
                                thinking_budget=512)
        self.assertEqual(anthropic_thinking_options(config),
                         {'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'low'}})
        self.assertEqual(thinking_setting(config), 'low')
        self.assertEqual(thinking_label(config), 'adaptive · low')
        self.assertEqual(thinking_kind(config), 'anthropic')
        config.reasoning_effort = 'high'
        self.assertEqual(anthropic_thinking_options(config),
                         {'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'high'}})
        self.assertEqual(thinking_label(config), 'adaptive · high')

    def test_anthropic_enabled_budget_and_disabled_semantics_unchanged(self):
        config = ProviderConfig(format='anthropic', base_url='https://example.test', model='claude',
                                max_tokens=8192, thinking_mode='enabled', thinking_budget=1024,
                                reasoning_effort='low')
        self.assertEqual(anthropic_thinking_options(config),
                         {'thinking': {'type': 'enabled', 'budget_tokens': 1024}})
        self.assertEqual(thinking_setting(config), 1024)
        self.assertEqual(thinking_label(config), '1,024 tokens')
        config.thinking_budget = 0
        config.thinking_mode = 'disabled'
        self.assertEqual(anthropic_thinking_options(config), {})
        self.assertEqual(thinking_setting(config), 0)
        self.assertEqual(thinking_label(config), '关闭')

    def test_anthropic_disabled_clears_residual_thinking_budget(self):
        from src.provider import stream_body
        config = ProviderConfig(format='anthropic', base_url='https://example.test', model='claude',
                                max_tokens=8192, thinking_mode='disabled', thinking_budget=4096)
        self.assertEqual(anthropic_thinking_options(config), {})
        self.assertEqual(thinking_setting(config), 0)
        self.assertEqual(thinking_label(config), '关闭')
        body = stream_body(config, 'anthropic', [{'role': 'user', 'content': 'hi'}], 'system', None)
        self.assertNotIn('thinking', body)
        self.assertEqual(config.thinking_budget, 0)
        config.thinking_mode = 'enabled'
        self.assertEqual(anthropic_thinking_options(config), {})

    def test_sdk_thinking_mode_omission_is_distinct_from_disabled_and_none(self):
        for cls in (ProviderConfig, ProviderProfileConfig):
            for protocol, mode, expected in (
                ('anthropic', {}, ('enabled', 1024)),
                ('anthropic', {'thinking_mode': 'disabled'}, ('disabled', 0)),
                ('openai', {}, ('disabled', 0)),
            ):
                with self.subTest(cls=cls, protocol=protocol, mode=mode):
                    config = cls(format=protocol, max_tokens=8192, thinking_budget=1024, **mode)
                    self.assertEqual((config.thinking_mode, config.thinking_budget), expected)
            with self.assertRaisesRegex(ValueError, 'thinking_mode'):
                cls(format='anthropic', thinking_mode=None, thinking_budget=1024)
        from src.runtime import build_agent_config
        with self.assertRaisesRegex(ValueError, 'thinking_mode'):
            build_agent_config({'provider': 'anthropic', 'thinking_mode': None, 'thinking_budget': 1024}, '')

    def test_profile_switch_and_snapshot_clear_stale_disabled_budget(self):
        provider = ProviderConfig()
        profile = ProviderProfileConfig(name='p', format='anthropic', max_tokens=8192, thinking_budget=1024)
        provider.select_profile(profile, 'm')
        self.assertEqual((provider.thinking_mode, provider.thinking_budget), ('enabled', 1024))
        profile.thinking_mode = 'disabled'
        provider.select_profile(profile, 'n')
        self.assertEqual((provider.thinking_mode, provider.thinking_budget), ('disabled', 0))
        self.assertEqual(anthropic_thinking_options(provider), {})
        provider.thinking_budget = 4096
        self.assertEqual(provider.as_profile('snapshot').thinking_budget, 0)

    def test_adaptive_validation_rejects_wrong_format_and_invalid_efforts(self):
        with self.assertRaises(ValueError):
            ProviderConfig(format='openai', base_url='https://example.test', model='gpt', thinking_mode='adaptive')
        for effort in ('none', 'off', 'minimal', 'xhigh', 'bogus', ''):
            with self.subTest(effort=effort), self.assertRaises(ValueError):
                ProviderConfig(format='anthropic', base_url='https://example.test', model='claude',
                               max_tokens=8192, thinking_mode='adaptive', reasoning_effort=effort)
        from src.runtime import build_agent_config
        with self.assertRaises(ValueError):
            build_agent_config({'provider': 'openai', 'base_url': 'https://example.test', 'model': 'gpt',
                                'thinking_mode': 'adaptive'}, system_prompt='')
        with self.assertRaises(ValueError):
            build_agent_config({'provider': 'anthropic', 'base_url': 'https://example.test', 'model': 'claude',
                                'max_tokens': 8192, 'thinking_mode': 'adaptive', 'reasoning_effort': 'none'},
                               system_prompt='')
        runtime = build_agent_config({'provider': 'anthropic', 'base_url': 'https://example.test',
                                      'model': 'claude', 'max_tokens': 8192, 'thinking_mode': 'adaptive',
                                      'reasoning_effort': 'max'}, system_prompt='')
        self.assertEqual(anthropic_thinking_options(runtime.provider),
                         {'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'max'}})

    def test_anthropic_provider_stream_create_sends_adaptive_body(self):
        import httpx
        config = ProviderConfig(format='anthropic', base_url='https://example.test', model='claude',
                                max_tokens=8192, thinking_mode='adaptive', reasoning_effort='medium',
                                anthropic_prompt_cache=True)
        bodies = []

        async def scenario():
            provider = AnthropicProvider(config)
            async def send(request):
                bodies.append(json.loads(request.content))
                return httpx.Response(200, text='')
            await provider.client.aclose()
            provider.client = httpx.AsyncClient(base_url=config.base_url, transport=httpx.MockTransport(send))
            try:
                response = await provider.stream_create([{'role': 'user', 'content': 'hi'}], 'system')
                await response.aclose()
            finally:
                await provider.close()
        asyncio.run(scenario())
        self.assertEqual(bodies[0]['thinking'], {'type': 'adaptive'})
        self.assertEqual(bodies[0]['output_config'], {'effort': 'medium'})
        self.assertEqual(bodies[0]['max_tokens'], 8192)
        self.assertEqual(bodies[0]['cache_control'], {'type': 'ephemeral'})

    def test_runtime_adaptive_validation_defaults_provider_and_normalizes_effort(self):
        from src.configuration import validate_runtime_settings
        with self.assertRaises(ValueError):
            validate_runtime_settings({'thinking_mode': 'adaptive'})
        with self.assertRaises(ValueError):
            validate_runtime_settings({'provider': 'openai', 'thinking_mode': 'adaptive'})
        validate_runtime_settings({'provider': 'anthropic', 'thinking_mode': 'adaptive',
                                   'reasoning_effort': 'HIGH'})
        for effort in ('none', 'NONE', 'xhigh', 'bogus', None):
            with self.subTest(effort=effort), self.assertRaises(ValueError):
                validate_runtime_settings({'provider': 'anthropic', 'thinking_mode': 'adaptive',
                                           'reasoning_effort': effort})

    def test_adaptive_validation_uses_effective_profile_mode_and_effort(self):
        from src.configuration import validate_runtime_settings
        valid = {'active_provider': 'p', 'providers': {'p': {
            'provider': 'anthropic', 'model': 'm', 'base_url': 'https://example.test',
            'thinking_mode': 'adaptive', 'reasoning_effort': 'low'}}}
        validate_runtime_settings(valid)
        validate_runtime_settings({'active_provider': 'p', 'providers': {'p': {
            'provider': 'anthropic', 'model': 'm', 'base_url': 'https://example.test',
            'thinking_mode': 'adaptive'}}})
        for raw in (
            {'active_provider': 'p', 'providers': {'p': {
                'provider': 'anthropic', 'model': 'm', 'base_url': 'https://example.test',
                'thinking_mode': 'adaptive', 'reasoning_effort': 'none'}}},
            {'active_provider': 'p', 'providers': {'p': {
                'provider': 'anthropic', 'model': 'm', 'base_url': 'https://example.test',
                'reasoning_effort': 'none'}}, 'thinking_mode': 'adaptive'},
            {'active_provider': 'p', 'providers': {'p': {
                'provider': 'openai', 'model': 'm', 'base_url': 'https://example.test',
                'thinking_mode': 'adaptive', 'reasoning_effort': 'low'}}},
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                validate_runtime_settings(raw)

    def test_config_set_thinking_mode_disabled_zeroes_budget_and_stays_disabled(self):
        from src.config_cli import main as config_main
        with tempfile.TemporaryDirectory(prefix='thinkflow-config-set-') as root:
            root = Path(root).resolve()
            path = root / 'config.json'
            write_config(path, {'provider': 'anthropic', 'base_url': 'https://fixture.invalid', 'model': 'm',
                                'max_tokens': 8192, 'thinking_mode': 'enabled', 'thinking_budget': 4096})
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(config_main(['set', 'thinking_mode', 'disabled',
                                              '--config', str(path), '--cwd', str(root)]), 0)
            saved = read_config(path)
            self.assertEqual((saved.get('thinking_mode'), saved.get('thinking_budget')), ('disabled', 0))
            resolved, _ = Configuration(root, [('file', saved)]).resolve(use_env=False)
            self.assertEqual((resolved.get('thinking_mode'), resolved.get('thinking_budget')), ('disabled', 0))

    def test_adaptive_validation_uses_the_effective_provider(self):
        from src.configuration import validate_runtime_settings
        from src.runtime import build_agent_config
        raw = {'active_provider': 'p', 'providers': {'p': {
            'provider': 'openai', 'model': 'm', 'base_url': 'https://example.test'}}}
        with tempfile.TemporaryDirectory() as root:
            layers = Configuration(Path(root), [('global', raw)])
            resolved, _ = layers.resolve({'provider': 'anthropic', 'thinking_mode': 'adaptive',
                                          'model': 'm', 'base_url': 'https://example.test'}, use_env=False)
            validate_runtime_settings(resolved)
            agent_config = build_agent_config(resolved, '', root)
            self.assertEqual((agent_config.provider.format, agent_config.provider.thinking_mode),
                             ('anthropic', 'adaptive'))
        with self.assertRaisesRegex(ValueError, 'requires provider anthropic'):
            validate_runtime_settings({**raw, 'thinking_mode': 'adaptive'})
        anthropic_profile = {'active_provider': 'p', 'providers': {'p': {
            'provider': 'anthropic', 'model': 'm', 'base_url': 'https://example.test'}},
            'thinking_mode': 'adaptive'}
        validate_runtime_settings(anthropic_profile)
        with self.assertRaisesRegex(ValueError, 'requires provider anthropic'):
            validate_runtime_settings({'provider': 'openai', 'thinking_mode': 'adaptive'})

    def test_desktop_validation_accepts_only_anthropic_adaptive(self):
        from src.desktop_service import DEFAULT_CONFIG, DesktopService
        base = {**DEFAULT_CONFIG, 'provider': 'anthropic', 'base_url': 'https://example.test',
                'model': 'claude', 'max_tokens': 8192, 'thinking_mode': 'adaptive', 'reasoning_effort': 'high'}
        candidate = dict(base)
        DesktopService._validate_config(candidate)
        for patch in ({'provider': 'openai', 'thinking_mode': 'adaptive'},
                      {'reasoning_effort': 'xhigh'}, {'reasoning_effort': 'none'}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                DesktopService._validate_config({**base, **patch})


if __name__ == '__main__':
    unittest.main()
