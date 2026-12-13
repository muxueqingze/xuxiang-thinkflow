import asyncio
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from src.agent_loop import AgentConfig, AgentLoop
from src.provider import ProviderConfig
from src.text_filter import MarkdownFenceCommandGate, SafeTextStreamFilter


def choice(delta, finish=None):
    return {'choices': [{'delta': delta, 'finish_reason': finish}]}


def native_write(finish):
    return choice({'tool_calls': [{'index': 0, 'id': 'write-1', 'function': {
        'name': 'write', 'arguments': json.dumps({'path': 'result.txt', 'content': 'saved'})}}]}, finish)


# Two-read field fixture contributed in ThinkFlow PR #13 (6fd53f5).
DSML_READS = ('<｜DSML｜ calls> '
              '<｜DSML｜ invoke name="read"> <｜DSML｜ parameter name="path" string="true">a.py</｜DSML｜ parameter> </｜DSML｜ invoke> '
              '<｜DSML｜ invoke name="read"> <｜DSML｜ parameter name="path" string="true">b.py</｜DSML｜ parameter> </｜DSML｜ invoke> '
              '</｜DSML｜ calls>')
DSML_SPACED_PWD = ('<｜DSML｜\t calls ><｜ DSML ｜  invoke   name = "pwd" >'
                   '</｜DSML｜  invoke ></｜ DSML ｜  calls >')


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


class StreamCompletionTests(unittest.IsolatedAsyncioTestCase):
    def scripted(self, *streams, protocol='openai', max_auto_continues=0, require_final_response=True):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        requests, events = [], []

        def reply(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, stream=streams[len(requests) - 1])

        client = httpx.AsyncClient(base_url='https://fixture.invalid', transport=httpx.MockTransport(reply))
        agent = AgentLoop(AgentConfig(cwd=directory, provider=ProviderConfig(
            model='fixture', format=protocol, max_tokens=1024), max_auto_continues=max_auto_continues,
            max_retries=0, require_final_response=require_final_response), event_sink=events.append)
        agent.client = client
        self.addAsyncCleanup(agent.close)
        return agent, requests, events

    async def test_failed_lookup_does_not_override_the_provider_stop(self):
        for finish in ("refusal", "content_filter", "pause_turn", "model_context_window_exceeded", "length"):
            with self.subTest(finish=finish):
                wire = Stream(choice({"content": '<tf-read id="1" path="missing" />'}),
                              choice({}, finish), "[DONE]")
                agent, requests, _ = self.scripted(wire, Stream(choice({"content": "unexpected"}, "stop"), "[DONE]"))
                await agent.run("Read.")
                self.assertEqual(len(requests), 1)
                self.assertEqual([r.status for r in agent.context.records], ["failed"])
                expected = "max_auto_continues" if finish in ("length", "model_context_window_exceeded") else "error"
                self.assertEqual(agent.stopped_reason, expected)
                self.assertIsNone(agent.last_answer)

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
        contents = '  Example: <tf-read id="12" path="unused"/> & <\\/tf-card> </｜DSML｜  parameter >\n'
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
        self.assertEqual((Path(agent.config.cwd) / 'result.txt').read_bytes(), contents.encode())
        self.assertEqual([(r.tool, r.status, r.flow) for r in agent.context.records],
                         [('write', 'success', 'blocking'), ('read', 'success', 'blocking'), ('read', 'success', 'blocking')])
        messages = requests[-1]['messages']
        ids = [call['id'] for m in messages for call in m.get('tool_calls', [])]
        self.assertEqual([m['tool_call_id'] for m in messages if m['role'] == 'tool'], ids)
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual([json.loads(c['function']['arguments'])['limit'] for m in messages
                          for c in m.get('tool_calls', []) if c['function']['name'] == 'read'], [1, 1])
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), 'Done.')

    async def test_dsml_spaced_tags_preserve_argument_bytes_and_native_receipt(self):
        contents = '  示例 <tf-read id="99" path="example"/>\t </｜DSML｜ parameter>\r\n'
        source = ('<｜DSML｜\t calls ><｜ DSML ｜  invoke   name = "write" >'
                  '<｜DSML｜  parameter \tname = "path"  string = "true" >result  file.txt</｜DSML｜  parameter >'
                  f'<｜DSML｜  parameter \tname = "content"  string = "true" >{contents}</｜DSML｜  parameter >'
                  '</｜DSML｜  invoke ></｜ DSML ｜  calls >')
        agent, requests, events = self.scripted(
            Stream(*(choice({'content': char}) for char in source), '[DONE]'),
            Stream(choice({'content': 'Done.'}, 'stop')))
        agent.config.provider.model = 'DeepSeek-V4.1-Flash'
        agent.config.provider.native_tools = ['write']
        await agent.run('Write the example exactly.')
        self.assertEqual(Path(agent.config.cwd, 'result  file.txt').read_bytes(), contents.encode())
        self.assertEqual([(r.tool, r.status) for r in agent.context.records], [('write', 'success')])
        messages = requests[1]['messages']
        call, = [c for m in messages for c in m.get('tool_calls', [])]
        self.assertEqual(json.loads(call['function']['arguments'])['content'], contents)
        self.assertEqual([m['tool_call_id'] for m in messages if m['role'] == 'tool'], [call['id']])
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), 'Done.')

    async def test_dsml_spaced_reasoning_batch_reports_unexecuted_tools(self):
        agent, requests, events = self.scripted(
            Stream(choice({'reasoning_content': DSML_SPACED_PWD, 'content': 'Done.'}, 'stop')),
            Stream(choice({'content': 'Corrected.'}, 'stop')))
        agent.config.provider.model = 'deepseek-flash'
        agent.config.provider.native_tools = ['pwd']
        await agent.run('Show the working directory.')
        self.assertEqual(agent.context.records, [])
        self.assertIn('DSML', requests[1]['messages'][-1]['content'])
        self.assertEqual([e['kind'] for e in events if e['type'] == 'provider_protocol_error'],
                         ['deepseek_tool_markup'])

    async def test_dsml_rejects_the_whole_invalid_or_undeclared_batch(self):
        literal = '<tf-read id="99" path="embedded-example"/>'
        first, _, second = DSML_READS.rpartition('name="read"')
        for wire, enable in (
            (first + 'name="other"' + second.replace('b.py', literal), True),
            (DSML_READS.replace('b.py</｜DSML｜ parameter>', 'b.py</｜DSML｜ invoke>'), True),
            (DSML_READS.replace('string="true">b.py', 'string="false">not-json'), True),
            (DSML_READS.replace('b.py', literal), False),
            (DSML_SPACED_PWD, True),
            (DSML_SPACED_PWD, False),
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
            with self.subTest(indent=indent, batch=batch):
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

    def test_dsml_documentation_boundaries_in_gate_and_visible_text(self):
        # A document-only tag lets us test both projections without executing tools.
        sample = '<tf-example id="1" />'
        outer = '<tf-example id="2" />'
        marker = '｜ DSML ｜ '
        close = '</' + marker + 'invoke>'
        param = '<' + marker + 'parameter name="content" string="true" >'
        body = param + 'Here is a delimiter: ' + close + ' `' + sample + '\n' + '</' + marker + 'parameter >'
        for invoke in ('<' + marker + 'invoke name="show">' + body + close,
                       '<' + marker + 'invoke broken>' + sample + close,
                       '<' + marker + 'invoke/>', '<' + marker + 'invoker>', '<｜DSML｜ calls>',
                       '</' + marker + 'invoke>', '<｜DSML｜'):
            prefix = 'A literal <' + invoke + '. '
            source = prefix + outer + 'End.'
            for chunks in ([source], list(source)):
                with self.subTest(invoke=invoke, chunks=len(chunks)):
                    gate = MarkdownFenceCommandGate(plugin_tools=('example',))
                    visible = SafeTextStreamFilter(plugin_tools=('example',))
                    for stream in (gate, visible):
                        stream.reset(dsml_examples=True)
                    gated = ''.join(gate.feed(chunk) for chunk in chunks) + gate.flush()
                    rendered = ''.join(visible.feed(chunk) for chunk in chunks) + visible.flush()
                    self.assertNotIn(sample, gated)
                    self.assertIn(outer, gated)
                    self.assertEqual(rendered, prefix + 'End.')

    async def test_dsml_examples_allow_following_file_work_in_both_channels(self):
        text = 'Wire example: ' + DSML_SPACED_PWD
        save = '<tf-write id="1" path="示例.txt">' + DSML_SPACED_PWD + '</tf-write>'
        for channel in ('content', 'reasoning_content'):
            with self.subTest(channel=channel):
                stream = text + '\n' + save
                frames = [choice({channel: char}) for char in stream]
                agent, requests, events = self.scripted(Stream(*frames, choice({'content': 'Done.'}, 'stop')))
                agent.config.provider.model = 'deepseek-flash'
                await agent.run('Save the documented example.')
                self.assertEqual(len(requests), 1)
                self.assertEqual([(r.id, r.tool) for r in agent.context.records], [('1', 'write')])
                self.assertEqual(Path(agent.config.cwd, '示例.txt').read_text(encoding='utf-8'), DSML_SPACED_PWD)
                displayed = ''.join(e['text'] for e in events if e['type'] == 'text_delta')
                self.assertEqual(displayed, text + '\nDone.' if channel == 'content' else 'Done.')
                self.assertEqual(agent.messages[-1]['content'], displayed)

    async def test_dsml_markdown_and_file_payload_preserve_their_own_boundaries(self):
        sample = DSML_SPACED_PWD
        write = '<tf-write id="1" path="example.txt">' + sample + '</tf-write>'
        docs = '```xml\n' + sample + '\n```\nInline `' + sample + '`.\n'
        output = 'Before.\n' + write + '\n' + docs + '<tf-touch id="2" path="done.txt" />Done.'
        agent, requests, events = self.scripted(Stream(*(choice({'content': c}) for c in output), '[DONE]'))
        agent.config.provider.model = 'deepseek-flash'
        await agent.run('Save and explain the example.')
        self.assertEqual(Path(agent.config.cwd, 'example.txt').read_text(encoding='utf-8'), sample)
        self.assertTrue(Path(agent.config.cwd, 'done.txt').is_file())
        self.assertEqual([(r.id, r.tool) for r in agent.context.records], [('1', 'write'), ('2', 'touch')])
        self.assertEqual(len(requests), 1)
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), 'Before.\n\n' + docs + 'Done.')

    def test_dsml_filter_configuration_is_scoped_to_the_current_provider(self):
        # The plugin tag has no runtime tool. Exercise only the text projections.
        text = 'Syntax: <｜DSML｜invoke name="sample"><tf-example id="7" /></｜DSML｜invoke>.'
        gate = MarkdownFenceCommandGate(plugin_tools=('example',))
        visible = SafeTextStreamFilter(plugin_tools=('example',))
        for deepseek in (False, True, False):
            with self.subTest(deepseek=deepseek):
                for stream in (gate, visible):
                    stream.reset(dsml_examples=deepseek)
                self.assertEqual('<tf-example' in gate.feed(text), not deepseek)
                self.assertEqual('<tf-example' in visible.feed(text), deepseek)

    async def test_native_call_after_documented_invoke_keeps_provider_receipt(self):
        native = choice({'tool_calls': [{'index': 0, 'id': 'provider-1', 'function': {
            'name': 'pwd', 'arguments': '{}'}}]}, 'tool_calls')
        for channel in ('content', 'reasoning_content'):
            with self.subTest(channel=channel):
                agent, requests, _ = self.scripted(
                    Stream(choice({channel: 'An example is ' + DSML_SPACED_PWD}), native),
                    Stream(choice({'content': 'Done.'}, 'stop')))
                agent.config.provider.model = 'deepseek-flash'
                agent.config.provider.native_tools = ['pwd']
                await agent.run('Report the working directory.')
                self.assertEqual([(r.id, r.tool) for r in agent.context.records], [('provider-1', 'pwd')])
                self.assertEqual(len(requests), 2)

    async def test_dsml_native_precedence_and_ordinary_examples(self):
        text = '<｜DSML｜ calls><｜DSML｜ invoke name="pwd"></｜DSML｜ invoke></｜DSML｜ calls>'
        real = {'tool_calls': [{'index': 0, 'id': 'provider-1', 'function': {'name': 'pwd', 'arguments': '{}'}}]}
        suffix = '\nThe closing tag is </｜ DSML ｜  calls >. <tf-read id="99" path="example"/>  '
        mixed = {'content': DSML_SPACED_PWD + suffix}
        broken = DSML_SPACED_PWD.replace('invoke   name', 'invoke broken') + suffix
        from src.context import LEDGER_HEADER
        literal = {'content': DSML_SPACED_PWD + LEDGER_HEADER}
        for frames, visible in (([choice(literal), choice(real, 'tool_calls')], LEDGER_HEADER),
                                ([choice(mixed), choice(real, 'tool_calls')], suffix),
                                ([choice(real), choice(mixed, 'tool_calls')], suffix),
                                ([choice(real), choice({'content': broken}, 'tool_calls')], broken)):
            agent, requests, events = self.scripted(Stream(*frames), Stream(choice({'content': 'Done.'}, 'stop')))
            agent.config.provider.model = 'deepseek-flash'
            agent.config.provider.native_tools = ['pwd']
            await agent.run('Show the working directory.')
            self.assertEqual([(r.id, r.tool) for r in agent.context.records], [('provider-1', 'pwd')])
            self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), visible + 'Done.')
            assistant, = [m for m in requests[1]['messages'] if m.get('tool_calls')]
            self.assertEqual(assistant['content'], visible)
        for model, output in [('fixture', text), ('deepseek-flash', '```xml\n' + text + '\n```'),
                              ('deepseek-flash', 'Examples include ' + DSML_SPACED_PWD),
                              ('deepseek-flash', 'The opening marker is <｜DSML｜ calls>.'),
                              ('DeepSeek-V4.1-Flash', '<｜DSML｜ calls> starts the envelope.'),
                              ('vendor/DeepSeek-V4.1-Flash', 'Wire format:\n<｜DSML｜ calls> starts the envelope.\nDone.')]:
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

    async def test_partial_observation_prefix_stays_before_later_tools(self):
        write = '<tf-write id="1" path="result.txt">saved</tf-write>'
        for first in (Stream(choice({'content': '当前'}), choice({'reasoning_content': write}, 'stop')),
                      Stream(choice({'content': '当前'}), native_write('tool_calls')),
                      Stream(choice({'content': '当前<tf-read id="1" path="missing"/>完成'}, 'stop'))):
            agent, requests, events = self.scripted(first, Stream(choice({'content': 'Done.'}, 'stop')),
                                                     max_auto_continues=1)
            await agent.run('Report after the operation.')
            self.assertEqual(len(requests), 2)
            self.assertEqual(agent.last_answer, 'Done.')
            self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), '当前Done.')
            kinds = [e['type'] for e in events]
            self.assertLess(kinds.index('text_delta'), kinds.index('tool_started'))

    async def test_interrupted_private_cursor_is_not_part_of_the_next_answer(self):
        partial = '当前 ThinkFlow 起始戳记：218\nrequest:11'
        for reason in ("refusal", "length"):
            with self.subTest(reason=reason):
                a, _, events = self.scripted(Stream(choice({"content": partial}), choice({}, reason)),
                                              Stream(choice({"content": "Done."}, "stop")), max_auto_continues=1)
                await a.run("Continue.")
                self.assertNotIn("起始戳记", "".join(e["text"] for e in events if e["type"] == "text_delta"))
                if reason == "length":
                    self.assertEqual(a.last_answer, "Done.")

    def test_quoted_provider_fragment_is_not_delivered_again(self):
        from src.reply_delivery import ReplyDelivery
        out = []
        reply = ReplyDelivery(out.append)
        reply.append("A", literal=True)
        reply.feed(delta=reply.append("B"))
        reply.flush()
        self.assertEqual("".join(out), "AB")

    async def test_partial_observation_prefix_survives_a_disconnect(self):
        agent, _, events = self.scripted(Stream(choice({'content': '['}), httpx.ReadError('lost')),
                                          Stream(choice({'content': 'link]'}, 'stop')), max_auto_continues=1)
        await agent.run('Write [link].')
        self.assertEqual(agent.last_answer, '[link]')
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'text_delta'), '[link]')

    async def test_last_turn_preserves_failed_verification_at_zero_budget(self):
        agent, _, events = self.scripted(Stream(choice({'content': 'Done.'}, 'stop')))
        agent.config.max_run_turns = 1
        await agent.run('Write both files.', check_completion=lambda: 'Missing the second file.')
        self.assertEqual(agent.stopped_reason, 'incomplete_response')
        self.assertEqual(agent.last_error, 'Missing the second file.')
        self.assertEqual(events[-1]['auto_continues'], 0)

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
