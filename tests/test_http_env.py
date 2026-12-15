import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.http_env import normalize_no_proxy, normalize_no_proxy_environment
from src.agent_loop import AgentConfig, AgentLoop
from src.provider import AnthropicProvider, OpenAIProvider, ProviderConfig


class NoProxyNormalizationTests(unittest.TestCase):
    def test_bracketed_ipv6_entries_are_rewritten_and_others_preserved(self):
        value = " localhost, [::1],127.0.0.1,[fd8b:4f84:7d32:99::1],example.com,*,::2 "
        normalized = normalize_no_proxy(value, "NO_PROXY")
        self.assertEqual(normalized, "localhost,::1,127.0.0.1,fd8b:4f84:7d32:99::1,example.com,*,::2")
        self.assertEqual(normalize_no_proxy(normalized, "NO_PROXY"), normalized)

    def test_both_environment_keys_are_normalized_independently(self):
        env = {"NO_PROXY": "[::1],localhost", "no_proxy": "[fd8b:4f84:7d32:99::2],example.com",
               "HTTP_PROXY": "http://127.0.0.1:3128", "HTTPS_PROXY": "http://127.0.0.1:3128"}
        self.assertTrue(normalize_no_proxy_environment(env))
        self.assertEqual(env["NO_PROXY"], "::1,localhost")
        self.assertEqual(env["no_proxy"], "fd8b:4f84:7d32:99::2,example.com")
        self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:3128")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:3128")
        self.assertFalse(normalize_no_proxy_environment(env))

    def test_only_whitespace_change_still_reports_changed_and_is_idempotent(self):
        env = {"NO_PROXY": " localhost , 127.0.0.1 "}
        self.assertTrue(normalize_no_proxy_environment(env))
        self.assertEqual(env["NO_PROXY"], "localhost,127.0.0.1")
        self.assertFalse(normalize_no_proxy_environment(env))

    def test_malformed_bracket_entries_fail_with_variable_and_entry(self):
        for variable, value, entry in (("NO_PROXY", "[not-ip]", "[not-ip]"),
                                       ("no_proxy", "localhost,[::1", "[::1"),
                                       ("NO_PROXY", "[::1]extra", "[::1]extra")):
            env = {variable: value}
            with self.subTest(variable=variable, value=value):
                with self.assertRaises(ValueError) as caught:
                    normalize_no_proxy_environment(env)
                self.assertIn(variable, str(caught.exception))
                self.assertIn(entry, str(caught.exception))
                self.assertEqual(env[variable], value)

    def test_both_variables_are_validated_before_any_write(self):
        env = {"NO_PROXY": "[::1],localhost", "no_proxy": "[not-ip]"}
        with self.assertRaises(ValueError):
            normalize_no_proxy_environment(env)
        self.assertEqual(env, {"NO_PROXY": "[::1],localhost", "no_proxy": "[not-ip]"})

    def test_polluted_environment_still_builds_httpx_client(self):
        polluted = {"NO_PROXY": "localhost,127.0.0.1,::1,[::1],[fd8b:4f84:7d32:99::1]",
                    "no_proxy": "localhost,127.0.0.1,::1,[::1],[fd8b:4f84:7d32:99::1]"}
        with patch.dict(os.environ, polluted, clear=False):
            normalize_no_proxy_environment()

            async def scenario():
                async with httpx.AsyncClient(base_url="https://example.invalid",
                                             transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
                    self.assertEqual(httpx.URL("https://example.invalid").host, "example.invalid")
                    return client
            asyncio.run(scenario())
            self.assertEqual(os.environ["NO_PROXY"], "localhost,127.0.0.1,::1,::1,fd8b:4f84:7d32:99::1")

    def test_production_client_construction_succeeds_in_polluted_environment(self):
        polluted = {"NO_PROXY": "[::1],[fd8b:4f84:7d32:99::1],localhost",
                    "no_proxy": "[::1],[fd8b:4f84:7d32:99::1],localhost"}
        with patch.dict(os.environ, polluted, clear=False), tempfile.TemporaryDirectory() as root:
            async def scenario():
                agent = AgentLoop(AgentConfig(
                    cwd=root,
                    provider=ProviderConfig(base_url="https://example.invalid", model="fixture", max_tokens=1024),
                ))
                try:
                    self.assertIsInstance(agent.client, httpx.AsyncClient)
                finally:
                    await agent.close()
                anthropic = AnthropicProvider(ProviderConfig(format="anthropic", base_url="https://example.invalid",
                                                              model="fixture", max_tokens=1024))
                openai = OpenAIProvider(ProviderConfig(base_url="https://example.invalid", model="fixture"))
                try:
                    self.assertIsInstance(anthropic.client, httpx.AsyncClient)
                    self.assertIsInstance(openai.client, httpx.AsyncClient)
                finally:
                    await anthropic.close()
                    await openai.close()
            asyncio.run(scenario())
            self.assertEqual(os.environ["NO_PROXY"], "::1,fd8b:4f84:7d32:99::1,localhost")

    def test_unrelated_invalid_url_is_not_masked(self):
        with self.assertRaises(httpx.InvalidURL):
            httpx.AsyncClient(base_url="http://[invalid]")


if __name__ == "__main__":
    unittest.main()
