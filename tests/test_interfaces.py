"""External interfaces bound remote content and resolve image output targets."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from src.interfaces import ExternalInterfaces, InterfaceConfig, _is_relative_to


class TrackedStream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body
        self.bytes_read = 0
        self.closed = False

    async def __aiter__(self):
        for offset in range(0, len(self.body), 1024):
            chunk = self.body[offset:offset + 1024]
            self.bytes_read += len(chunk)
            yield chunk

    async def aclose(self):
        self.closed = True


class WebFetchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.interfaces = ExternalInterfaces(InterfaceConfig(), cwd=os.getcwd())
        self.addCleanup(self.interfaces.executor.close)
        self.interfaces.config.web.allow_private_hosts = True

    async def fetch(self, body, max_chars=1000):
        stream = TrackedStream(body)
        client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream)))
        with patch('src.interfaces.httpx.AsyncClient', return_value=client):
            result = await self.interfaces.fetch_url({
                'url': 'https://example.test/page', 'max_chars': max_chars,
            })
        return result, stream

    async def test_large_response_stops_reading_and_reports_truncation(self):
        result, stream = await self.fetch(b'x' * 1000000)
        self.assertIn('x' * 1000 + '\n\n[THINKFLOW TRUNCATED]', result)
        self.assertLessEqual(stream.bytes_read, 4000 + 4096)
        self.assertTrue(stream.closed)

    async def test_html_download_limit_is_reported_even_with_short_visible_text(self):
        result, stream = await self.fetch(b'<p>hello</p>' + b'<div></div>' * 100000)
        self.assertIn('hello', result)
        self.assertIn('[THINKFLOW TRUNCATED]', result)
        self.assertLessEqual(stream.bytes_read, 4000 + 4096)
        self.assertTrue(stream.closed)

    async def test_visible_text_limit_reports_truncation_before_download_limit(self):
        result, stream = await self.fetch(b'x' * 1500)
        self.assertIn('x' * 1000 + '\n\n[THINKFLOW TRUNCATED]', result)
        self.assertEqual(stream.bytes_read, 1500)

    async def test_html_margin_preserves_complete_visible_text(self):
        body = ('<span>' + '界' * 20 + '</span>') * 40
        result, stream = await self.fetch(body.encode('utf-8'))
        self.assertEqual(result.count('界'), 800)
        self.assertNotIn('[THINKFLOW TRUNCATED]', result)
        self.assertTrue(stream.closed)

    async def test_web_search_uses_streamed_html(self):
        stream = TrackedStream(b'<a href="https://example.test/result">Example result</a>')
        client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream)))
        with patch('src.interfaces.httpx.AsyncClient', return_value=client):
            result = await self.interfaces.web_search({'query': 'example'})
        self.assertIn('Example result', result)
        self.assertIn('https://example.test/result', result)
        self.assertTrue(stream.closed)

    async def test_redirect_target_is_validated_before_request(self):
        self.interfaces.config.web.allow_private_hosts = False
        requests = []
        stream = TrackedStream(b'unread redirect body')

        def respond(request):
            requests.append(str(request.url))
            return httpx.Response(302, headers={'location': 'http://127.0.0.1/private'}, stream=stream)

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with (patch('src.interfaces.httpx.AsyncClient', return_value=client),
              patch('src.interfaces.socket.getaddrinfo', return_value=[])):
            result = await self.interfaces.fetch_url({'url': 'https://example.test/start'})
        self.assertIn('默认拒绝', result)
        self.assertEqual(requests, ['https://example.test/start'])
        self.assertEqual(stream.bytes_read, 0)
        self.assertTrue(stream.closed)

    async def test_redirect_limit_allows_five_hops_and_rejects_six(self):
        for redirects in (5, 6):
            with self.subTest(redirects=redirects):
                requests = []

                def respond(request):
                    requests.append(str(request.url))
                    if len(requests) <= redirects:
                        return httpx.Response(302, headers={'location': f'/hop-{len(requests)}'})
                    return httpx.Response(200, text='done')

                client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
                with patch('src.interfaces.httpx.AsyncClient', return_value=client):
                    result = await self.interfaces.fetch_url({'url': 'https://example.test/start'})
                self.assertEqual(len(requests), 6)
                self.assertIn('done' if redirects == 5 else 'redirect 次数过多', result)


class ImagePathTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_output_rejects_link_to_outside_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace, outside = root / 'workspace', root / 'outside'
            workspace.mkdir()
            outside.mkdir()
            link = workspace / 'link'
            if os.name == 'nt':
                created = subprocess.run(
                    ['cmd', '/c', 'mklink', '/J', str(link), str(outside)], capture_output=True)
                self.assertEqual(created.returncode, 0, created.stderr)
            else:
                link.symlink_to(outside, target_is_directory=True)
            try:
                config = InterfaceConfig.from_config({'interfaces': {'image_generation': {
                    'enabled': True, 'provider': 'command', 'command': ['generator'],
                }}})
                interfaces = ExternalInterfaces(config, cwd=str(workspace))
                self.addCleanup(interfaces.executor.close)
                with patch.object(interfaces, '_run_image_command', new_callable=AsyncMock) as run:
                    result = await interfaces.image_generate({
                        'prompt': 'test', 'output_path': 'link/new/image.png',
                    })
                self.assertIn('拒绝写入 cwd 外路径', result)
                run.assert_not_awaited()
                self.assertFalse((outside / 'new').exists())
                self.assertTrue(_is_relative_to(str(outside / 'image.png'), str(link)))
            finally:
                os.rmdir(link) if os.name == 'nt' else link.unlink()


if __name__ == '__main__':
    unittest.main()
