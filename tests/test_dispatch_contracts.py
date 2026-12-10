"""Actual registry dispatch and information batches, without a model service."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.agent_loop import AgentConfig, AgentLoop
from src.compaction import CompactionConfig
from src.executor import ExecutionResult
from src.parser import Command, StreamingParser
from src.provider import ProviderConfig
from src.tool_registry import ToolResult, ToolSpec
from test_stream_state import Wire


class DispatchContracts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='thinkflow-dispatch-')))
        self.agent = AgentLoop(AgentConfig(cwd=str(self.root), compaction=CompactionConfig(enabled=False),
            provider=ProviderConfig(base_url='http://fixture.test', model='fixture')), event_sink=lambda event: None)
        self.addAsyncCleanup(self.agent.close)

    async def _serve_text(self, *replies):
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, stream=Wire([replies[len(requests) - 1]]))

        await self.agent.client.aclose()
        self.agent.client = httpx.AsyncClient(base_url='http://fixture.test', transport=httpx.MockTransport(respond))
        return requests

    async def test_registry_preserves_builtin_failure_and_override_in_each_channel(self):
        missing = await self.agent.tool_registry.execute('read', {'path': 'missing.txt'})
        self.assertIsInstance(missing, ExecutionResult)
        self.assertFalse(missing.success)
        calls = []

        async def replacement(arguments):
            calls.append(arguments)
            return ToolResult('replacement body')

        self.agent.tool_registry.register(ToolSpec('read', 'replacement',
            {'type': 'object', 'properties': {'path': {'type': 'string'}}}), replacement)
        direct = await self.agent.tool_registry.execute('read', {'path': 'direct'})
        text = await self.agent._execute_command(Command('1', 'read', path='text'))
        native = await self.agent._execute_traditional_result('read', {'path': 'native'}, tool_id='native')
        self.assertEqual(str(direct), 'replacement body')
        self.assertEqual((text.content, native.content), ('replacement body', 'replacement body'))
        self.assertEqual([call['path'] for call in calls], ['direct', 'text', 'native'])

    async def test_tools_registered_after_start_are_discoverable_and_callable(self):
        async def lookup(arguments):
            return ToolResult('found')

        self.agent.tool_registry.register(ToolSpec('project_lookup', 'Find a project symbol',
            {'type': 'object', 'properties': {}}), lookup)
        catalog = next(t['function']['description'] for t in self.agent._openai_provider_tools()
                       if t['function']['name'] == 'load_tools')
        self.assertIn('project_lookup: Find a project symbol', catalog)
        await self.agent._load_tools({'names': ['project_lookup']})
        self.assertIn('project_lookup', self.agent._enabled_native_tool_names())
        result = await self.agent._execute_traditional_result('project_lookup', {}, tool_id='lookup')
        self.assertEqual(result.content, 'found')

    async def test_receipt_replay_preserves_content_and_process_output_separately(self):
        (self.root / 'present.txt').write_text('first\nsecond\nthird\n', encoding='utf-8')
        calls = []

        async def process(arguments):
            calls.append(arguments)
            return ExecutionResult(True, tool='process_fixture', stdout='output\n',
                                   content='artifact: result.png', exit_code=0)

        self.agent.tool_registry.register(ToolSpec('process_fixture', 'fixture',
            {'type': 'object', 'properties': {}}), process)
        for name, arguments in [('read', {'path': 'present.txt', 'offset': 2, 'limit': 1}),
                                ('list_files', {'path': '.'}), ('process_fixture', {})]:
            first = await self.agent._execute_traditional_tool(name, arguments, tool_id=name)
            repeated = await self.agent._execute_traditional_tool(name, arguments, tool_id=name)
            self.assertEqual(first, repeated, name)
        self.assertEqual(calls, [{}])
        snapshot = json.loads(json.dumps(self.agent.to_snapshot()))
        self.agent.load_snapshot(snapshot)
        restored = await self.agent._execute_traditional_tool('process_fixture', {}, tool_id='process_fixture')
        self.assertIn('artifact: result.png', restored)
        self.assertEqual(restored.count('output\n'), 1)
        self.assertEqual(calls, [{}])

    async def test_native_read_failure_keeps_independent_result_but_stops_write_chain(self):
        (self.root / 'present.txt').write_text('INDEPENDENT_CONTENT', encoding='utf-8')
        await self.agent._handle_traditional_tools([
            {'id': 'a', 'name': 'read', 'input': json.dumps({'path': 'missing.txt'})},
            {'id': 'b', 'name': 'read', 'input': json.dumps({'path': 'present.txt'})},
        ])
        self.assertEqual([r.status for r in self.agent.context.records], ['failed', 'success'])
        self.assertIn('INDEPENDENT_CONTENT', self.agent.messages[-1]['content'])
        await self.agent._handle_traditional_tools([
            {'id': 'c', 'name': 'read', 'input': json.dumps({'path': 'missing.txt'})},
            {'id': 'd', 'name': 'write', 'input': json.dumps({'path': 'must-not-exist.txt', 'content': 'bad'})},
        ])
        self.assertEqual(self.agent.context.records[-1].status, 'skipped')
        self.assertFalse((self.root / 'must-not-exist.txt').exists())
        self.agent.load_snapshot(json.loads(json.dumps(self.agent.to_snapshot())))
        await self.agent._handle_traditional_tools([
            {'id': 'd', 'name': 'write', 'input': json.dumps({'path': 'must-not-exist.txt', 'content': 'bad'})},
        ])
        self.assertEqual(self.agent.context.records[-1].status, 'failed')
        self.assertFalse((self.root / 'must-not-exist.txt').exists())

    async def test_restored_blocking_read_replay_delivers_its_receipt(self):
        source = self.root / 'source.txt'
        source.write_text('original content', encoding='utf-8')
        read = '<tf-read id="1" path="source.txt" />'
        await self._serve_text(read, 'First answer.')
        await self.agent.run('Read the file.')
        snapshot = json.loads(json.dumps(self.agent.to_snapshot()))

        self.agent = AgentLoop(self.agent.config, event_sink=lambda event: None)
        self.addAsyncCleanup(self.agent.close)
        self.agent.load_snapshot(snapshot)
        source.write_text('changed after first read', encoding='utf-8')
        requests = await self._serve_text(read, 'Second answer.')
        await self.agent.run('Show the original read result again.')
        self.assertEqual(len(requests), 2)
        observation = requests[1]['messages'][-1]['content']
        self.assertIn('receipt:1', observation)
        self.assertIn('original content', observation)
        self.assertNotIn('changed after first read', observation)
        self.assertEqual(len(self.agent.context.records), 1)
        self.assertEqual(self.agent.messages[-1]['content'], 'Second answer.')

    async def test_snapshot_switch_resets_both_parser_id_windows_and_keeps_receipt_checks(self):
        from test_stream_completion_regression import Stream, choice

        initial = json.loads(json.dumps(self.agent.to_snapshot()))
        source = self.root / 'source.txt'
        read = '<tf-read id="1" path="source.txt" />'
        append = '<tf-append id="2" path="source.txt">A</tf-append>'
        for channel in ('content', 'reasoning_content'):
            with self.subTest(channel=channel):
                self.agent.load_snapshot(initial)
                source.write_text('old session', encoding='utf-8')
                final = ({'content': append + append + 'New answer.'} if channel == 'content'
                         else {'reasoning_content': append + append, 'content': 'New answer.'})
                replies = [Stream(choice({channel: read}, 'stop')),
                           Stream(choice({'content': 'Old answer.'}, 'stop')),
                           Stream(choice({channel: read}, 'stop')),
                           Stream(choice(final, 'stop'))]
                requests = []

                def respond(request):
                    requests.append(json.loads(request.content))
                    return httpx.Response(200, stream=replies[len(requests) - 1])

                await self.agent.client.aclose()
                self.agent.client = httpx.AsyncClient(base_url='http://fixture.test', transport=httpx.MockTransport(respond))
                await self.agent.run('Read the old session file.')
                self.agent.load_snapshot({**initial, 'session_id': 'new-session'})
                source.write_text('new session', encoding='utf-8')
                await self.agent.run('Read the new session file and append once.')
                self.assertEqual(len(requests), 4)
                self.assertIn('new session', requests[3]['messages'][-1]['content'])
                self.assertNotIn('old session', requests[3]['messages'][-1]['content'])
                self.assertEqual(source.read_text(encoding='utf-8'), 'new sessionA')
                self.assertEqual([(r.id, r.status) for r in self.agent.context.records],
                                 [('1', 'success'), ('2', 'success')])

    async def test_changed_input_to_unknown_write_stops_before_next_request(self):
        await self._serve_text('<tf-write id="1" path="log">first</tf-write>')
        unknown = ExecutionResult(False, tool='write', status='unknown', error='receipt unavailable')
        with patch.object(self.agent.executor, 'execute', AsyncMock(return_value=unknown)):
            await self.agent.run('Write the log.')
        self.assertEqual(self.agent.stopped_reason, 'unconfirmed_side_effect')

        requests = await self._serve_text(
            '<tf-write id="1" path="log">changed</tf-write>\n<tf-touch id="2" path="same-batch" />',
            '<tf-touch id="3" path="next-request" />Done.')
        await self.agent.run('Continue.')
        self.assertEqual(self.agent.stopped_reason, 'unconfirmed_side_effect')
        self.assertEqual(len(requests), 1)
        self.assertFalse(any((self.root / name).exists() for name in ('log', 'same-batch', 'next-request')))

    async def test_collision_feedback_preserves_success_and_sends_failed_payload_once(self):
        requests = await self._serve_text(
            '<tf-write id="1" path="log">accepted</tf-write>\n'
            '<tf-write id="1" path="log">REJECTED_PAYLOAD</tf-write>\n'
            '<tf-touch id="2" path="skipped" />', 'Done.')
        await self.agent.run('Prepare the file.')
        self.assertEqual(len(requests), 2)
        observation = requests[1]['messages'][-1]['content']
        self.assertIn('evidence_ref="receipt:1"', observation)
        self.assertEqual(observation.count('REJECTED_PAYLOAD'), 1)
        self.assertNotIn('starting at 2', observation)
        self.assertEqual(self.agent.context.start_stamp, 3)

    async def test_text_read_failure_and_later_read_return_in_same_feedback(self):
        await self._assert_text_read_batch()

    async def test_native_arguments_interleaved_with_text_do_not_reorder_effects(self):
        def delta(**values):
            return {'choices': [{'delta': values}]}

        frames = [
            delta(content='<tf-write id="1" path="earlier.txt">first</tf-write>\n'),
            delta(tool_calls=[{'index': 0, 'id': 'reader', 'function': {'name': 'read',
                              'arguments': '{"path":"'}}]),
            delta(reasoning_content='<tf-write id="2" path="later.txt">'),
            delta(reasoning_content='would reverse the read</tf-write>'),
            delta(content='<tf-touch id="3" path="also-later.txt" need_result="true" />'),
            delta(tool_calls=[{'index': 0, 'function': {'arguments': 'later.txt"}'}}]),
            {'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]},
        ]
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            events = frames if len(requests) == 1 else [
                {'choices': [{'delta': {'content': 'done'}, 'finish_reason': 'stop'}]}]
            return httpx.Response(200, text=''.join('data: ' + json.dumps(event) + '\n\n'
                                                   for event in events) + 'data: [DONE]\n\n')

        await self.agent.client.aclose()
        self.agent.client = httpx.AsyncClient(base_url='http://fixture.test', transport=httpx.MockTransport(respond))
        await self.agent.run('Prepare the first note, then inspect the other file.')
        self.assertEqual(len(requests), 2)
        self.assertEqual((self.root / 'earlier.txt').read_text(), 'first')
        self.assertFalse((self.root / 'later.txt').exists())
        self.assertFalse((self.root / 'also-later.txt').exists())
        self.assertEqual([(r.id, r.status) for r in self.agent.context.records],
                         [('1', 'success'), ('reader', 'failed'), ('2', 'skipped'), ('3', 'skipped')])
        replay = next(m for m in requests[1]['messages'] if m.get('tool_call_id') == 'reader')
        self.assertIn('status="failed"', replay['content'])
        self.assertIn('status="skipped"', replay['content'])
        self.assertIn('issue a new command ID', replay['content'])
        self.assertEqual(self.agent.usage.turns[0].commands_executed, 1)

    async def test_explicit_read_boundary_settles_prior_independent_read_failure(self):
        await self._assert_text_read_batch(need_result=True)

    async def _assert_text_read_batch(self, need_result=False):
        (self.root / 'present.txt').write_text('INDEPENDENT_CONTENT', encoding='utf-8')
        self.agent.config.provider.enable_native_tools = False
        requests = []

        class ReadBatch(httpx.AsyncByteStream):
            async def __aiter__(self):
                boundary = ' need_result="true"' if need_result else ''
                for text in ('<tf-read id="1" path="missing.txt" />\n',
                             f'<tf-read id="2" path="present.txt"{boundary} />\n'):
                    yield ('data: ' + json.dumps({'choices': [{'delta': {'content': text}}]}) + '\n\n').encode()
                    await asyncio.sleep(.02)
                yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'

        async def send(request):
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 1:
                return httpx.Response(200, stream=ReadBatch())
            self.assertIn('INDEPENDENT_CONTENT', json.dumps(body, ensure_ascii=False))
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"done"},"finish_reason":"stop"}]}\n\n')

        await self.agent.client.aclose()
        self.agent.client = httpx.AsyncClient(base_url='http://fixture.test', transport=httpx.MockTransport(send))
        await self.agent.run('Read both independent files.')
        self.assertEqual(len(requests), 2)
        self.assertEqual([r.status for r in self.agent.context.records], ['failed', 'success'])
        self.assertEqual(self.agent.stopped_reason, 'completed')

    def test_tag_name_accepts_newline_and_tab_without_losing_quoted_attributes(self):
        for separator in (' ', '\n', '\t', '\r\n  '):
            parser = StreamingParser()
            commands = parser.feed(f'<tf-write{separator}id="1" path="a b.txt">body</tf-write>')
            parser.flush()
            self.assertFalse(parser.errors)
            self.assertEqual([(c.path, c.content) for c in commands], [('a b.txt', 'body')])


if __name__ == '__main__':
    unittest.main()
