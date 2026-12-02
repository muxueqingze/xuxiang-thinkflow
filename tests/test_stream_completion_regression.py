import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from src.agent_loop import AgentConfig, AgentLoop
from src.deepseek_dsml import dsml_batch_tail
from src.executor import ExecutionResult
from src.provider import ProviderConfig


def choice(delta, finish=None):
    return {'choices': [{'delta': delta, 'finish_reason': finish}]}


def native_write(finish, *, call_id='write-1', path='result.txt', content='saved'):
    return choice({'tool_calls': [{'index': 0, 'id': call_id, 'function': {
        'name': 'write', 'arguments': json.dumps({'path': path, 'content': content})}}]}, finish)


# Two-read field fixture contributed in ThinkFlow PR #13 (6fd53f5).
DSML_READS = ('<｜DSML｜ calls> '
              '<｜DSML｜ invoke name="read"> <｜DSML｜ parameter name="path" string="true">a.py</｜DSML｜ parameter> </｜DSML｜ invoke> '
              '<｜DSML｜ invoke name="read"> <｜DSML｜ parameter name="path" string="true">b.py</｜DSML｜ parameter> </｜DSML｜ invoke> '
              '</｜DSML｜ calls>')
DSML_LOCALIZED_CMD = 'ls -R store tests 2>/dev/null; echo ---; cat store/models.py'
DSML_LOCALIZED_BASH = ('<｜DSML｜调用名称="bash"> <｜DSML｜参数 name="cmd" string="true">'
                       f'{DSML_LOCALIZED_CMD}</｜DSML｜参数> </｜DSML｜调用>')
DSML_RESUME_CALL = ('<｜DSML｜调用名称="bash"> <｜DSML｜参数 name="cmd" string="true">'
                    'ls -R store</｜DSML｜参数> </｜DSML｜调用>')
DSML_GATEWAY = 'https://api.tokenlab.amd.com/v1'


def dsml_batch(*calls, bare=False):
    parts = []
    for name, args in calls:
        parts.append(f'<｜DSML｜ invoke name="{name}">')
        for key, value in args.items():
            if isinstance(value, str):
                string, payload = 'true', value
            else:
                string, payload = 'false', json.dumps(value)
            parts.append(f'<｜DSML｜ parameter name="{key}" string="{string}">{payload}</｜DSML｜ parameter>')
        parts.append('</｜DSML｜ invoke>')
    batch = ''.join(parts)
    return batch if bare else f'<｜DSML｜ calls>{batch}</｜DSML｜ calls>'


class DsmlBatchTailTests(unittest.TestCase):
    def test_prose_explaining_markup_is_not_a_batch(self):
        prose = ('The opening is <｜DSML｜ calls> ... </｜DSML｜ calls>')
        self.assertFalse(dsml_batch_tail(prose))

    def test_real_batch_and_bare_invoke_still_detected(self):
        self.assertTrue(dsml_batch_tail(DSML_READS))
        self.assertTrue(dsml_batch_tail(dsml_batch(("read", {"path": "a.py"}))))
        self.assertTrue(dsml_batch_tail(dsml_batch(("read", {"path": "a.py"}), bare=True)))
        self.assertTrue(dsml_batch_tail(DSML_LOCALIZED_BASH))

    def test_empty_text_is_not_a_batch(self):
        self.assertFalse(dsml_batch_tail(""))
        self.assertFalse(dsml_batch_tail("  \n "))


class Stream(httpx.AsyncByteStream):
    def __init__(self, *frames):
        self.frames = frames
        self.closed = False

    async def __aiter__(self):
        for frame in self.frames:
            if isinstance(frame, Exception):
                raise frame
            if isinstance(frame, asyncio.Event):
                frame.set()
                await asyncio.Future()
            data = json.dumps(frame) if isinstance(frame, dict) else frame
            yield f'data: {data}\n\n'.encode()

    async def aclose(self):
        self.closed = True


def text_reply(text):
    return Stream(choice({'content': text}, 'stop'), '[DONE]')


BROKEN_PYTHON_WRITE = ('<tf-write id="1" path="store/orders.py">items = {}\n'
                       'for sku, qty-boldster in items.items():\n    pass\n</tf-write>')


class StreamCompletionTests(unittest.IsolatedAsyncioTestCase):
    def scripted(self, *streams, protocol='openai', max_auto_continues=0, require_final_response=True,
                 provider=None):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        requests, events = [], []
        provider = provider or ProviderConfig(model='fixture', format=protocol, max_tokens=1024)

        def reply(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, stream=streams[len(requests) - 1])

        client = httpx.AsyncClient(base_url=provider.base_url or 'https://fixture.invalid',
                                   transport=httpx.MockTransport(reply))
        with patch.object(AgentLoop, '_new_http_client', return_value=client):
            agent = AgentLoop(AgentConfig(cwd=directory, provider=provider, max_auto_continues=max_auto_continues,
                max_retries=0, require_final_response=require_final_response), event_sink=events.append)
        self.addAsyncCleanup(agent.close)
        return agent, requests, events

    async def test_disconnect_after_tool_finish_returns_one_receipt_then_short_answer(self):
        tool = Stream(native_write('tool_calls'), httpx.RemoteProtocolError('lost trailer'))
        answer = Stream(choice({'content': 'OK'}, 'stop'), httpx.ReadError('lost trailer'))
        agent, requests, events = self.scripted(tool, answer)
        await agent.run('Write the file and confirm.')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(len(requests), 2)
        self.assertEqual([(m['tool_call_id'], m['role']) for m in requests[1]['messages']
                          if m['role'] == 'tool'], [('write-1', 'tool')])
        self.assertEqual([(r.id, r.status) for r in agent.context.records], [('write-1', 'success')])
        self.assertEqual((Path(agent.config.cwd) / 'result.txt').read_text(), 'saved')
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), 'OK')
        self.assertTrue(tool.closed and answer.closed)

    async def test_dsml_batch_uses_native_receipts_and_literal_parameter_values(self):
        contents = '  Example: <tf-read id="12" path="unused"/> & <\\/tf-card>\n'
        source = ('  \n<｜DSML｜ calls><｜DSML｜ invoke name="write">'
                  '<｜DSML｜ parameter name="path" string="true">result.txt</｜DSML｜ parameter>'
                  f'<｜DSML｜ parameter name="content" string="true">{contents}</｜DSML｜ parameter>'
                  '</｜DSML｜ invoke></｜DSML｜ calls>')
        reads = DSML_READS.replace('a.py', 'result.txt').replace('b.py', 'result.txt').replace(
            '</｜DSML｜ invoke>', '<｜DSML｜ parameter name="limit" string="false">1</｜DSML｜ parameter></｜DSML｜ invoke>')
        agent, requests, events = self.scripted(
            Stream(*(choice({'content': source[i:i+3]}) for i in range(0, len(source), 3)), '[DONE]'),
            Stream(choice({'content': reads}, 'stop')),
            Stream(choice({'content': 'Done.'}, 'stop')))
        agent.config.provider.model = 'deepseek-flash'
        agent.config.provider.native_tools = ['write', 'read']
        await agent.run('Write the protocol example then read it back.')
        self.assertEqual((Path(agent.config.cwd) / 'result.txt').read_text(), contents)
        self.assertEqual([(r.tool, r.status, r.flow) for r in agent.context.records],
                         [('write', 'success', 'blocking'), ('read', 'success', 'blocking'), ('read', 'success', 'blocking')])
        messages = requests[-1]['messages']
        ids = [call['id'] for m in messages for call in m.get('tool_calls', [])]
        self.assertEqual([m['tool_call_id'] for m in messages if m['role'] == 'tool'], ids)
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual([json.loads(c['function']['arguments'])['limit'] for m in messages
                          for c in m.get('tool_calls', []) if c['function']['name'] == 'read'], [1, 1])
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), 'Done.')

    async def test_dsml_text_batch_uses_fifo_and_batches_text_receipts(self):
        contents = 'Example: <tf-read id="99" path="unused"/> </old><new> <\\/tf-write>\n'
        source = dsml_batch(
            ('tf-write', {'path': 'result.txt', 'content': contents}),
            ('tf-edit', {'id': 3, 'path': 'result.txt', 'match': 'file', 'old_text': contents,
                         'new_text': contents + 'updated\n'}),
            ('tf-list_files', {'path': '.', 'recursive': False}),
            ('tf-read', {'path': 'result.txt', 'offset': '2', 'limit': 1}),
        )
        agent, requests, events = self.scripted(
            Stream(choice({'reasoning_content': '<tf-touch id="1" path="marker.txt"/>'}),
                   *(choice({'content': source[index:index + 29]}) for index in range(0, len(source), 29)), '[DONE]'),
            Stream(choice({'content': 'Done.'}, 'stop')))
        agent.config.provider.model = 'deepseek-v4.1-flash'
        agent.config.provider.enable_native_tools = False
        await agent.run('Write the example, edit it, then check the files.')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual((Path(agent.config.cwd) / 'result.txt').read_text(), contents + 'updated\n')
        self.assertEqual([(r.id, r.tool, r.status, r.flow) for r in agent.context.records], [
            ('1', 'touch', 'success', 'delayed'), ('2', 'write', 'success', 'delayed'),
            ('3', 'edit', 'success', 'delayed'), ('4', 'list_files', 'success', 'blocking'),
            ('5', 'read', 'success', 'blocking'),
        ])
        self.assertEqual(len(requests), 2)
        self.assertTrue(all('tools' not in request for request in requests))
        messages = requests[1]['messages']
        self.assertFalse(any(m['role'] == 'tool' or 'tool_calls' in m for m in messages))
        feedback = messages[-1]['content']
        self.assertIn('id="4"', feedback)
        self.assertIn('id="5"', feedback)
        self.assertIn('updated', feedback)
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), 'Done.')

    async def test_spaced_dsml_delimiters_execute_without_changing_payload_or_prose(self):
        contents = '  literal  <｜DSML｜  calls > and </｜DSML｜  invoke >\n\tkeep  spaces  \n'
        answer = 'Done.  Preserved   spaces, including `<｜DSML｜  calls >`.'
        for bare, invoke, invoke_end, param in ((False, 'invoke   name', 'invoke', 'parameter'),
                                                 (True, 'invoke\tname', 'invoke', 'parameter'),
                                                 (False, '调用 名称', '调用', '参数')):
            with self.subTest(bare=bare, invoke=invoke):
                body = f'<｜ DSML ｜  {invoke} = "write" >'
                for key, string, value in (('path', 'true', 'result  file.txt'),
                                           ('content', 'true', contents), ('need_result', 'false', 'true')):
                    body += (f'<｜DSML｜  {param} \tname = "{key}"  string = "{string}" >'
                             f'{value}</｜DSML｜  {param} >')
                body += f'</｜DSML｜  {invoke_end} >'
                wire = body if bare else f'<｜DSML｜\t calls >{body}</｜ DSML ｜  calls >'
                frames = [choice({'content': wire[index:index + 3]}) for index in range(0, len(wire), 3)]
                provider = ProviderConfig(base_url=DSML_GATEWAY, model='DeepSeek-V4.1-Flash',
                                          enable_native_tools=False)
                agent, requests, events = self.scripted(Stream(*frames, '[DONE]'), text_reply(answer),
                                                         provider=provider)
                await agent.run('Write the example exactly, then confirm.')
                self.assertEqual(agent.stopped_reason, 'completed')
                self.assertEqual(len(requests), 2)
                self.assertEqual([(r.tool, r.status) for r in agent.context.records], [('write', 'success')])
                self.assertFalse(any(e['type'] == 'provider_protocol_error' for e in events))
                self.assertEqual(Path(agent.config.cwd, 'result  file.txt').read_bytes(), contents.encode())
                self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), answer)

    async def test_dsml_decodes_observed_localized_tags(self):
        for native, bare in ((True, False), (False, False), (True, True)):
            with self.subTest(native=native, bare=bare):
                call = DSML_LOCALIZED_BASH if native else DSML_LOCALIZED_BASH.replace('="bash"', '="tf-bash"', 1)
                wire = call if bare else f'<｜DSML｜ calls> {call} </｜DSML｜ calls>'
                agent, requests, events = self.scripted(text_reply(wire), text_reply('Done.'))
                agent.config.provider.model = 'deepseek-flash'
                agent.config.provider.enable_native_tools = native
                agent.config.provider.native_tools = ['bash']
                result = ExecutionResult(True, tool='bash', exit_code=0)
                with patch.object(agent.executor, 'execute', return_value=result) as execute:
                    await agent.run('Inspect the store files.')
                execute.assert_awaited_once()
                command = execute.await_args.args[0]
                self.assertEqual((command.tool, command.cmd), ('bash', DSML_LOCALIZED_CMD))
                self.assertEqual([(r.tool, r.status) for r in agent.context.records], [('bash', 'success')])
                self.assertEqual(len(requests), 2)
                self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), 'Done.')

    async def test_dsml_recovers_bare_resume_sample_in_text_mode(self):
        provider = ProviderConfig(base_url=DSML_GATEWAY, model='DeepSeek-V4.1-Flash', enable_native_tools=False)
        agent, requests, _ = self.scripted(text_reply(DSML_RESUME_CALL), text_reply('Done.'), provider=provider)
        with patch.object(agent.executor, 'execute', return_value=ExecutionResult(True, tool='bash', exit_code=0)) as execute:
            await agent.run('Inspect the store files.')
        execute.assert_awaited_once()
        command = execute.await_args.args[0]
        self.assertEqual((command.tool, command.cmd), ('bash', 'ls -R store'))
        self.assertEqual([(r.tool, r.status) for r in agent.context.records], [('bash', 'success')])
        self.assertEqual(len(requests), 2)
        self.assertNotIn('tools', requests[0])

    async def test_gateway_recovers_localized_bare_batch_only_for_deepseek(self):
        wire = ('<｜DSML｜调用名称="write"> <｜DSML｜参数 name="path" string="true">result.txt</｜DSML｜参数> '
                '<｜DSML｜参数 name="content" string="true">gateway-result</｜DSML｜参数> </｜DSML｜调用> '
                '<｜DSML｜调用名称="read"> <｜DSML｜参数 name="path" string="true">result.txt</｜DSML｜参数> </｜DSML｜调用>')
        for model, recover in (('DeepSeek-V4.1-Flash', True), ('gpt-6.2-sol', False)):
            with self.subTest(model=model):
                provider = ProviderConfig(base_url=DSML_GATEWAY, model=model, enable_native_tools=False)
                agent, requests, events = self.scripted(text_reply(wire), text_reply('Done.'), provider=provider)
                await agent.run('Write and read the result.')
                result = Path(agent.config.cwd, 'result.txt')
                self.assertEqual(agent.stopped_reason, 'completed')
                self.assertEqual(requests[0]['model'], model)
                self.assertNotIn('tools', requests[0])
                for request in requests:
                    self.assertNotIn('thinking', request)
                output = ''.join(event['text'] for event in events if event['type'] == 'text_delta')
                if recover:
                    self.assertEqual(result.read_text(), 'gateway-result')
                    self.assertEqual([(record.tool, record.status) for record in agent.context.records],
                                     [('write', 'success'), ('read', 'success')])
                    self.assertEqual(len(requests), 2)
                    self.assertIn('gateway-result', requests[1]['messages'][-1]['content'])
                    self.assertEqual(output, 'Done.')
                else:
                    self.assertFalse(result.exists())
                    self.assertEqual(agent.context.records, [])
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(output, wire)

    async def test_dsml_recovers_bare_english_text_batch(self):
        batch = dsml_batch(('touch', {'path': 'first.txt'}), ('tf-touch', {'path': 'second.txt'}), bare=True)
        source = f'\n  {batch}\n\t'
        frames = [choice({'content': source[index:index + 3]}) for index in range(0, len(source), 3)]
        agent, _, _ = self.scripted(Stream(*frames, '[DONE]'), text_reply('Done.'))
        agent.config.provider.model = 'deepseek-flash'
        agent.config.provider.enable_native_tools = False
        await agent.run('Create both files.')
        self.assertEqual([(r.tool, r.status) for r in agent.context.records], [('touch', 'success')] * 2)
        self.assertTrue(Path(agent.config.cwd, 'first.txt').is_file())
        self.assertTrue(Path(agent.config.cwd, 'second.txt').is_file())

    async def test_dsml_localized_batch_rejects_unknown_tools_mismatched_tags_and_trailing_prose(self):
        call = DSML_RESUME_CALL
        bad_calls = (call.replace('="bash"', '="other"', 1),
                     call.replace('</｜DSML｜参数>', '</｜DSML｜ parameter>'),
                     call.replace('</｜DSML｜调用>', '</｜DSML｜ invoke>'))
        invalid_batches = [f'<｜DSML｜ calls> {call} {bad_call} </｜DSML｜ calls>' for bad_call in bad_calls]
        invalid_batches.extend((f'{call} {bad_calls[0]}', f'{call}\nThis was an example.'))
        for wire in invalid_batches:
            with self.subTest(wire=wire):
                agent, requests, events = self.scripted(text_reply(wire), text_reply('Corrected.'))
                agent.config.provider.model = 'deepseek-flash'
                agent.config.provider.enable_native_tools = False
                with patch.object(agent.executor, 'execute') as execute:
                    await agent.run('Inspect the store files.')
                execute.assert_not_awaited()
                self.assertEqual(agent.context.records, [])
                self.assertEqual(len(requests), 2)
                self.assertEqual([e['kind'] for e in events if e['type'] == 'provider_protocol_error'],
                                 ['deepseek_tool_markup'])

    async def test_dsml_localized_markdown_and_leading_prose_are_literal(self):
        example = DSML_RESUME_CALL.replace('ls -R store', '<tf-touch id="1" path="example.txt"/>')
        for text in (f'Wire example: {DSML_RESUME_CALL}', f'```xml\n{example}\n```', f'    {example}', f'`{example}`'):
            with self.subTest(text=text):
                agent, requests, events = self.scripted(text_reply(text))
                agent.config.provider.model = 'deepseek-flash'
                agent.config.provider.enable_native_tools = False
                await agent.run('Show a wire format example.')
                self.assertEqual(len(requests), 1)
                self.assertEqual(agent.context.records, [])
                self.assertEqual(agent.messages[-1]['content'], text)
                self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), text)

    async def test_dsml_rejects_the_whole_invalid_text_batch(self):
        first = ('tf-write', {'id': '1', 'path': 'result.txt', 'content': 'must not run'})
        for second in (('tf-other', {}), ('tf-tf-read', {'path': 'result.txt'}), ('read', {}),
                       ('tf-read', {'path': 'result.txt', 'limit': False}),
                       ('tf-read', {'path': 'result.txt', 'id': None}),
                       ('tf-read', {'path': 'result.txt', 'id': '1'})):
            with self.subTest(second=second):
                agent, requests, events = self.scripted(
                    Stream(choice({'content': dsml_batch(first, second)}, 'stop')),
                    Stream(choice({'content': 'Corrected.'}, 'stop')))
                agent.config.provider.model = 'deepseek-flash'
                agent.config.provider.enable_native_tools = False
                await agent.run('Write and read the file.')
                self.assertFalse(Path(agent.config.cwd, 'result.txt').exists())
                self.assertEqual(agent.context.records, [])
                self.assertEqual(len(requests), 2)
                self.assertEqual([e['kind'] for e in events if e['type'] == 'provider_protocol_error'],
                                 ['deepseek_tool_markup'])

    async def test_dsml_text_tool_markdown_is_literal(self):
        example = dsml_batch(('tf-touch', {'path': 'example.txt'}))
        for text in (f'```xml\n{example}\n```', f'    {example}', f'`{example}`'):
            with self.subTest(text=text):
                agent, requests, events = self.scripted(Stream(choice({'content': text}, 'stop')))
                agent.config.provider.model = 'deepseek-flash'
                agent.config.provider.enable_native_tools = False
                await agent.run('Show a Markdown example.')
                self.assertEqual(len(requests), 1)
                self.assertEqual(agent.context.records, [])
                self.assertEqual(agent.messages[-1]['content'], text)
                self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), text)

    async def test_dsml_rejects_the_whole_invalid_or_undeclared_batch(self):
        literal = '<tf-read id="99" path="embedded-example"/>'
        first, _, second = DSML_READS.rpartition('name="read"')
        undeclared = first + 'name="other"' + second.replace('b.py', literal)
        for wire, enable in (
            (undeclared, True),
            (first + 'name="tf-read"' + second, True),
            (DSML_READS.replace('b.py</｜DSML｜ parameter>', 'b.py</｜DSML｜ invoke>'), True),
            (DSML_READS.replace('string="true">b.py', 'string="false">not-json'), True),
            (undeclared, False),
        ):
            with self.subTest(wire=wire, enabled=enable):
                agent, requests, events = self.scripted(
                    Stream(choice({'content': wire}, 'stop')), Stream(choice({'content': 'Corrected.'}, 'stop')))
                agent.config.provider.model = 'deepseek-flash'
                agent.config.provider.enable_native_tools = enable
                agent.config.provider.native_tools = ['read']
                await agent.run('Explain the requested format.')
                self.assertEqual(agent.context.records, [])
                self.assertEqual(len(requests), 2)
                self.assertIn('DSML', requests[1]['messages'][-1]['content'])
                self.assertEqual([e['kind'] for e in events if e['type'] == 'provider_protocol_error'],
                                 ['deepseek_tool_markup'])

    async def test_dsml_payload_with_trailing_prose_or_interrupted_stream_does_not_dispatch(self):
        suffix = '\nThis was the wire example.'
        output = ' \n  ' + DSML_READS.replace('b.py', '<tf-read id="99" path="example"/>') + suffix
        for finish, frames in [('stop', [Stream(choice({'content': 'Corrected.'}, 'stop'))]),
                               ('length', [])]:
            with self.subTest(finish=finish):
                agent, requests, events = self.scripted(Stream(choice({'content': output}, finish)), *frames)
                agent.config.provider.model = 'deepseek-flash'
                await agent.run('Explain the wire example.')
                self.assertEqual(agent.context.records, [])
                if finish == 'stop':
                    self.assertEqual(output + 'Corrected.', ''.join(e['text'] for e in events if e['type'] == 'text_delta'))
                    self.assertIn(output, [m.get('content') for m in requests[1]['messages'] if m['role'] == 'assistant'])
                else:
                    self.assertEqual(output, ''.join(e['text'] for e in events if e['type'] == 'text_delta'))
                self.assertIn(output, [m.get('content') for m in agent.messages if m['role'] == 'assistant'])

    async def test_dsml_indented_markdown_preserves_literal_payload_and_history(self):
        example = DSML_READS.replace('a.py', '<tf-read id="12" path="example"/>')
        for indent, batch in (('    ', example), ('\t', example), (' \t', example), ('\t \n    ', example),
                              ('    ', example.replace('｜ calls>', '｜  calls >'))):
            with self.subTest(indent=indent):
                output = indent + batch
                frames = [choice({'content': part}) for part in (indent, batch[:2], batch[2:])]
                agent, requests, events = self.scripted(Stream(*frames, '[DONE]'))
                agent.config.provider.model = 'deepseek-flash'
                await agent.run('Show me the Markdown example.')
                self.assertEqual(agent.context.records, [])
                self.assertEqual(len(requests), 1)
                self.assertEqual(output, ''.join(e['text'] for e in events if e['type'] == 'text_delta'))
                self.assertEqual(output, agent.messages[-1]['content'])
        pwd = '<｜DSML｜ calls><｜DSML｜ invoke name="pwd"></｜DSML｜ invoke></｜DSML｜ calls>'
        frames = [choice({'content': piece}) for piece in ('    \n\t \n', '   ', pwd)]
        agent, _, _ = self.scripted(Stream(*frames, '[DONE]'), Stream(choice({'content': 'Done.'}, 'stop')))
        agent.config.provider.model = 'deepseek-flash'
        agent.config.provider.native_tools = ['pwd']
        await agent.run('Show the current working directory.')
        self.assertEqual([(r.tool, r.status) for r in agent.context.records], [('pwd', 'success')])

    async def test_dsml_native_precedence_and_ordinary_examples(self):
        text = dsml_batch(('pwd', {}))
        real = {'tool_calls': [{'index': 0, 'id': 'provider-1', 'function': {'name': 'pwd', 'arguments': '{}'}}]}
        for batch in (text, dsml_batch(('pwd', {}), bare=True)):
            content = {'content': f'{batch}\nChecking.'}
            for frames in ([choice(content), choice(real, 'tool_calls')],
                           [choice(real), choice(content, 'tool_calls')]):
                agent, _, events = self.scripted(Stream(*frames), text_reply('Done.'))
                agent.config.provider.model = 'deepseek-flash'
                agent.config.provider.native_tools = ['pwd']
                await agent.run('Show the working directory.')
                self.assertEqual([(r.id, r.tool) for r in agent.context.records], [('provider-1', 'pwd')])
                self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), '\nChecking.Done.')
        for model, output in [('fixture', text), ('deepseek-flash', '```xml\n' + text + '\n```'),
                              ('deepseek-flash', 'The opening marker is <｜DSML｜ calls>.')]:
            agent, requests, events = self.scripted(Stream(choice({'content': output}, 'stop')))
            agent.config.provider.model = model
            await agent.run('Explain the wire format.')
            self.assertEqual(len(requests), 1)
            self.assertEqual(agent.context.records, [])
            self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), output)

    async def test_progress_without_requested_artifact_is_corrected_once(self):
        def reply(text):
            return Stream(choice({'content': text}, 'stop'), '[DONE]')

        agent, requests, events = self.scripted(
            reply('我先检查。'),
            reply('我现在写入。<tf-write id="1" path="result.txt">42</tf-write>已写入。'),
            reply('我先检查。'), max_auto_continues=1)
        result = Path(agent.config.cwd, 'result.txt')

        def check_result():
            if not result.exists() or result.read_bytes() != b'42':
                return 'result.txt 应包含 42'

        await agent.run('将 42 写入 result.txt', check_completion=check_result)
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(result.read_bytes(), b'42')
        self.assertEqual(len(requests), 2)
        self.assertIn('result.txt 应包含 42', requests[1]['messages'][-1]['content'])
        self.assertEqual(sum(e['type'] == 'tool_completed' for e in events), 1)

        await agent.run('只复述：我先检查。')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(len(requests), 3)

    async def test_answer_after_write_and_plan_bookkeeping_delivers_in_one_request(self):
        write = '<tf-write id="1" path="result.txt">42</tf-write>'
        plan = '<tf-update_plan id="2">{"explanation":"","steps":[]}</tf-update_plan>'
        for suffix in ('结果是 42。' + plan, '使用示例如下。\n```xml\n' + write):
            with self.subTest(suffix=suffix):
                agent, requests, events = self.scripted(Stream(choice({'content': write + suffix}, 'stop'), '[DONE]'))
                await agent.run('写文件并说明结果')
                self.assertEqual((Path(agent.config.cwd) / 'result.txt').read_bytes(), b'42')
                self.assertEqual(agent.stopped_reason, 'completed')
                self.assertEqual(len(requests), 1)
                self.assertIn(suffix.split('<tf-update_plan')[0], ''.join(
                    e['text'] for e in events if e['type'] == 'text_delta'))

    async def test_progress_before_tools_needs_a_reply_and_new_work_can_continue(self):
        a = '<tf-write id="1" path="a.txt">A</tf-write>'
        b = '<tf-write id="2" path="b.txt">B</tf-write>'
        for channel in ('content', 'reasoning_content'):
            with self.subTest(channel=channel):
                agent, requests, _ = self.scripted(
                    Stream(choice({'content': '我先写第一份。'}), choice({channel: a}, 'stop'), '[DONE]'),
                    Stream(choice({'content': '接着写第二份。' + b}), choice({'content': '<tf-w'}, 'stop'), '[DONE]'),
                    Stream(choice({'content': '两份文件内容分别是 A 和 B。'}, 'stop'), '[DONE]'),
                    max_auto_continues=2)
                await agent.run('写入两个文件，再说明各自内容。')
                self.assertEqual(agent.stopped_reason, 'completed')
                self.assertEqual(len(requests), 3)
                for name in ('a', 'b'):
                    self.assertEqual(Path(agent.config.cwd, name + '.txt').read_bytes(), name.upper().encode())

    async def test_unsent_final_prompt_does_not_leak_into_next_task(self):
        agent, requests, _ = self.scripted(
            Stream(choice({'content': '<tf-touch id="1" path="a" />'}, 'stop'), '[DONE]'),
            Stream(choice({'content': '七'}, 'stop'), '[DONE]'), max_auto_continues=2)
        agent.config.max_run_turns = 1
        await agent.run('创建 a 并告诉我。')
        self.assertEqual(agent.stopped_reason, 'max_run_turns')
        await agent.run('独立问题，只说七。')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertNotIn('[THINKFLOW CONTINUE]', json.dumps(requests[1]))

    async def test_enabled_script_check_cannot_succeed_with_no_verification_budget(self):
        agent, requests, _ = self.scripted(Stream(choice({'content':
            '<tf-write id="1" path="hello.py">print(42)</tf-write>写好了。'}, 'stop'), '[DONE]'))
        agent.config.auto_verify_runnable_artifacts = True
        await agent.run('写好并实际运行 hello.py。')
        self.assertEqual(agent.stopped_reason, 'max_auto_continues')
        self.assertEqual([r.tool for r in agent.context.records], ['write'])
        self.assertEqual(len(requests), 1)

    async def test_failed_completion_check_respects_budget_and_preserves_receipt(self):
        for budget, calls in ((0, 1), (8, 2)):
            with self.subTest(budget=budget):
                agent, requests, events = self.scripted(
                    Stream(choice({'content': '<tf-touch id="1" path="partial" />第一步完成。'}, 'stop'), '[DONE]'),
                    Stream(choice({'content': '【答复】我先检查。'}, 'stop'), '[DONE]'),
                    max_auto_continues=budget)
                await agent.run('完成两个步骤', check_completion=lambda: '仍缺第二项产物')
                self.assertEqual(len(requests), calls)
                self.assertTrue(Path(agent.config.cwd, 'partial').is_file())
                self.assertEqual(len(agent.context.records), 1)
                self.assertEqual(agent.stopped_reason, 'incomplete_response')
                self.assertEqual(agent.last_error, '仍缺第二项产物')
                self.assertEqual([e['stopped_reason'] for e in events if e['type'] == 'run_finished'],
                                 ['incomplete_response'])

    async def test_text_syntax_failure_reopens_prose_ending_and_allows_repair(self):
        agent, requests, _ = self.scripted(
            text_reply(BROKEN_PYTHON_WRITE), text_reply('我稍后检查。'),
            text_reply('<tf-edit id="2" path="store/orders.py"><old>qty-boldster</old>'
                       '<new>qty</new></tf-edit>\n已修复。'), max_auto_continues=1)
        await agent.run('编写订单模块。')
        diagnostic = 'orders.py:2: SyntaxError: cannot assign to expression'
        self.assertEqual(len(requests), 3)
        self.assertIn('[THINKFLOW ERROR', requests[1]['messages'][-1]['content'])
        self.assertIn(diagnostic, requests[1]['messages'][-1]['content'])
        self.assertIn('[THINKFLOW CONTINUE] 任务验收仍缺：', requests[2]['messages'][-1]['content'])
        self.assertIn(diagnostic, requests[2]['messages'][-1]['content'])
        self.assertEqual([(record.tool, record.status) for record in agent.context.records],
                         [('write', 'failed'), ('edit', 'success')])
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertIn(b'for sku, qty in', Path(agent.config.cwd, 'store/orders.py').read_bytes())

    async def test_undefined_module_name_uses_existing_feedback_and_completion_gate(self):
        broken = '<tf-write id="1" path="store/inventory.py">import json\nмузыка\n</tf-write>'
        repair = '<tf-edit id="2" path="store/inventory.py"><old>музыка</old><new>items = {}</new></tf-edit>已修复。'
        diagnostic = "inventory.py:2: NameError: name 'музыка' is not defined"
        for fixed in (False, True):
            with self.subTest(fixed=fixed):
                agent, requests, _ = self.scripted(text_reply(broken), text_reply('我稍后检查。'),
                                                    text_reply(repair if fixed else '写好了。'), max_auto_continues=1)
                await agent.run('编写库存模块。')
                self.assertEqual(len(requests), 3)
                feedback, completion = (request['messages'][-1]['content'] for request in requests[1:])
                self.assertIn('[THINKFLOW ERROR', feedback)
                self.assertIn(diagnostic, feedback)
                self.assertIn('[THINKFLOW CONTINUE] 任务验收仍缺：', completion)
                self.assertIn(diagnostic, completion)
                self.assertEqual(agent.context.records[0].status, 'failed')
                if fixed:
                    self.assertEqual(agent.stopped_reason, 'completed')
                    self.assertEqual(agent.context.records[1].status, 'success')
                else:
                    self.assertEqual(agent.stopped_reason, 'incomplete_response')
                    self.assertIn(diagnostic, agent.last_error)

    async def test_undefined_method_receiver_uses_existing_feedback_and_completion_gate(self):
        broken = ('<tf-write id="1" path="store/inventory.py">class Inventory:\n'
                  '    def __init__(self965) -> None:\n        self.products = {}\n</tf-write>')
        repair = '<tf-edit id="2" path="store/inventory.py"><old>self965</old><new>self</new></tf-edit>已修复。'
        diagnostic = "inventory.py:3: NameError: name 'self' is not defined"
        agent, requests, _ = self.scripted(text_reply(broken), text_reply('写好了。'), text_reply(repair),
                                          max_auto_continues=1)
        await agent.run('编写库存模块。')
        self.assertEqual(len(requests), 3)
        feedback, completion = (request['messages'][-1]['content'] for request in requests[1:])
        self.assertIn('[THINKFLOW ERROR', feedback)
        self.assertIn(diagnostic, feedback)
        self.assertIn('[THINKFLOW CONTINUE] 任务验收仍缺：', completion)
        self.assertIn(diagnostic, completion)
        self.assertEqual([record.status for record in agent.context.records], ['failed', 'success'])
        self.assertEqual(agent.stopped_reason, 'completed')

    async def test_known_broken_python_respects_completion_budget_and_run_scope(self):
        for budget, calls in ((0, 2), (8, 3)):
            with self.subTest(budget=budget):
                agent, requests, _ = self.scripted(
                    text_reply(BROKEN_PYTHON_WRITE), *(text_reply('我稍后检查。') for _ in range(calls - 1)),
                    text_reply('我稍后检查。'), max_auto_continues=budget)
                await agent.run('编写订单模块。')
                self.assertEqual(len(requests), calls)
                self.assertEqual(agent.stopped_reason, 'incomplete_response')
                self.assertIn('orders.py:2: SyntaxError', agent.last_error)
                await agent.run('只复述一句：我稍后检查。')
                self.assertEqual(len(requests), calls + 1)
                self.assertEqual(agent.stopped_reason, 'completed')

    async def test_completion_check_merges_python_diagnostic_with_host_missing(self):
        host_missing = 'index.md 仍未生成'
        agent, requests, _ = self.scripted(
            text_reply(BROKEN_PYTHON_WRITE), text_reply('我稍后检查。'), text_reply('我稍后检查。'),
            max_auto_continues=1)
        await agent.run('编写订单模块并补充索引。', check_completion=lambda: host_missing)
        self.assertEqual(len(requests), 3)
        completion = requests[2]['messages'][-1]['content']
        self.assertIn('[THINKFLOW CONTINUE] 任务验收仍缺：', completion)
        self.assertIn('orders.py:2: SyntaxError', completion)
        self.assertIn(host_missing, completion)

    async def test_completion_check_failure_extends_window_after_file_progress(self):
        write = '<tf-write id="1" path="result.txt">42</tf-write>'
        agent, requests, _ = self.scripted(
            Stream(choice({'content': write + '已写入 result.txt。'}, 'stop'), '[DONE]'),
            text_reply('我稍后确认。'), max_auto_continues=8)
        agent.config.max_run_turns = 1
        await agent.run('写入 result.txt 并确认。', check_completion=lambda: 'result.txt 仍待核对')
        self.assertNotEqual(agent.stopped_reason, 'max_run_turns')
        self.assertEqual(len(requests), 2)
        feedback = next(m['content'] for m in requests[1]['messages']
                        if m.get('role') == 'user' and '[THINKFLOW CONTINUE]' in (m.get('content') or ''))
        self.assertIn('result.txt 仍待核对', feedback)

    async def test_relaxed_dsml_batch_in_reasoning_channel_is_a_protocol_error(self):
        batch = ('<｜DSML｜ invoke name="tf-write">'
                 '<｜DSML｜ parameter name="path" string="true">result.txt</｜DSML｜ parameter>'
                 '<｜DSML｜ parameter name="content" string="true">x</｜DSML｜ parameter>'
                 '</｜DSML｜ invoke>')
        provider = ProviderConfig(base_url=DSML_GATEWAY, model='DeepSeek-V4.1-Flash',
                                  enable_native_tools=False)
        agent, requests, events = self.scripted(
            Stream(choice({'reasoning_content': batch, 'content': 'Done.'}, 'stop'), '[DONE]'),
            text_reply('Done.'), provider=provider, max_auto_continues=1)
        await agent.run('Write the file, then confirm.')
        self.assertEqual([e['kind'] for e in events if e['type'] == 'provider_protocol_error'],
                         ['deepseek_tool_markup'])
        self.assertFalse((Path(agent.config.cwd) / 'result.txt').exists())

    async def test_completion_gate_ignores_a_broken_version_replaced_outside_file_tools(self):
        class ExternalEdit(Stream):
            async def __aiter__(self):
                target.write_bytes(b'items = {}\n')
                async for frame in super().__aiter__():
                    yield frame

        agent, requests, _ = self.scripted(
            text_reply(BROKEN_PYTHON_WRITE), ExternalEdit(choice({'content': '已经修复。'}, 'stop'), '[DONE]'),
            max_auto_continues=1)
        target = Path(agent.config.cwd, 'store/orders.py')
        await agent.run('编写订单模块。')
        self.assertEqual(len(requests), 2)
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(target.read_bytes(), b'items = {}\n')

    async def test_native_write_returns_a_failed_syntax_receipt_with_its_call_id(self):
        agent, requests, _ = self.scripted(
            Stream(native_write('tool_calls', path='module.py', content='return 1\n'), '[DONE]'),
            text_reply('写好了。'))
        await agent.run('编写模块。')
        self.assertEqual(len(requests), 2)
        receipts = [message for message in requests[1]['messages'] if message['role'] == 'tool']
        self.assertEqual([message['tool_call_id'] for message in receipts], ['write-1'])
        self.assertIn("module.py:1: SyntaxError: 'return' outside function", receipts[0]['content'])
        self.assertEqual(agent.context.records[0].status, 'failed')
        self.assertEqual(agent.stopped_reason, 'incomplete_response')

    async def test_completion_check_only_runs_after_tool_results_reach_model(self):
        for protocol in ('openai', 'anthropic'):
            with self.subTest(protocol=protocol):
                def reply(text):
                    if protocol == 'openai':
                        return Stream(choice({'content': text}, 'stop'), '[DONE]')
                    return Stream({'type': 'content_block_start', 'index': 0,
                                   'content_block': {'type': 'text', 'text': text}},
                                  {'type': 'content_block_stop', 'index': 0}, {'type': 'message_stop'})

                agent, requests, _ = self.scripted(reply('<tf-read id="1" path="ticket.txt" />'),
                                                   reply('42'), protocol=protocol)
                Path(agent.config.cwd, 'ticket.txt').write_bytes(b'42')
                checkpoints = []

                def check_read():
                    checkpoints.append(len(requests))
                    self.assertEqual([(r.tool, r.status) for r in agent.context.records], [('read', 'success')])

                await agent.run('读取 ticket.txt', check_completion=check_read)
                self.assertEqual(checkpoints, [2])
                self.assertEqual(len(requests), 2)
                self.assertEqual(agent.stopped_reason, 'completed')

    async def test_user_steering_supersedes_original_completion_check(self):
        agent, requests, _ = self.scripted(Stream(choice({'content': '我先检查。'}, 'stop'), '[DONE]'),
                                          Stream(choice({'content': '已取消。'}, 'stop'), '[DONE]'))
        commands = [[{'prompt': '取消写入，只确认取消。'}], []]

        async def steer():
            return commands.pop(0)

        agent.steering_source = steer
        await agent.run('写入 result.txt', check_completion=lambda: self.fail('过期的写入要求'))
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(len(requests), 2)
        self.assertFalse(Path(agent.config.cwd, 'result.txt').exists())

    async def test_blocked_plan_can_ask_user_before_checking_artifact(self):
        plan = {'explanation': '需要文件名', 'steps': [{'id': 's1', 'title': '写入文件', 'acceptance': '文件存在',
                           'status': 'blocked', 'evidence': []}]}
        question = f'<tf-update_plan id="1">{json.dumps(plan)}</tf-update_plan>请提供文件名。'
        agent, requests, _ = self.scripted(Stream(choice({'content': question}, 'stop'), '[DONE]'))
        await agent.run('写入文件，先问我文件名。', check_completion=lambda: self.fail('正在等用户'))
        self.assertEqual(agent.task_plan['steps'][0]['status'], 'blocked')
        self.assertEqual(len(requests), 1)
        self.assertEqual(agent.stopped_reason, 'awaiting_input')

    async def test_last_turn_does_not_leave_unsent_completion_feedback_for_next_run(self):
        agent, requests, _ = self.scripted(Stream(choice({'content': '我先检查。'}, 'stop'), '[DONE]'),
                                          Stream(choice({'content': '42'}, 'stop'), '[DONE]'),
                                          max_auto_continues=2)
        agent.config.max_run_turns = 1
        await agent.run('写入 result.txt', check_completion=lambda: 'still missing artifact')
        self.assertEqual(agent.stopped_reason, 'max_run_turns')
        await agent.run('只回答 42')
        self.assertNotIn('still missing artifact', json.dumps(requests[1]))
        self.assertEqual(agent.stopped_reason, 'completed')

    async def test_native_file_progress_earlier_in_window_allows_next_turn(self):
        read = choice({'tool_calls': [{'index': 0, 'id': 'read-1', 'function': {
            'name': 'read', 'arguments': '{"path":"result.txt"}'}}]}, 'tool_calls')
        agent, requests, events = self.scripted(
            Stream(native_write('tool_calls'), '[DONE]'), Stream(read, '[DONE]'),
            Stream(choice({'content': 'Done.'}, 'stop')), max_auto_continues=1)
        agent.config.max_run_turns = 2
        await agent.run('Write the file, read it, and confirm.')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(len(requests), 3)
        self.assertEqual(events[-1]['turns'], 3)
        self.assertEqual([(r.id, r.status) for r in agent.context.records],
                         [('write-1', 'success'), ('read-1', 'success')])
        self.assertTrue(any(m.get('tool_call_id') == 'read-1' for m in requests[-1]['messages']))

    async def test_dsml_text_progress_and_final_response_share_one_continuation(self):
        source = dsml_batch(('tf-write', {'path': 'result.txt', 'content': 'saved'}))
        agent, requests, _ = self.scripted(
            Stream(choice({'content': source}, 'stop')), Stream(choice({'content': 'Done.'}, 'stop')),
            max_auto_continues=1)
        agent.config.provider.model = 'deepseek-flash'
        agent.config.provider.enable_native_tools = False
        agent.config.max_run_turns = 1
        await agent.run('Write the file and confirm.')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(len(requests), 2)
        self.assertEqual(agent._auto_continue_count, 1)

    async def test_turn_limit_stops_on_stalled_progress_or_exhausted_budget(self):
        for budget, next_path, expected in ((0, 'extra.txt', 1), (1, 'extra.txt', 2), (8, 'result.txt', 2)):
            with self.subTest(budget=budget, next_path=next_path):
                streams = [Stream(native_write('tool_calls'), '[DONE]')]
                if expected > 1:
                    streams.append(Stream(native_write('tool_calls', call_id='write-2', path=next_path), '[DONE]'))
                agent, requests, _ = self.scripted(*streams, max_auto_continues=budget)
                agent.config.max_run_turns = 1
                await agent.run('Write the required files.')
                self.assertEqual(agent.stopped_reason, 'max_run_turns')
                self.assertEqual(len(requests), expected)
                self.assertEqual([r.status for r in agent.context.records], ['success'] * expected)

    async def test_empty_or_reasoning_only_after_tool_is_not_success(self):
        for delta in ({}, {'content': ' \n', 'reasoning_content': 'checking'}):
            with self.subTest(delta=delta):
                agent, requests, events = self.scripted(Stream(native_write('tool_calls'), '[DONE]'),
                                                       Stream(choice(delta, 'stop'), '[DONE]'),
                                                       Stream(choice(delta, 'stop'), '[DONE]'), max_auto_continues=8)
                await agent.run('Write the file and confirm.')
                self.assertEqual(agent.stopped_reason, 'incomplete_response')
                self.assertTrue(agent.last_error)
                self.assertEqual(len(requests), 3)
                self.assertEqual([(r.id, r.status) for r in agent.context.records], [('write-1', 'success')])
                self.assertEqual([e['kind'] for e in events if e['type'] == 'provider_protocol_error'],
                                 ['empty_assistant_response'])

    async def test_native_receipt_is_enough_for_silent_host(self):
        agent, requests, _ = self.scripted(Stream(native_write('tool_calls'), '[DONE]'),
                                          Stream(choice({}, 'stop'), '[DONE]'), require_final_response=False)
        await agent.run('Write the file.')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(len(requests), 2)
        self.assertEqual(len(agent.context.records), 1)

    async def test_anthropic_text_in_block_start_is_a_real_short_answer(self):
        stream = Stream({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': 'OK'}},
                        {'type': 'content_block_stop', 'index': 0}, {'type': 'message_stop'})
        agent, requests, events = self.scripted(stream, protocol='anthropic')
        await agent.run('Confirm.')
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), 'OK')
        self.assertEqual(agent.stopped_reason, 'completed')
        self.assertEqual(len(requests), 1)

    async def test_incomplete_native_batch_never_executes(self):
        for tail, reason in (([], 'error'), ([httpx.ReadError('lost body')], 'max_auto_continues'),
                             ([{'error': {'message': 'upstream failed'}}, '[DONE]'], 'error')):
            with self.subTest(tail=tail):
                agent, requests, _ = self.scripted(Stream(native_write(None), *tail))
                await agent.run('Write the file.')
                self.assertEqual(agent.stopped_reason, reason)
                if tail and isinstance(tail[0], dict):
                    self.assertEqual(agent.last_error, 'upstream failed')
                self.assertEqual(len(requests), 1)
                self.assertEqual(agent.context.records, [])
                self.assertFalse((Path(agent.config.cwd) / 'result.txt').exists())

    async def test_cancel_while_waiting_for_trailer_does_not_execute(self):
        waiting = asyncio.Event()
        stream = Stream(native_write('tool_calls'), waiting)
        agent, requests, _ = self.scripted(stream)
        task = asyncio.create_task(agent.run('Write the file.'))
        try:
            await asyncio.wait_for(waiting.wait(), 3)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(stream.closed)
        self.assertEqual(agent.stopped_reason, 'cancelled')
        self.assertEqual(len(requests), 1)
        self.assertEqual(agent.context.records, [])
        self.assertFalse((Path(agent.config.cwd) / 'result.txt').exists())
