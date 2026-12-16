import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.http_env import (_collect_no_proxy, _environment_mount_specs,
                          _needs_explicit_mounts, normalize_no_proxy,
                          normalize_no_proxy_environment, safe_async_client, safe_client)
from src.agent_loop import AgentConfig, AgentLoop
from src.provider import AnthropicProvider, OpenAIProvider, ProviderConfig


class NoProxyNormalizationTests(unittest.TestCase):
    def test_valid_entries_pass_through_unchanged(self):
        for value in (
            " localhost, 127.0.0.1,example.com,* ",
            "localhost,[::1],[fd8b:4f84:7d32:99::1]",
            "localhost,http://[::1]:8787",
            "::1,fe80::1%25eth0",
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_no_proxy(value, "NO_PROXY"), value)

    def test_environment_validation_does_not_modify_any_value(self):
        env = {"NO_PROXY": "localhost,[::1]", "no_proxy": "http://[::1]:8787,example.com",
               "HTTP_PROXY": "http://127.0.0.1:3128", "HTTPS_PROXY": "http://127.0.0.1:3128"}
        snapshot = dict(env)
        self.assertFalse(normalize_no_proxy_environment(env))
        self.assertEqual(env, snapshot)

    def test_malformed_bracket_entries_fail_with_variable_and_entry(self):
        for variable, value, entry in (("NO_PROXY", "[not-ip]", "[not-ip]"),
                                       ("no_proxy", "localhost,[::1", "[::1"),
                                       ("NO_PROXY", "[::1]extra", "[::1]extra"),
                                       ("NO_PROXY", "[]", "[]"),
                                       ("NO_PROXY", "[[::1]]", "[[::1]]")):
            env = {variable: value}
            with self.subTest(variable=variable, value=value):
                with self.assertRaises(ValueError) as caught:
                    normalize_no_proxy_environment(env)
                self.assertIn(variable, str(caught.exception))
                self.assertIn(entry, str(caught.exception))
                self.assertEqual(env, {variable: value})

    def test_both_variables_are_validated_before_any_client_construction(self):
        env = {"NO_PROXY": "localhost,[::1]", "no_proxy": "[not-ip]"}
        snapshot = dict(env)
        with self.assertRaises(ValueError) as caught:
            _collect_no_proxy(env)
        self.assertIn("no_proxy", str(caught.exception))
        self.assertIn("[not-ip]", str(caught.exception))
        self.assertEqual(env, snapshot)
        with patch.dict(os.environ, env, clear=False):
            with self.assertRaises(ValueError) as caught:
                safe_async_client()
            self.assertIn("[not-ip]", str(caught.exception))
            self.assertEqual(os.environ["no_proxy"], "[not-ip]")

    def test_uppercase_malformed_entry_is_still_validated_when_lowercase_wins(self):
        env = {"NO_PROXY": "[not-ip]", "no_proxy": "internal.test"}
        with self.assertRaises(ValueError) as caught:
            _collect_no_proxy(env)
        self.assertIn("NO_PROXY", str(caught.exception))
        self.assertIn("[not-ip]", str(caught.exception))

    def test_mounts_use_only_the_effective_no_proxy_variable(self):
        proxies = {"http": "http://127.0.0.1:9", "https": "http://127.0.0.1:9"}
        with patch("src.http_env.getproxies", return_value=proxies):
            env = {"NO_PROXY": "example.org,[::1]", "no_proxy": "internal.test"}
            entries = _collect_no_proxy(env)
            self.assertEqual(entries, [("no_proxy", "internal.test")])
            self.assertFalse(_needs_explicit_mounts(entries))
            specs = _environment_mount_specs(env, entries)
            self.assertNotIn("all://*example.org", specs)
            self.assertNotIn("all://[::1]", specs)
            self.assertIsNone(specs["all://*internal.test"])
            self.assertEqual(specs["http://"], "http://127.0.0.1:9")

            env = {"NO_PROXY": "*", "no_proxy": "internal.test"}
            entries = _collect_no_proxy(env)
            self.assertEqual(entries, [("no_proxy", "internal.test")])
            specs = _environment_mount_specs(env, entries)
            self.assertEqual(specs["http://"], "http://127.0.0.1:9")
            self.assertIsNone(specs["all://*internal.test"])

            env = {"NO_PROXY": "internal.test", "no_proxy": "*"}
            entries = _collect_no_proxy(env)
            self.assertEqual(entries, [("no_proxy", "*")])
            self.assertEqual(_environment_mount_specs(env, entries), {})

            env = {"NO_PROXY": "example.org", "no_proxy": "localhost,[::1]"}
            entries = _collect_no_proxy(env)
            self.assertEqual(entries, [("no_proxy", "localhost"), ("no_proxy", "[::1]")])
            self.assertTrue(_needs_explicit_mounts(entries))
            specs = _environment_mount_specs(env, entries)
            self.assertNotIn("all://*example.org", specs)
            self.assertIsNone(specs["all://[::1]"])

            env = {"NO_PROXY": "example.org", "no_proxy": ""}
            entries = _collect_no_proxy(env)
            self.assertEqual(entries, [])
            self.assertFalse(_needs_explicit_mounts(entries))
            specs = _environment_mount_specs(env, entries)
            self.assertNotIn("all://*example.org", specs)

    def test_two_no_proxy_forms_construct_clients_without_changing_environment(self):
        for no_proxy in ("localhost,[::1]", "http://[::1]:8787,localhost"):
            polluted = {"NO_PROXY": no_proxy, "no_proxy": no_proxy,
                        "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
                        "ALL_PROXY": "http://127.0.0.1:9"}
            with self.subTest(no_proxy=no_proxy), patch.dict(os.environ, polluted, clear=False), \
                    tempfile.TemporaryDirectory() as root:
                before = dict(os.environ)

                async def scenario():
                    agent = AgentLoop(AgentConfig(
                        cwd=root,
                        provider=ProviderConfig(base_url="https://example.invalid", model="fixture", max_tokens=1024),
                    ))
                    try:
                        self.assertIsInstance(agent.client, httpx.AsyncClient)
                        self.assertIs(agent.client._transport_for_url(httpx.URL("http://localhost:8787")),
                                      agent.client._transport)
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
                    async with safe_async_client(base_url="https://example.invalid") as client:
                        self.assertIsInstance(client, httpx.AsyncClient)
                asyncio.run(scenario())
                with safe_client(base_url="https://example.invalid") as client:
                    self.assertIsInstance(client, httpx.Client)
                self.assertEqual(dict(os.environ), before)

    def test_localhost_bypasses_proxy_for_both_no_proxy_forms(self):
        async def scenario():
            async def handle(reader, writer):
                await reader.read(1024)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                await writer.drain()
                writer.close()

            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                for no_proxy in ("localhost,[::1]", "localhost,http://[::1]:8787"):
                    polluted = {"NO_PROXY": no_proxy, "no_proxy": no_proxy,
                                "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
                                "ALL_PROXY": "http://127.0.0.1:9"}
                    with self.subTest(no_proxy=no_proxy), patch.dict(os.environ, polluted, clear=False):
                        before = dict(os.environ)
                        async with safe_async_client(timeout=3) as client:
                            response = await client.get(f"http://localhost:{port}/")
                            self.assertEqual((response.status_code, response.text), (200, "ok"))
                            self.assertIs(client._transport_for_url(httpx.URL(f"http://localhost:{port}/")),
                                          client._transport)
                            self.assertIsNot(client._transport_for_url(httpx.URL("https://example.invalid/")),
                                             client._transport)
                        self.assertEqual(dict(os.environ), before)
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_unrelated_invalid_url_is_not_masked(self):
        with self.assertRaises(httpx.InvalidURL):
            httpx.AsyncClient(base_url="http://[invalid]")


if __name__ == "__main__":
    unittest.main()
