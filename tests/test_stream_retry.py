"""HTTP failure cases adapted from ThinkFlow PR #18 (x1051445024)."""

from functools import partial
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from src.agent_loop import AgentConfig, AgentLoop
from src.provider import ProviderConfig
from src.usage_tracker import TurnUsage
from tests.stream_fixtures import Stream


class StreamRetryTests(unittest.IsolatedAsyncioTestCase):
    def agent(self, *replies, retries=3):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        transport = httpx.MockTransport(Mock(side_effect=replies))
        agent = AgentLoop(AgentConfig(
            cwd=directory, provider=ProviderConfig(base_url="https://fixture.invalid", model="fixture"),
            max_retries=retries, retry_backoff_seconds=0,
        ), event_sink=lambda _: None, client_factory=partial(httpx.AsyncClient, transport=transport))
        agent.usage.add_turn(TurnUsage(turn=1, http_attempts=0))
        self.addAsyncCleanup(agent.close)
        return agent

    async def test_local_request_errors_do_not_back_off(self):
        for error in (httpx.InvalidURL, httpx.UnsupportedProtocol, httpx.LocalProtocolError):
            with self.subTest(error=error.__name__), patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
                agent = self.agent(error("local request error"))
                self.assertIsNone(await agent._send_stream_request("/messages", {}))
                self.assertEqual(agent.usage.turns[0].http_attempts, 1)
                self.assertIn("local request error", agent.last_error)
                sleep.assert_not_awaited()

    async def test_body_construction_failure_is_not_an_http_attempt(self):
        agent = self.agent()
        with patch.object(agent.client, "build_request", side_effect=ValueError("bad body")) as build:
            self.assertIsNone(await agent._send_stream_request("/messages", {}))
        build.assert_called_once()
        self.assertEqual(agent.usage.turns[0].http_attempts, 0)
        self.assertIn("bad body", agent.last_error)

    async def test_connect_error_and_interrupted_503_can_recover(self):
        body = Stream("partial", httpx.ReadError("body broken"))
        for failure in (httpx.ConnectError("offline"), httpx.Response(503, stream=body)):
            with self.subTest(failure=type(failure).__name__):
                agent = self.agent(failure, httpx.Response(200, content=b"ok"))
                response = await agent._send_stream_request("/messages", {})
                self.assertEqual(response.status_code, 200)
                await response.aclose()
                turn = agent.usage.turns[0]
                self.assertEqual((turn.http_attempts, turn.successful_responses), (2, 1))
                self.assertEqual(agent.last_error, "")
        self.assertTrue(body.closed)

    async def test_status_controls_retry_when_error_body_fails(self):
        for status, attempts, error in ((400, 1, httpx.ReadError), (400, 1, httpx.DecodingError),
                                       (503, 2, httpx.ReadError)):
            with self.subTest(status=status, error=error.__name__):
                streams = [Stream("partial", error("body broken")) for _ in range(attempts)]
                agent = self.agent(*(httpx.Response(status, stream=s) for s in streams), retries=1)
                self.assertIsNone(await agent._send_stream_request("/messages", {}))
                self.assertEqual(agent.usage.turns[0].http_attempts, attempts)
                self.assertTrue(all(s.closed for s in streams))
                self.assertIn(f"HTTP {status}: body broken", agent.last_error)

    async def test_close_failure_does_not_hide_the_body_error(self):
        body = Stream("partial", httpx.ReadError("body broken"))
        body.aclose = AsyncMock(side_effect=httpx.ReadError("close failed"))
        agent = self.agent(httpx.Response(400, stream=body))
        self.assertIsNone(await agent._send_stream_request("/messages", {}))
        body.aclose.assert_awaited_once()
        self.assertIn("HTTP 400: body broken", agent.last_error)

    async def test_response_preview_stops_at_500_characters(self):
        agent = self.agent(httpx.Response(400, text="文" * 500 + "tail"))
        self.assertIsNone(await agent._send_stream_request("/messages", {}))
        self.assertEqual(agent.last_error, "HTTP 400: " + "文" * 500)

    async def test_automatic_close_at_eof_retains_http_diagnostic(self):
        for error in (httpx.CloseError, ValueError):
            with self.subTest(error=error.__name__):
                body = Stream("request refused")
                body.aclose = AsyncMock(side_effect=error("close failed"))
                agent = self.agent(httpx.Response(401, stream=body))
                self.assertIsNone(await agent._send_stream_request("/messages", {}))
                body.aclose.assert_awaited_once()
                self.assertIn("HTTP 401: data: request refused", agent.last_error)

    async def test_unrelated_reader_error_propagates_after_closing(self):
        body = Stream(ValueError("application error"))
        agent = self.agent(httpx.Response(503, stream=body))
        with self.assertRaisesRegex(ValueError, "application error"):
            await agent._send_stream_request("/messages", {})
        self.assertTrue(body.closed)
        self.assertEqual(agent.usage.turns[0].http_attempts, 1)
