"""Routing contracts for the HTTPX clients, without network traffic."""

import os
import unittest
from unittest.mock import patch

import httpx

from src import http_env


class ProxyEnvironmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_bracketed_ipv6_preserves_bypass_scope_and_environment(self):
        env = {"ALL_PROXY": "http://127.0.0.1:9", "NO_PROXY": "localhost,[::1],http://[::2]:8787"}
        with patch.dict(os.environ, env, clear=True):
            with http_env.Client() as sync:
                async with http_env.AsyncClient() as async_client:
                    for client in (sync, async_client):
                        for url in ("http://[::1]:80", "https://[::1]:443", "http://[::2]:8787", "http://localhost"):
                            self.assertIs(client._transport_for_url(httpx.URL(url)), client._transport)
                        for url in ("http://[::2]:8788", "https://[::2]:8787", "http://example.invalid"):
                            self.assertIsNot(client._transport_for_url(httpx.URL(url)), client._transport)
            self.assertEqual(dict(os.environ), env)

    async def test_bypass_keeps_httpx_defaults_and_explicit_connection_limits(self):
        def limits(transport):
            pool = transport._pool
            return pool._max_connections, pool._max_keepalive_connections

        with patch.dict(os.environ, {"NO_PROXY": "[::1]", "HTTP_PROXY": "http://127.0.0.1:9"}, clear=True):
            with httpx.Client(trust_env=False) as base:
                defaults = limits(base._transport)
            custom = httpx.Limits(max_connections=5, max_keepalive_connections=2)
            for options, expected in (({}, defaults), ({"limits": custom}, (5, 2))):
                async with http_env.AsyncClient(**options) as client:
                    self.assertEqual(limits(client._transport), expected)
                    self.assertEqual(limits(client._transport_for_url(httpx.URL("http://example.invalid"))), expected)

    def test_unselected_proxy_settings_are_not_validated(self):
        with patch.dict(os.environ, {"NO_PROXY": "[invalid]"}, clear=True):
            with self.assertRaises(httpx.InvalidURL):
                http_env.Client()
            for options in ({"trust_env": False}, {"proxy": "http://127.0.0.1:9"},
                            {"transport": httpx.MockTransport(lambda _: httpx.Response(204))}):
                with self.subTest(option=next(iter(options))), http_env.Client(**options):
                    pass
