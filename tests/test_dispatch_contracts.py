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

    async def test_blank_programs_cannot_produce_success_receipts(self):
        with patch.object(self.agent.executor, '_run_process', new_callable=AsyncMock) as spawn:
            for tool, args in (('python', {'code': ''}), ('bash', {'cmd': '  \n'})):
                result = await self.agent._execute_traditional_result(tool, args, tool_id=tool)
                self.assertFalse(result.success)
                self.assertEqual(self.agent.context.records[-1].status, 'failed')
            spawn.assert_not_awaited()
        write = await self.agent.tool_registry.execute('write', {'path': 'marker', 'content': ''})
        self.assertFalse(write.success)
        self.assertIn('touch', write.error)
        self.assertFalse((self.root / 'marker').exists())
        empty = await self.agent.tool_registry.execute('touch', {'path': 'marker'})
        self.assertTrue(empty.success)
        self.assertEqual((self.root / 'marker').read_bytes(), b'')

    async def test_search_contract_rejects_coerced_parameters_on_all_channels(self):
        (self.root / 'nested').mkdir()
        (self.root / 'nested/log.txt').write_text('UPPERCASE', encoding='utf8')
        for index, (tool, args, field) in enumerate((
                ('list_files', {'recursive': 'false'}, 'recursive'),
                ('grep', {'pattern': 'uppercase', 'case_sensitive': 'false'}, 'case_sensitive'),
                ('glob', {'pattern': '*.txt', 'max_results': True}, 'max_results'),
                ('grep', {}, 'pattern'))):
            with self.subTest(tool=tool, args=args):
                for result in (
                    await self.agent.tool_registry.execute(tool, args),
                    await self.agent._execute_command(Command(str(index), tool, content=json.dumps(args))),
                    await self.agent._execute_traditional_result(tool, args, tool_id=f'n{index}'),
                ):
                    self.assertFalse(result.success)
                    self.assertIn(field, result.error)

        listing = await self.agent.tool_registry.execute('list_files', {'recursive': False})
        self.assertNotIn('log.txt', listing.content)
        hit = await self.agent.tool_registry.execute('grep', {'pattern': 'uppercase', 'case_sensitive': False})
        self.assertIn('UPPERCASE', hit.content)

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

    def test_tool_labels_use_live_registry_and_match_builtin_defaults(self):
        from src.renderer import _tool_badges
        from src.tool_registry import (BUILTIN_TOOL_SPECS, ToolRegistry, TOOL_KIND_EXEC,
                                       TOOL_FLOW_CONFIRM, TOOL_RISK_HIGH)
        defaults = ToolRegistry()
        for name in [spec.name for spec in BUILTIN_TOOL_SPECS] + ['check', 'update_plan', 'image_generate', 'load_tools']:
            with self.subTest(name=name):
                spec = self.agent.tool_registry.registration(name)
                self.assertEqual((defaults.kind(name), defaults.flow(name), defaults.risk(name)),
                                 (spec.kind, spec.flow, spec.risk))
        registry = self.agent.tool_registry
        self.assertEqual(registry.kind('load_tools'), 'state')
        self.assertFalse(registry.information_only('load_tools'))
        registry.register(ToolSpec('publish', 'test', {}, kind=TOOL_KIND_EXEC, flow=TOOL_FLOW_CONFIRM,
                                   risk=TOOL_RISK_HIGH), AsyncMock())
        for label in ('执行', '确认', '高'):
            self.assertIn(label, _tool_badges('publish', registry=registry))
            self.assertNotIn(label, _tool_badges('publish', registry=defaults))

    async def test_text_override_selects_arguments_from_its_own_declaration(self):
        handler = AsyncMock(return_value='OK')
        self.agent.tool_registry.register(ToolSpec('read', 'line by path', {
            'type': 'object', 'properties': {'path': {'type': 'string'}}}), handler)
        cmd, = self.agent.text_parser.feed('<tf-read id="7" path="a" offset="2" limit="3" />')
        result = await self.agent._execute_command(cmd)
        self.assertTrue(result.success)
        handler.assert_awaited_once_with({'path': 'a'})

    async def test_text_python_override_receives_only_declared_alias(self):
        handler = AsyncMock(return_value='OK')
        self.agent.tool_registry.register(ToolSpec('python', 'preview code', {
            'type': 'object', 'properties': {'cmd': {'type': 'string'}}}), handler)
        command, = self.agent.text_parser.feed('<tf-python id="8">print(42)</tf-python>')
        self.assertTrue((await self.agent._execute_command(command)).success)
        handler.assert_awaited_once_with({'cmd': 'print(42)'})

    async def test_earlier_native_default_path_matches_before_the_display_path_is_filled(self):
        from src.context import _command_hash
        agent = self.agent
        first = await agent._execute_traditional_result("list_files", {}, tool_id="past")
        self.assertTrue(first.success)
        old = agent.to_snapshot()
        rec = old['context']['records'][-1]
        rec.pop("native_fingerprint")
        rec.update(path=None, content_hash=_command_hash(Command("past", "list_files", need_result=True)))
        agent.load_snapshot(old)
        with patch.object(agent.executor, 'list_files', new_callable=AsyncMock) as invoke:
            replay = await agent._execute_traditional_result("list_files", {}, tool_id="past")
            self.assertTrue(replay.success, replay.error)
            invoke.assert_not_awaited()
        self.assertEqual(len(agent.context.records), 1)
        for n, args in enumerate(({}, {"path": ""})):
            await agent._execute_traditional_result('list_files', args, tool_id=f'new_{n}')
            self.assertEqual(agent.context.records[-1].path, '.')
            await agent._execute_command(Command(str(n+1), 'list_files', content=json.dumps(args)))
            self.assertEqual(agent.context.records[-1].path, '.')

    async def test_empty_grep_filter_retains_search_default(self):
        (self.root / 'text.txt').write_text('sample line', encoding='utf8')
        args = {'pattern': 'sample', 'file_glob': ''}
        for result in (
            await self.agent.tool_registry.execute('grep', args),
            await self.agent._execute_command(Command('1', 'grep', content=json.dumps(args))),
            await self.agent._execute_traditional_result('grep', args, tool_id='native'),
        ):
            self.assertTrue(result.success)
            self.assertIn('sample line', result.content)

    async def test_check_replay_is_scoped_to_the_current_response_on_both_channels(self):
        (self.root / 'check.txt').write_text('ok')
        args = {'path': 'check.txt', 'equals': 'ok'}
        execute = self.agent._execute_traditional_result
        with self.agent.file_checks.scope():
            self.assertTrue((await execute('check', args, tool_id='test')).success)
            self.assertTrue((await execute('check', args, tool_id='test')).success)
        self.assertEqual(len(self.agent.context.records), 1)
        self.agent.load_snapshot(self.agent.to_snapshot())
        with self.agent.file_checks.scope():
            stale = await execute('check', args, tool_id='test')
        self.assertEqual(stale.status, 'conflict')
        self.assertEqual([r.flow for r in self.agent.context.records], ['blocking', 'blocking'])

    async def test_native_cancellation_and_replay_keep_the_same_durable_receipt(self):
        events = []
        self.agent.events.sink = events.append
        handler = AsyncMock(side_effect=asyncio.CancelledError)
        self.agent.tool_registry.register(ToolSpec('decode', 'decode', {}), handler)
        with self.assertRaises(asyncio.CancelledError):
            await self.agent._execute_traditional_result('decode', {}, tool_id='c')
        snapshot = self.agent.to_snapshot()
        self.agent.load_snapshot(snapshot)
        replay = await self.agent._execute_traditional_result('decode', {}, tool_id='c')
        self.assertEqual(replay.status, 'cancelled')
        self.assertEqual([e['type'] for e in events if e['type'].startswith('tool_')],
                         ['tool_started', 'tool_completed', 'tool_replay'])
        handler.assert_awaited_once()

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

    async def test_availability_and_diagnostics_apply_to_direct_and_model_calls(self):
        registry = self.agent.tool_registry
        handler = AsyncMock(return_value="unexpected")
        registry.register(ToolSpec("lookup", "fixture", {}, available=lambda: False), handler)
        direct = await registry.execute("lookup", {})
        self.assertFalse(direct.success)
        handler.assert_not_awaited()
        self.agent.config.interfaces.web.enabled = False
        self.agent.config.skills.enabled = False
        for tool, setting in [("web_search", "web.enabled"), ("fetch_url", "web.enabled"),
                              ("image_generate", "image_generation"), ("list_skills", "skills.enabled")]:
            with self.subTest(tool=tool):
                direct = await registry.execute(tool, {"prompt": "fixture"})
                result = await self.agent._execute_traditional_result(tool, {"prompt": "fixture"}, tool_id=tool)
                self.assertFalse(result.success)
                self.assertEqual(direct.error, result.error)
                self.assertIn(setting, result.error)

    async def test_cached_tool_output_is_owned_by_each_receipt(self):
        cached = ExecutionResult(True, "catalog", content="shared content")
        self.agent.tool_registry.register(ToolSpec("catalog", "cached", {}), AsyncMock(return_value=cached))
        first = await self.agent._execute_traditional_result("catalog", {}, tool_id="a")
        second = await self.agent._execute_traditional_result("catalog", {}, tool_id="b")
        self.assertEqual((cached.output_refs, cached.output_sizes), ({}, {}))
        self.assertEqual(first.output_refs, {"stdout": "receipt:1:stdout"})
        self.assertEqual(second.output_refs, {"stdout": "receipt:2:stdout"})
        for record in self.agent.context.records:
            self.assertEqual(record.stdout, "shared content")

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
