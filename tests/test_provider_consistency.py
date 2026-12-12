"""Compare provider entry points against the same offline wire fixtures."""
import asyncio
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent_loop import AgentConfig, AgentLoop
from src.provider import AnthropicProvider, OpenAIProvider, ProviderConfig
from src.provider_diagnostics import probe
from src.streaming import EventType, OpenAISSEProcessor, SSEStreamProcessor, process_sse
from src.usage_tracker import TurnUsage
from test_anthropic_roundtrip import block_events, finish
from test_stream_completion_regression import Stream, choice


class ProviderConsistencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_request_paths_match_for_agent_adapter_and_desktop_probe(self):
        paths = []
        client = httpx.AsyncClient

        def receive(request):
            paths.append(request.url.raw_path.decode())
            return httpx.Response(200, json={'choices': [{}], 'content': [{}]})

        def offline(**options):
            return client(**options, transport=httpx.MockTransport(receive))

        for protocol, adapter, suffix in [('openai', OpenAIProvider, '/chat/completions'),
                                          ('anthropic', AnthropicProvider, '/messages')]:
            for prefix, override, expected in [('/proxy', '', '/proxy/v1' + suffix),
                                               ('/proxy/v1/', '', '/proxy/v1' + suffix),
                                               ('/v1', '/custom?route=a', '/v1/custom?route=a')]:
                with self.subTest(protocol=protocol, prefix=prefix), patch.object(httpx, 'AsyncClient', offline):
                    paths.clear()
                    base = 'https://fixture.invalid' + prefix
                    config = ProviderConfig(format=protocol, base_url=base, api_path=override,
                                            model='fixture', max_tokens=1024)
                    agent = AgentLoop(AgentConfig(provider=config), event_sink=lambda event: None)
                    provider = adapter(config)
                    try:
                        response = await agent._send_stream_request(agent.get_request_path(), agent.build_request_body(''))
                        await response.aclose()
                        response = await provider.stream_create([], '')
                        await response.aclose()
                        await probe({'provider': protocol, 'base_url': base, 'api_path': override, 'model': 'fixture'})
                    finally:
                        await provider.close()
                        await agent.close()
                    self.assertEqual(paths, [expected] * 3)

    async def test_openai_interleaved_arguments_and_usage_after_finish(self):
        stream = Stream(
            choice({'reasoning_content': 'plan', 'content': 'start'}),
            choice({'tool_calls': [
                {'index': 2, 'id': 'alpha', 'function': {'name': 'read', 'arguments': '{"pa'}},
                {'index': 1, 'id': 'beta', 'function': {'name': 'pwd', 'arguments': '{}'}}]}),
            choice({'tool_calls': [{'index': 2, 'function': {'arguments': 'th":"a"}'}}]}, 'tool_calls'),
            {'choices': [], 'usage': {'prompt_tokens': 17, 'completion_tokens': 9}},
            '[DONE]')
        usage = TurnUsage(turn=1)
        events = [e async for e in OpenAISSEProcessor().process_stream(httpx.Response(200, stream=stream),
                                                                      turn_usage=usage)]
        self.assertEqual([e.type for e in events], [
            EventType.THINKING_DELTA, EventType.TEXT_DELTA, EventType.TOOL_USE_START,
            EventType.TOOL_USE_DELTA, EventType.TOOL_USE_START, EventType.TOOL_USE_DELTA,
            EventType.TOOL_USE_DELTA, EventType.MESSAGE_STOP])
        self.assertEqual([(e.tool_index, e.tool_id, e.tool_input) for e in events if e.type == EventType.TOOL_USE_DELTA],
                         [(2, 'alpha', '{"pa'), (1, 'beta', '{}'), (2, '', 'th":"a"}')])
        self.assertEqual(events[-1].finish_reason, 'tool_calls')
        self.assertEqual(usage.total_tokens, 26)
        self.assertTrue(usage.usage_reported and stream.closed)

    async def test_anthropic_signature_and_indexed_input_survive_closed_blocks(self):
        processor = SSEStreamProcessor()
        frames = [{'type': 'message_start', 'message': {'usage': {
            'input_tokens': 3, 'cache_read_input_tokens': 4, 'cache_creation_input_tokens': 1}}}]
        frames += block_events(0, {'type': 'thinking', 'thinking': ''}, [
            {'type': 'thinking_delta', 'thinking': 'part'},
            {'type': 'signature_delta', 'signature': 'a'}, {'type': 'signature_delta', 'signature': 'b'}])
        frames += block_events(1, {'type': 'redacted_thinking', 'data': 'opaque'})
        frames += block_events(2, {'type': 'text', 'text': 'first'})
        frames += block_events(3, {'type': 'tool_use', 'id': 'r', 'name': 'read', 'input': {}}, [
            {'type': 'input_json_delta', 'partial_json': '{"pa'},
            {'type': 'input_json_delta', 'partial_json': 'th":"a"}'}])
        frames += finish('tool_use')
        blocks, usage = [], TurnUsage(turn=1)
        stream = Stream(*frames)
        events = [e async for e in processor.process_stream(httpx.Response(200, stream=stream),
                                                            content_blocks=blocks, turn_usage=usage)]
        self.assertEqual(blocks, [
            {'type': 'thinking', 'thinking': 'part', 'signature': 'ab'},
            {'type': 'redacted_thinking', 'data': 'opaque'}, {'type': 'text', 'text': 'first'},
            {'type': 'tool_use', 'id': 'r', 'name': 'read', 'input': {'path': 'a'}}])
        self.assertEqual(events[1].text, 'first')
        self.assertEqual([e.tool_index for e in events if e.type == EventType.TOOL_USE_DELTA], [3, 3])
        self.assertEqual(events[-1].finish_reason, 'tool_use')
        self.assertEqual((usage.prompt_tokens, usage.completion_tokens), (8, 42))
        self.assertTrue(usage.usage_reported and stream.closed)
        self.assertEqual(json.loads(processor._parse_event('message_delta', frames[-2]).raw), frames[-2])

    async def test_missing_finish_invalid_data_and_provider_error_are_terminal(self):
        for frames, error in [([choice({'content': 'partial'})], 'incomplete'),
                              (['{bad', '[DONE]'], 'JSON decode'),
                              ([{'error': {'message': 'provider failed'}}, '[DONE]'], 'provider failed')]:
            with self.subTest(error=error):
                stream = Stream(*frames)
                events = [e async for e in process_sse(httpx.Response(200, stream=stream))]
                self.assertEqual(events[-1].type, EventType.ERROR)
                self.assertIn(error, events[-1].error)
                self.assertTrue(stream.closed)

    async def test_only_disconnect_after_finish_retains_completion(self):
        before = Stream(httpx.ReadError('interrupted'))
        with self.assertRaises(httpx.ReadError):
            await anext(process_sse(httpx.Response(200, stream=before)))
        after = Stream(choice({}, 'length'), httpx.ReadError('lost trailer'))
        events = [e async for e in process_sse(httpx.Response(200, stream=after))]
        self.assertEqual([(e.type, e.finish_reason) for e in events], [(EventType.MESSAGE_STOP, 'length')])
        self.assertTrue(before.closed and after.closed)

    async def test_cancelled_stream_releases_response_and_drops_unfinished_block(self):
        waiting = asyncio.Event()
        stream = Stream(*block_events(0, {'type': 'text', 'text': 'closed'}),
                        *block_events(1, {'type': 'thinking', 'thinking': 'unfinished'}, closed=False), waiting)
        blocks = []
        events = SSEStreamProcessor().process_stream(httpx.Response(200, stream=stream), content_blocks=blocks)
        self.assertEqual((await anext(events)).text, 'closed')
        pending = asyncio.create_task(anext(events))
        await asyncio.wait_for(waiting.wait(), 2)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual(blocks, [{'type': 'text', 'text': 'closed'}])
        self.assertTrue(stream.closed)
