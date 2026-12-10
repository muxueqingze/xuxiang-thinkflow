"""Configuration scopes at runtime, including provider switches."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.cli import main, switch_model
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
