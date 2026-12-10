"""Bounded reads and workspace paths through the public interface handlers."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from src.interfaces import ExternalInterfaces, InterfaceConfig


class InterfaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.interfaces = ExternalInterfaces(InterfaceConfig(), self.temp.name, executor=Mock())
        self.interfaces.config.web.allow_private_hosts = True

    async def fetch(self, response):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response))
        with patch("src.interfaces.httpx.AsyncClient", return_value=client):
            return await self.interfaces.fetch_url({"url": "https://example.test/page", "max_chars": 1000})

    async def test_source_limit_stops_reading_and_reports_partial_page(self):
        chunks_read = 0

        async def body():
            nonlocal chunks_read
            for _ in range(100):
                chunks_read += 1
                yield b"<p>hello</p>" + b" " * 1012

        response = httpx.Response(200, content=body())
        result = await self.fetch(response)
        self.assertIn("hello", result)
        self.assertIn("[THINKFLOW TRUNCATED]", result)
        self.assertLess(chunks_read, 100)
        self.assertTrue(response.is_closed)

    async def test_visible_text_limit_counts_decoded_characters(self):
        text = "界" * 1000
        for extra in ("", "尾"):
            with self.subTest(extra=extra):
                response = httpx.Response(200, text=f"<p>{text}{extra}</p>")
                result = await self.fetch(response)
                expected = text + ("\n\n[THINKFLOW TRUNCATED] 内容已截断。" if extra else "")
                self.assertEqual(result, f"url: https://example.test/page\n\n{expected}")

    async def test_web_search_parses_streamed_response(self):
        response = httpx.Response(200, text='<a href="https://example.test/docs">Docs</a>')
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response))
        with patch("src.interfaces.httpx.AsyncClient", return_value=client):
            result = await self.interfaces.web_search({"query": "Docs"})
        self.assertIn("1. Docs\n   https://example.test/docs", result)

    async def test_image_accepts_absolute_output_in_resolved_workspace(self):
        # Simulate a workspace mounted under a second spelling on either OS.
        workspace = self.root / "project"
        workspace.mkdir()
        absolute_output = workspace / "image.png"
        self.interfaces.cwd = str(self.root / "alias")
        self.interfaces.config.image_generation.enabled = True
        self.interfaces.config.image_generation.provider = "command"

        def resolve(path):
            return workspace if str(path) == self.interfaces.cwd else path

        with (patch.object(Path, "resolve", resolve),
              patch.object(self.interfaces, "_run_image_command", new_callable=AsyncMock) as generate):
            await self.interfaces.image_generate({"prompt": "test", "output_path": str(absolute_output)})
        generate.assert_awaited_once()
        self.assertEqual(generate.await_args.args[1]["output_path"], str(absolute_output))
