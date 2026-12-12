"""A glob read must resolve one readable file before observing any bytes."""
import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent_loop import AgentConfig, AgentLoop
from src.changes import content_revision
from src.executor import Executor
from src.parser import Command
from src.provider import ProviderConfig
from src.workspace_search import iter_entries
from test_anthropic_roundtrip import EventStream, block_events, finish
from test_native_write_fallback import native, response


class UniqueReadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='thinkflow-unique-read-'))).resolve()
        self.executor = Executor(str(self.root))
        self.addCleanup(self.executor.close)

    def seed(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())
        return path

    async def test_command_matches_workspace_root_and_keeps_exact_content_and_revision(self):
        path = self.seed('settings.py', 'one\r\n中文\r\n')
        self.assertEqual((await self.executor.glob('**/settings.py')).content, path.name)
        result = await self.executor.execute(Command('1', 'read', path='.', glob='**/settings.py'))
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.path, str(path))
        self.assertEqual(result.content.encode(), path.read_bytes())
        self.assertEqual(result.revision, content_revision(path.read_bytes()))
        self.assertEqual(result.read_note, '[Resolved path: settings.py]')
        exact = await self.executor.read(path.name)
        self.assertEqual(exact.content, result.content)
        self.assertEqual(exact.read_note, '')

    async def test_nested_ignore_rules_policy_and_directories_do_not_count_as_files(self):
        self.seed('.gitignore', 'src/generated/\n')
        self.seed('src/.gitignore', 'temp/\n')
        self.seed('src/generated/unwanted.json', 'generated')
        self.seed('src/temp/another.json', 'ignored')
        self.seed('src/config.json', 'policy excluded')
        self.seed('src/.git/extra.json', 'metadata')
        self.seed('src/folder.json/item.txt', 'directory')
        self.seed('src/模块/current.json', 'chosen')
        result = await self.executor.read('src', glob='**/*.json')
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.content, 'chosen')
        self.assertEqual(result.read_note, '[Resolved path: src/模块/current.json]')

    async def test_empty_or_multiple_matches_neither_read_nor_grant_and_stop_at_two(self):
        for name in ('a', 'b', 'c'):
            self.seed(f'src/{name}.py', 'unseen')
        visited = []

        def trace(*args):
            for entry in iter_entries(*args):
                visited.append(entry.relative)
                yield entry

        with patch.object(self.executor, '_read_preview') as preview:
            missing = await self.executor.read('src', glob='**/absent.py')
            self.assertFalse(missing.success)
            self.assertIn('未找到', missing.error)
            with patch('src.executor.iter_entries', trace):
                ambiguous = await self.executor.read('src', glob='*.py', defer_until_feedback='read')
            preview.assert_not_called()
        self.assertFalse(ambiguous.success)
        self.assertEqual(ambiguous.content, '')
        self.assertEqual(visited, ['a.py', 'b.py'])
        self.assertIn('src/a.py', ambiguous.error)
        self.assertIn('src/b.py', ambiguous.error)
        self.assertNotIn('unseen', ambiguous.error)
        self.assertFalse(self.executor.has_pending_reads)
        result = await self.executor.execute(Command('2', 'write', path='src/a.py', content='blind'))
        self.assertIn('read_required', result.error)

    async def test_directory_and_nonempty_pattern_are_required(self):
        self.seed('src/a.py', 'original')
        for root, pattern in [('', '*.py'), ('src/a.py', '*.py'), ('missing', '*'),
                              ('src', ''), ('src', '   '), ('src', False)]:
            with self.subTest(path=root, glob=pattern):
                self.assertFalse((await self.executor.read(root, glob=pattern)).success)

    async def test_clipped_range_waits_for_feedback_on_the_actual_target(self):
        path = self.seed('src/pkg/settings.py', 'hidden\n中文abcd\ntail')
        self.executor.max_read_chars = 3
        read = await self.executor.read('src', offset=2, limit=1, glob='**/settings.py',
                                        defer_until_feedback='read')
        self.assertEqual(read.content, '中文a')
        self.assertTrue(read.truncated)
        self.assertIn('src/pkg/settings.py', read.read_note)
        self.assertIn('[Lines 2-2 of 3]', read.read_note)
        edit = Command('1', 'edit', path='src/pkg/settings.py', old_text='中文a', new_text='seen')
        self.assertIn('read_required', (await self.executor.execute(edit)).error)
        self.executor.deliver_read_feedback({'read'})
        unseen = Command('2', 'edit', path=edit.path, old_text='bcd', new_text='blind')
        self.assertIn('read_required', (await self.executor.execute(unseen)).error)
        self.assertTrue((await self.executor.execute(edit)).success)
        self.assertEqual(path.read_bytes(), b'hidden\nseenbcd\ntail')

    async def test_cancel_after_first_candidate_settles_without_grant(self):
        self.seed('src/a.py', 'first')
        waiting, released = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()

        def hold(root, workspace, recursive, stopped, readable):
            yield from iter_entries(root, workspace, recursive, stopped, readable)
            loop.call_soon_threadsafe(waiting.set)
            if stopped.wait(2):
                released.set()

        with patch('src.executor.iter_entries', hold):
            task = asyncio.create_task(self.executor.read('src', glob='*.py'))
            await asyncio.wait_for(waiting.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(released.is_set())
        write = await self.executor.execute(Command('1', 'write', path='src/a.py', content='blind'))
        self.assertIn('read_required', write.error)

    async def test_text_and_native_feedback_identify_the_chosen_file_in_one_read(self):
        args = {'path': 'src', 'glob': '**/settings.py', 'offset': 2, 'limit': 1}
        tag = '<tf-read id="1" path="src" glob="**/settings.py" offset="2" limit="1" />'
        use = block_events(0, {'type': 'tool_use', 'id': 'r', 'name': 'read', 'input': {}},
                           [{'type': 'input_json_delta', 'partial_json': json.dumps(args)}])
        done = block_events(0, {'type': 'text', 'text': 'Done.'})
        for channel, replies in [
            ('text', [response(tag), response('Done.')]),
            ('openai', [response(tools=[native('r', 'read', **args)]), response('Done.')]),
            ('anthropic', [httpx.Response(200, stream=EventStream(use + finish('tool_use'))),
                           httpx.Response(200, stream=EventStream(done + finish()))]),
        ]:
            with self.subTest(channel=channel):
                path = self.seed('src/pkg/settings.py', 'excluded_line\nvisible_line\n')
                requests = []

                def receive(request):
                    requests.append(json.loads(request.content))
                    return replies[len(requests) - 1]

                config = ProviderConfig(base_url='https://fixture.invalid', model='fixture', max_tokens=1024,
                                        format='anthropic' if channel == 'anthropic' else 'openai',
                                        enable_native_tools=channel != 'text')
                client = httpx.AsyncClient(base_url=config.base_url, transport=httpx.MockTransport(receive))
                with patch.object(AgentLoop, '_new_http_client', return_value=client):
                    agent = AgentLoop(AgentConfig(cwd=str(self.root), provider=config), event_sink=lambda event: None)
                self.addAsyncCleanup(agent.close)
                await agent.run('Read the setting.')
                self.assertEqual(len(requests), 2)
                self.assertEqual([(r.tool, r.glob, r.status) for r in agent.context.records],
                                 [('read', args['glob'], 'success')])
                feedback = json.dumps(requests[1]['messages'])
                self.assertIn('src/pkg/settings.py', feedback)
                self.assertIn('visible_line', feedback)
                self.assertNotIn('excluded_line', feedback)
                edit = await agent.tool_registry.execute('edit', {
                    'path': 'src/pkg/settings.py', 'old_text': 'visible_line', 'new_text': 'updated'})
                self.assertTrue(edit.success, edit.error)
                self.assertEqual(path.read_bytes(), b'excluded_line\nupdated\n')
