"""Configuration scopes at runtime, including provider switches."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.cli import (build_model_selection_items, build_slash_completer, handle_slash_command, main,
                     render_models, set_sandbox_profile, switch_model, thinking_preset_value)
from src.configuration import Configuration, redact_config
from src.model_registry import ModelCatalog, merge_active_provider, provider_catalog
from src.runtime import build_agent_config, create_agent, effective_config


def settings():
    return {"active_provider": "first", "providers": {
        "first": {"api_key": "key-first", "base_url": "https://first.invalid", "model": "one"},
        "second": {"base_url": "https://second.invalid", "model": "two"},
        "third": {"api_key": "key-third", "base_url": "https://third.invalid", "model": "three"},
    }}


class RuntimeConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_flat_model_selection_and_refresh_do_not_change_session_identity(self):
        agent = create_agent({'base_url':'https://flat.invalid', 'model':'a', 'api_key':'demo', 'models':['a','b']}, '', self.root)
        self.addCleanup(lambda: asyncio.run(agent.close()))
        p = agent.config.provider
        self.assertEqual([x.value.model for x in build_model_selection_items(agent) if x.meta], ['a'])
        with patch("src.cli.discover_openai_models", return_value=ModelCatalog('default', p.base_url, ['b','c'])) as fetch, \
                patch("src.cli.renderer.console.print") as output:
            render_models(agent, refresh=True)
        fetch.assert_called_once()
        self.assertEqual(p.available_models, ['b','c'])
        self.assertIn('* a', ' '.join(str(item.args) for item in output.call_args_list))
        self.assertEqual(p.profile_name, '')
        chosen = next(x.value for x in build_model_selection_items(agent) if x.value.model == 'c')
        with patch("src.cli.renderer.render_info"):
            switch_model(agent, chosen)
        self.assertEqual((p.model, p.profile_name), ('c',''))

    def test_menu_and_typed_model_retain_the_same_live_options_and_endpoint(self):
        from prompt_toolkit.document import Document
        raw = settings()
        raw['providers']['first']['models'] = ['one', 'one-b']
        agent = create_agent(raw, '', self.root)
        self.addCleanup(lambda: asyncio.run(agent.close()))
        p = agent.config.provider
        p.max_tokens = 9000
        other = next(i for i in build_slash_completer(agent).get_completions(Document('/model tw'), None))
        self.assertEqual(other.text, 'second/two')
        with patch("src.cli.renderer.render_info"):
            switch_model(agent, 'one-b')
            self.assertEqual(p.max_tokens, 9000)
            switch_model(agent, next(item.value for item in build_model_selection_items(agent) if item.value.model == 'one'))
            self.assertEqual(p.max_tokens, 9000)
            switch_model(agent, other.text)
        self.assertEqual((p.profile_name,p.base_url,p.model),('second','https://second.invalid','two'))

    def test_same_name_with_rotated_credentials_replaces_the_client(self):
        import httpx

        agent = create_agent(settings(), "", self.root, client_factory=lambda **options: httpx.AsyncClient(
            **options, transport=httpx.MockTransport(lambda _: httpx.Response(200))))
        self.addCleanup(lambda: asyncio.run(agent.close()))
        previous = agent.client
        agent.config.provider.provider_profiles[0].api_key = "replacement-key"
        with patch("src.cli.renderer.render_info"):
            switch_model(agent, "first/one")
        self.assertTrue(previous.is_closed)
        self.assertEqual(agent.client.headers["Authorization"], "Bearer replacement-key")
        self.assertNotIn("replacement-key", agent.executor.redact_output("replacement-key"))

    def test_submitted_completions_match_the_thinking_and_permission_commands(self):
        from prompt_toolkit.document import Document
        agent = create_agent({'provider':'anthropic', 'thinking_budget':12000, 'max_tokens':24000}, '', self.root)
        self.addCleanup(lambda: asyncio.run(agent.close()))
        complete = build_slash_completer(agent).get_completions
        levels = [o.text for o in complete(Document('/thinking '), None)]
        self.assertIn('light', levels)
        self.assertIn('12000', levels)
        self.assertTrue(all(
            (value.startswith('adaptive:') and value.split(':', 1)[1] in ('low', 'medium', 'high', 'max'))
            or thinking_preset_value(value) is not None for value in levels))
        with patch("src.cli.renderer.render_error") as error:
            handle_slash_command('/sandbox unknown', agent)
        self.assertIn('read-only', error.call_args.args[0])

    def test_permission_change_preserves_process_limits_and_resets_access(self):
        agent = create_agent({'security':{'profile':'open', 'bash_timeout_seconds':42.5,
                                         'max_bash_output_chars':5000}}, '', self.root)
        self.addCleanup(lambda: asyncio.run(agent.close()))
        for target in ('read-only', 'workspace-write'):
            set_sandbox_profile(agent, target)
            policy = agent.config.security
            self.assertIs(agent.executor.security, policy)
            self.assertEqual((policy.bash_timeout_seconds, policy.max_bash_output_chars), (42.5, 5000))
            self.assertEqual(agent.executor.allowed_paths, policy.normalized_roots(str(self.root)))
            self.assertEqual(policy.allowed_roots, [str(self.root)])
            self.assertNotIn('*', policy.env_passthrough)
            self.assertFalse(policy.allow_sensitive_paths)
            self.assertEqual(policy.read_only, target == 'read-only')

    def test_doctor_runs_without_settings_and_never_discovers_models(self):
        configured = settings()
        configured['providers']['first'].update(model='auto', model_discovery={'enabled':True})
        configured['security'] = {'profile':'locked'}
        for raw in ({}, configured):
            layers = Configuration(self.root, [('user', raw)])
            with self.subTest(empty=not raw), patch.dict(os.environ, {'THINKFLOW_HOME':str(self.root)}, clear=True), \
                    patch('sys.argv', ['thinkflow','--cwd',str(self.root),'--doctor']), \
                    patch('src.cli.load_configuration', return_value=layers), \
                    patch('src.model_registry.discover_openai_models') as network, \
                    patch('src.cli.renderer.console.print') as output, self.assertRaises(SystemExit) as stopped:
                main()
            self.assertEqual(stopped.exception.code, 0)
            network.assert_not_called()
            rendered = ' '.join(str(c.args) for c in output.call_args_list)
            self.assertIn('ThinkFlow Doctor', rendered)
            self.assertIn('off' if raw else 'missing', rendered)

    def test_cli_appends_whole_paths_and_replaces_the_domain_allowlist(self):
        raw = {'context':{'files':'GUIDE.md'}, 'interfaces':{'skills':{'roots':'local-skills'},
               'web':{'allowed_domains':['*']}}}
        argv = ['thinkflow','--cwd',str(self.root),'--print-system-prompt', '--context-file','EXTRA.md',
                '--skill-root','shared-skills','--web-allow-domain','docs.example.org']
        with patch.dict(os.environ, {'THINKFLOW_HOME':str(self.root)}, clear=True), patch('sys.argv',argv), \
                patch('src.cli.load_configuration', return_value=Configuration(self.root,[('user',raw)])), \
                patch('src.cli.resolve_system_prompt',return_value='') as resolve, patch('builtins.print'):
            main()
        actual = resolve.call_args.args[0]
        self.assertEqual(actual['context']['files'], ['GUIDE.md','EXTRA.md'])
        self.assertEqual(actual['interfaces']['skills']['roots'], ['local-skills','shared-skills'])
        self.assertEqual(actual['interfaces']['web']['allowed_domains'], ['docs.example.org'])

    def test_auto_models_respect_each_profiles_own_preference_and_list_discovers_once(self):
        pair = ['glm-5.2','kimi-k2']
        raw = settings()
        raw['providers']['first'].update(model='auto', models=pair, model_preference=['kimi-k2'],
                                        model_discovery={'enabled':True})
        raw['providers']['second'].update(model='auto', models=pair, model_preference='kimi-k2')
        raw['providers']['third'].update(model='auto', models=pair)
        cfg = build_agent_config(raw, '', self.root).provider
        self.assertEqual([p.model for p in cfg.provider_profiles], ['kimi-k2','kimi-k2','glm-5.2'])
        self.assertEqual(cfg.model, 'kimi-k2')
        with patch.dict(os.environ, {'THINKFLOW_HOME':str(self.root)}, clear=True), \
                patch('sys.argv', ['thinkflow','--cwd',str(self.root),'--list-models']), \
                patch('src.cli.load_configuration', return_value=Configuration(self.root,[('user',raw)])), \
                patch('src.model_registry.discover_openai_models', return_value=ModelCatalog('first','https://first.invalid',pair)) as lookup, \
                patch('src.cli.renderer.console.print') as output:
            main()
        lookup.assert_called_once()
        self.assertIn('* kimi-k2', ' '.join(str(x.args) for x in output.call_args_list))

    def test_credentials_across_configuration_sources(self):
        for global_key in ("", "key-global"):
            raw = settings()
            raw["api_key"] = global_key
            layers = Configuration(self.root, [("user", {"api_key": global_key}), ("project", settings())])
            merged = merge_active_provider(raw)
            with patch.dict(os.environ, {"THINKFLOW_API_KEY": "key-env"}, clear=True):
                resolved, _ = layers.resolve()
                once, _ = layers.resolve({"api_key": "key-once"})
            for config, active_key, shared_key in (
                (raw, "key-first", global_key), (merged, "key-first", global_key),
                (merge_active_provider(merged), "key-first", global_key),
                (resolved, "key-first", global_key or "key-env"), (once, "key-once", "key-once"),
            ):
                with self.subTest(active_key=active_key, shared_key=shared_key):
                    runtime = build_agent_config(config, "", str(self.root)).provider
                    self.assertEqual(runtime.api_key, active_key)
                    self.assertEqual([p.api_key for p in runtime.provider_profiles],
                                     [active_key, shared_key, "key-third"])
                    selected = merge_active_provider(config, "second")
                    self.assertEqual(selected.get("api_key", ""), shared_key)
                    self.assertEqual(selected["base_url"], "https://second.invalid")
                    shown = json.dumps(redact_config(effective_config(config, str(self.root))))
                    for secret in ("key-first", "key-global", "key-env", "key-once", "key-third"):
                        self.assertNotIn(secret, shown)
                    self.assertNotIn("_provider_defaults", shown)

    def test_discovery_uses_selected_credentials(self):
        raw = settings()
        raw["api_key"] = "key-global"
        for profile in raw["providers"].values():
            profile["model_discovery"] = {"enabled": True}
        resolved, _ = Configuration(self.root, [("user", raw)]).resolve({"api_key": "key-once"}, use_env=False)
        for config, active, shared in ((raw, "key-first", "key-global"),
                                       (merge_active_provider(raw), "key-first", "key-global"),
                                       (resolved, "key-once", "key-once")):
            for name, expected in (("first", active), ("second", shared), ("third", "key-third")):
                with patch("src.model_registry.discover_openai_models") as discover:
                    provider_catalog(config, name)
                    self.assertEqual(discover.call_args.kwargs["api_key"], expected)
                    self.assertEqual(discover.call_args.kwargs["base_url"], f"https://{name}.invalid")

    def test_selecting_a_sandbox_resets_previous_explicit_grants(self):
        source = {"security": {"profile": "open", "allowed_roots": None, "allow_sensitive_paths": True,
                               "bash_policy": "unrestricted", "approval_mode": "approve_all",
                               "env_passthrough": ["*"], "read_only": False, "bash_timeout_seconds": 9}}
        layers = Configuration(self.root, [("old template", source)])
        for flags in (["--sandbox", "read-only"], ["--set", "security.profile=read-only"]):
            argv = ["thinkflow", "--cwd", str(self.root), "--doctor", *flags]
            with self.subTest(flags=flags), patch("sys.argv", argv), \
                    patch("src.cli.load_configuration", return_value=layers), \
                    patch("src.cli.render_doctor", return_value=0) as inspect:
                with self.assertRaisesRegex(SystemExit, "0"):
                    main()
                config = inspect.call_args.args[0]
                policy = build_agent_config(config, "", str(self.root)).security
                self.assertTrue(policy.read_only)
                self.assertEqual(policy.bash_policy, "off")
                self.assertEqual(policy.approval_mode, "request_all")
                self.assertEqual(policy.allowed_roots, [str(self.root)])
                self.assertFalse(policy.allow_sensitive_paths)
                self.assertNotIn("*", policy.env_passthrough)
                self.assertEqual(policy.bash_timeout_seconds, 9)

    def assert_openai_default(self, config):
        agent = create_agent(config, '', self.root)
        self.addCleanup(lambda: asyncio.run(agent.close()))
        self.assertEqual(agent.config.provider.format, 'openai')
        self.assertNotIn('reasoning_effort', agent.build_request_body(''))

    def test_project_protocol_precedes_legacy_budget(self):
        from src.configuration import load_configuration
        home = self.root / 'home'
        project = self.root / '.thinkflow'
        home.mkdir()
        project.mkdir()
        legacy = {'provider': 'anthropic', 'model': 'plain', 'thinking_mode': 'disabled',
                  'thinking_budget': 4096, 'max_tokens': 8192}
        (home / 'config.json').write_text(json.dumps(legacy), encoding='utf-8')
        (project / 'config.json').write_text('{"provider":"openai"}', encoding='utf-8')
        layers = load_configuration(self.root, home=home)
        self.assert_openai_default(layers.resolve(use_env=False)[0])
        self.assert_openai_default(layers.raw())

    def test_cli_openai_budget_does_not_select_effort(self):
        layers = Configuration(self.root, [('user', {'provider': 'anthropic', 'model': 'plain',
                                'thinking_mode': 'disabled', 'max_tokens': 8192, 'thinking_budget': 4096})])
        for flags in (['--provider', 'openai', '--thinking-budget', '4096'],
                      ['--provider', 'openai'], ['--set', 'provider=openai']):
            argv = ['thinkflow', '--cwd', str(self.root), '--doctor', *flags]
            with self.subTest(flags=flags), patch('sys.argv', argv), \
                    patch('src.cli.load_configuration', return_value=layers), \
                    patch('src.cli.render_doctor', return_value=0) as doctor:
                with self.assertRaisesRegex(SystemExit, '0'):
                    main()
                self.assert_openai_default(doctor.call_args.args[0])

    def test_profiles_migrate_by_their_own_final_protocol(self):
        layers = Configuration(self.root, [('user', {'active_provider': 'a', 'provider': 'openai',
            'providers': {'a': {'provider': 'anthropic', 'thinking_budget': 4096, 'max_tokens': 8192},
                          'b': {'thinking_mode': 'disabled', 'thinking_budget': 4096},
                          'c': {'provider': 'anthropic', 'thinking_budget': 4096}}}),
            ('project', {'providers': {'c': {'provider': 'openai'}}})])
        config, _ = layers.resolve(use_env=False)
        for view in (layers.raw(), config):
            self.assertEqual({name: p.get('thinking_mode') for name, p in view['providers'].items()},
                             {'a': 'enabled', 'b': 'disabled', 'c': 'disabled'})
        profiles = build_agent_config(config, '', self.root).provider.provider_profiles
        self.assertEqual([(p.name, p.format, p.thinking_mode) for p in profiles],
                         [('a', 'anthropic', 'enabled'), ('b', 'openai', 'disabled'), ('c', 'openai', 'disabled')])
        self.assert_openai_default(layers.resolve({'active_provider': 'c'}, use_env=False)[0])

    def test_profile_migration_inherits_final_default_without_changing_layers(self):
        from src.configuration import load_configuration, read_config, write_config
        path = self.root / 'config.json'
        data = {'provider': 'anthropic', 'active_provider': 'p', 'providers': {
            'p': {'thinking_budget': 4096},
            'q': {'thinking_mode': 'disabled', 'thinking_budget': 4096},
            'r': {'provider': 'anthropic', 'thinking_budget': 4096}}}
        write_config(path, data)
        layers = load_configuration(self.root, config_path=path)
        for view in (read_config(path), layers.raw(), layers.resolve(use_env=False)[0]):
            for profile in view['providers'].values():
                self.assertEqual((profile.get('thinking_mode'), profile['thinking_budget']), ('enabled', 4096))
            self.assertNotIn('provider', view['providers']['p'])
        self.assertEqual(layers.layers[0][1], data)
        self.assertEqual(read_config(path, migrate=False), data)

        layers.layers.append(('project', {'provider': 'openai'}))
        for view in (layers.raw(), layers.resolve(use_env=False)[0]):
            self.assertEqual({name: p.get('thinking_mode') for name, p in view['providers'].items()},
                             {'p': 'disabled', 'q': 'disabled', 'r': 'enabled'})
            self.assert_openai_default(view)

    def test_raw_uses_active_protocol_without_flattening_profiles(self):
        data = {'provider': 'openai', 'thinking_mode': 'disabled', 'thinking_budget': 4096,
                'active_provider': 'a', 'providers': {'a': {'provider': 'anthropic'}}}
        layers = Configuration(self.root, [('user', data)])
        raw = layers.raw()
        self.assertEqual((raw['provider'], raw['thinking_mode']), ('openai', 'enabled'))
        self.assertEqual(data['thinking_mode'], 'disabled')
        layers.layers.append(('project', {'providers': {'a': {'provider': 'openai'}}}))
        self.assertEqual(layers.raw()['thinking_mode'], 'disabled')

    def test_raw_does_not_mask_explicit_profile_effort_with_a_flat_default(self):
        data = {'provider': 'openai', 'thinking_budget': 4096, 'active_provider': 'a',
                'providers': {'a': {'thinking_mode': 'enabled', 'reasoning_effort': 'low'}}}
        raw = Configuration(self.root, [('user', data)]).raw()
        self.assertNotIn('thinking_mode', raw)
        provider = build_agent_config(raw, '', self.root).provider
        self.assertEqual((provider.thinking_mode, provider.reasoning_effort), ('enabled', 'low'))

    def test_legacy_disabled_anthropic_budget_migrates_when_loading_config(self):
        from src.configuration import load_configuration, read_config
        path = self.root / 'config.json'
        legacy = {'provider': 'anthropic', 'base_url': 'https://fixture.invalid', 'model': 'claude',
                  'max_tokens': 8192, 'thinking_mode': 'disabled', 'thinking_budget': 4096}
        path.write_text(json.dumps(legacy), encoding='utf-8')
        self.assertEqual(read_config(path)['thinking_mode'], 'enabled')
        layers = load_configuration(self.root, config_path=path)
        config, _ = layers.resolve(use_env=False)
        self.assertEqual((config['thinking_mode'], config['thinking_budget']), ('enabled', 4096))
        overridden, _ = layers.resolve({'thinking_mode': 'disabled'}, use_env=False)
        self.assertEqual((overridden['thinking_mode'], overridden['thinking_budget']), ('disabled', 0))
        direct = Configuration(self.root, [('user', legacy)])
        self.assertEqual(direct.raw()['thinking_mode'], 'enabled')
        self.assertEqual(legacy['thinking_mode'], 'disabled')
        migrated, _ = direct.resolve(use_env=False)
        self.assertEqual(migrated['thinking_mode'], 'enabled')
        path.write_text(json.dumps({**legacy, 'thinking_budget': 0}), encoding='utf-8')
        self.assertEqual(read_config(path)['thinking_mode'], 'disabled')

    def test_legacy_thinking_migration_covers_split_layers_and_omitted_mode(self):
        split = Configuration(self.root, [
            ('global', {'provider': 'anthropic', 'thinking_mode': 'disabled', 'max_tokens': 8192}),
            ('project', {'thinking_budget': 4096}),
        ])
        config, _ = split.resolve(use_env=False)
        self.assertEqual(split.raw()['thinking_mode'], 'enabled')
        self.assertEqual((config['thinking_mode'], config['thinking_budget'], config['max_tokens']),
                         ('enabled', 4096, 8192))
        overridden, _ = split.resolve({'thinking_mode': 'disabled'}, use_env=False)
        self.assertEqual((overridden['thinking_mode'], overridden['thinking_budget']), ('disabled', 0))
        overridden_enabled, _ = split.resolve({'thinking_mode': 'enabled'}, use_env=False)
        self.assertEqual((overridden_enabled['thinking_mode'], overridden_enabled['thinking_budget']),
                         ('enabled', 4096))
        explicit_enabled = Configuration(self.root, [
            ('global', {'provider': 'anthropic', 'thinking_mode': 'enabled'}),
            ('project', {'thinking_budget': 4096}),
        ])
        enabled, _ = explicit_enabled.resolve(use_env=False)
        self.assertEqual(enabled['thinking_mode'], 'enabled')
        omitted = Configuration(self.root, [('global', {'provider': 'anthropic', 'thinking_budget': 4096})])
        config, _ = omitted.resolve(use_env=False)
        self.assertEqual((config['thinking_mode'], config['thinking_budget']), ('enabled', 4096))
        provider = build_agent_config(dict(config, model='claude', base_url='https://fixture.invalid'), '', self.root).provider
        self.assertEqual((provider.thinking_mode, provider.thinking_budget), ('enabled', 4096))
        overridden, _ = omitted.resolve({'thinking_mode': 'disabled'}, use_env=False)
        self.assertEqual((overridden['thinking_mode'], overridden['thinking_budget']), ('disabled', 0))
        openai = Configuration(self.root, [
            ('global', {'provider': 'openai', 'thinking_mode': 'disabled'}),
            ('project', {'thinking_budget': 4096}),
        ])
        config, _ = openai.resolve(use_env=False)
        self.assertEqual((config['thinking_mode'], config['thinking_budget']), ('disabled', 4096))

    def test_cli_thinking_budget_syncs_mode_and_explicit_set_mode_wins(self):
        raw = {'provider': 'anthropic', 'base_url': 'https://fixture.invalid', 'model': 'claude',
               'max_tokens': 24000, 'api_key': 'key-fixture'}
        layers = Configuration(self.root, [('fixture', raw)])
        for flags, expected in (
            (['--thinking-budget', '4096'], ('enabled', 4096)),
            (['--thinking-budget', '0'], ('disabled', 0)),
            (['--thinking-budget', '4096', '--set', 'thinking_mode=disabled'], ('disabled', 0)),
            (['--thinking-budget', '0', '--set', 'thinking_mode=enabled'], ('enabled', 0)),
        ):
            argv = ['thinkflow', '--cwd', str(self.root), '--doctor', *flags]
            with self.subTest(flags=flags), patch('sys.argv', argv), \
                    patch('src.cli.load_configuration', return_value=layers), \
                    patch('src.cli.render_doctor', return_value=0) as inspect:
                with self.assertRaisesRegex(SystemExit, '0'):
                    main()
                config = inspect.call_args.args[0]
                self.assertEqual((config['thinking_mode'], config['thinking_budget']), expected)

    def test_nested_profile_override_disables_without_migration_and_zeroes_budget(self):
        layers = Configuration(self.root, [('global', {
            'active_provider': 'p',
            'providers': {'p': {'provider': 'anthropic', 'base_url': 'https://fixture.invalid', 'model': 'm'}},
            'thinking_mode': 'disabled', 'thinking_budget': 4096,
        })])
        disabled, _ = layers.resolve({'providers': {'p': {'thinking_mode': 'disabled'}}}, use_env=False)
        self.assertEqual((disabled['thinking_mode'], disabled['thinking_budget']), ('disabled', 0))
        self.assertEqual(disabled['providers']['p']['thinking_budget'], 0)
        enabled, _ = layers.resolve({'providers': {'p': {'thinking_mode': 'enabled'}}}, use_env=False)
        self.assertEqual((enabled['thinking_mode'], enabled['thinking_budget']), ('enabled', 4096))

    def test_cli_flags_migrate_after_merge_and_nested_set_is_explicit(self):
        def inspect(layers, flags):
            argv = ['thinkflow', '--cwd', str(self.root), '--doctor', *flags]
            with patch('sys.argv', argv), patch('src.cli.load_configuration', return_value=layers), \
                    patch('src.cli.render_doctor', return_value=0) as doctor:
                with self.assertRaisesRegex(SystemExit, '0'):
                    main()
            return doctor.call_args.args[0]

        old_openai = {'provider': 'openai', 'base_url': 'https://fixture.invalid', 'model': 'm',
                      'thinking_mode': 'disabled', 'thinking_budget': 4096}
        for flags, expected in (
            (['--provider', 'anthropic'], ('enabled', 4096)),
            (['--set', 'provider=anthropic'], ('enabled', 4096)),
            (['--provider', 'anthropic', '--set', 'thinking_mode=disabled'], ('disabled', 0)),
        ):
            with self.subTest(flags=flags):
                config = inspect(Configuration(self.root, [('fixture', old_openai)]), flags)
                self.assertEqual((config['thinking_mode'], config['thinking_budget']), expected)
        prof_raw = {'active_provider': 'p', 'providers': {
            'p': {'provider': 'anthropic', 'base_url': 'https://fixture.invalid', 'model': 'm'}},
            'thinking_mode': 'disabled', 'thinking_budget': 4096}
        for flags, expected in (
            (['--set', 'providers.p.thinking_mode=disabled'], ('disabled', 0)),
            (['--thinking-budget', '4096', '--set', 'providers.p.thinking_mode=disabled'], ('disabled', 0)),
            (['--set', 'providers.p.thinking_mode=enabled'], ('enabled', 4096)),
        ):
            with self.subTest(flags=flags):
                config = inspect(Configuration(self.root, [('fixture', prof_raw)]), flags)
                self.assertEqual((config['thinking_mode'], config['thinking_budget']), expected)

    def test_sdk_entries_and_read_config_migrate_legacy_and_profile_settings(self):
        from src.configuration import load_configuration, read_config
        legacy = {'provider': 'anthropic', 'base_url': 'https://fixture.invalid', 'model': 'm',
                  'max_tokens': 8192, 'thinking_mode': 'disabled', 'thinking_budget': 4096}
        omitted = {key: value for key, value in legacy.items() if key != 'thinking_mode'}
        for raw in (legacy, omitted):
            provider = build_agent_config(raw, '', self.root).provider
            self.assertEqual((provider.thinking_mode, provider.thinking_budget), ('enabled', 4096))
        resolved, _ = Configuration(self.root, [('global', legacy)]).resolve(
            {'thinking_mode': 'disabled'}, use_env=False)
        self.assertEqual((resolved['thinking_mode'], resolved['thinking_budget']), ('disabled', 0))
        provider = build_agent_config(resolved, '', self.root).provider
        self.assertEqual((provider.thinking_mode, provider.thinking_budget), ('disabled', 0))

        async def created(raw):
            agent = create_agent(raw, '', self.root)
            try:
                return (agent.config.provider.thinking_mode, agent.config.provider.thinking_budget)
            finally:
                await agent.close()

        self.assertEqual(asyncio.run(created(legacy)), ('enabled', 4096))
        path = self.root / 'config.json'
        path.write_text(json.dumps(omitted), encoding='utf-8')
        loaded = read_config(path)
        self.assertEqual(loaded['thinking_mode'], 'enabled')
        provider = build_agent_config(loaded, '', self.root).provider
        self.assertEqual((provider.thinking_mode, provider.thinking_budget), ('enabled', 4096))
        config, _ = load_configuration(self.root, config_path=path).resolve(use_env=False)
        self.assertEqual((config['thinking_mode'], config['thinking_budget']), ('enabled', 4096))

        raw_profiles = {'active_provider': 'p', 'max_tokens': 8192, 'providers': {
            'p': {'provider': 'anthropic', 'model': 'm', 'base_url': 'https://x.invalid', 'thinking_budget': 4096},
            'q': {'provider': 'anthropic', 'model': 'n', 'base_url': 'https://x.invalid', 'thinking_budget': 4096}}}
        config, _ = Configuration(self.root, [('global', raw_profiles)]).resolve(use_env=False)
        for profile_config in (config, raw_profiles):
            profiles = build_agent_config(profile_config, '', self.root).provider.provider_profiles
            self.assertEqual([(profile.name, profile.thinking_mode, profile.thinking_budget) for profile in profiles],
                             [('p', 'enabled', 4096), ('q', 'enabled', 4096)])

    def test_doctor_reports_invalid_security_settings_as_configuration_errors(self):
        for value in ('security.write_roots=out', 'security.approval_mode=unknown', 'security=oops'):
            with self.subTest(value=value), patch("sys.argv", ["thinkflow", "--doctor", "--set", value]), \
                    patch("src.cli.renderer.render_error") as report, \
                    patch("src.cli.load_configuration", return_value=Configuration(self.root, [])):
                with self.assertRaisesRegex(SystemExit, "1"):
                    main()
                self.assertIn("security", report.call_args.args[0])

    def test_cli_keys_and_model_ids_through_real_switch(self):
        raw = settings()
        raw["providers"]["first"].update(model="auto", model_discovery={"enabled": True})
        layers = Configuration(self.root, [("fixture", raw)])
        for args, active, inherited in (
            ([], "key-first", ""), (["--api-key", "key-cli"], "key-cli", "key-cli"),
            (["--api-key", "key-cli", "--set", "api_key=key-set"], "key-set", "key-set"),
        ):
            async def check(agent, *_args, **_kwargs):
                provider = agent.config.provider
                for selection, name, model, expected in (
                    ("vendor/model:latest", "first", "vendor/model:latest", active),
                    ("model:latest", "first", "model:latest", active),
                    ("second:vendor/model", "second", "vendor/model", inherited),
                    ("THIRD/model:latest", "third", "model:latest", "key-third"),
                    ("first/one", "first", "one", active),
                ):
                    switch_model(agent, selection)
                    self.assertEqual((provider.profile_name, provider.model, provider.api_key), (name, model, expected))
                    self.assertEqual(provider.base_url, f"https://{name}.invalid")
                    self.assertEqual(agent.client.headers.get("Authorization"), f"Bearer {expected}" if expected else None)

            argv = ["thinkflow", "--cwd", str(self.root), "--prompt", "fixture", "--no-autosave",
                    "--no-context", "--no-system-prompt", *args]
            with self.subTest(args=args), patch.dict(os.environ, {"THINKFLOW_HOME": str(self.root)}, clear=True), \
                    patch("sys.argv", argv), patch("src.cli.load_configuration", return_value=layers), \
                    patch("src.model_registry.discover_openai_models",
                          return_value=ModelCatalog("first", "https://first.invalid", ["one"])) as discovery, \
                    patch("src.cli.renderer.render_info"), patch("src.cli.single_run", side_effect=check) as run:
                main()
                self.assertEqual(discovery.call_args.kwargs["api_key"], active)
                run.assert_awaited_once()

    def test_tool_list_clears_and_later_overrides(self):
        raw = settings()
        fields = ("native_tools", "disabled_native_tools")
        for key in fields:
            raw[key] = ["read"]
            raw["providers"]["first"][key] = []
        layers = Configuration(self.root, [("user", raw)])
        resolved, _ = layers.resolve(use_env=False)
        once, _ = layers.resolve({key: ["once"] for key in fields}, use_env=False)
        for config, first, second in ((raw, [], ["read"]), (merge_active_provider(raw), [], ["read"]),
                                      (resolved, [], ["read"]), (once, ["once"], ["once"])):
            provider = build_agent_config(config, "", str(self.root)).provider
            for key in fields:
                self.assertEqual(getattr(provider, key), first)
                self.assertEqual([getattr(p, key) for p in provider.provider_profiles], [first, second, second])

    def test_relative_workspace_reaches_executor_and_default_roots(self):
        async def check():
            project = self.root / "project"
            project.mkdir()
            (project / "inside.txt").write_text("inside", encoding="utf-8")
            with contextlib.chdir(self.root):
                for config, cwd in (({"cwd": "project"}, None), ({}, "project")):
                    agent = create_agent(config, "", cwd, event_sink=lambda _: None)
                    try:
                        self.assertEqual(agent.config.cwd, str(project))
                        self.assertEqual(agent.executor.allowed_paths, [str(project)])
                        self.assertEqual((await agent.executor.read("inside.txt")).content, "inside")
                    finally:
                        await agent.close()
        asyncio.run(check())
