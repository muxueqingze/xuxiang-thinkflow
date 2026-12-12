"""Offline session migration, source-aware replay and bounded history excerpts."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from src.agent_loop import AgentConfig, AgentLoop
from src.compaction import CompactionConfig, compact_messages, estimate_message_chars
from src.conversation import ConversationContext
from src.message_projection import OPENAI_REASONING_SOURCE, project_messages, project_reasoning
from src.provider import ProviderConfig
from test_stream_completion_regression import Stream, choice
from test_stream_state import Wire


class ProjectionContinuityTests(unittest.TestCase):
    def test_unknown_reasoning_is_not_a_visible_turn_or_a_source(self):
        messages = [
            {'role': 'assistant', 'content': '', 'reasoning_content': 'legacy'},
            {'role': 'assistant', 'content': 'manual', 'reasoning_content': 'unattributed'},
            {'role': 'assistant', 'content': '', 'reasoning_content': 'known', OPENAI_REASONING_SOURCE: 'a'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'r', 'type': 'function',
                'function': {'name': 'read', 'arguments': '{"path":"a"}'}}],
                'reasoning_content': 'hidden', OPENAI_REASONING_SOURCE: 'b'},
            {'role': 'tool', 'tool_call_id': 'r', 'content': 'response'},
        ]
        old = copy.deepcopy(messages)
        for source in (None, 'a', 'c'):
            view = project_reasoning(messages, source)
            self.assertEqual(len(view), len(messages))
            wire = project_messages(view, 'openai')
            self.assertEqual(wire[0], {'role': 'assistant', 'content': 'manual'})
            self.assertEqual([m['reasoning_content'] for m in wire if 'reasoning_content' in m],
                             ['known'] if source == 'a' else [])
            self.assertEqual(wire[-2]['tool_calls'][0]['id'], wire[-1]['tool_call_id'])
            self.assertNotIn(OPENAI_REASONING_SOURCE, str(wire))
        self.assertEqual(messages, old)

    def test_repeated_compaction_retains_literal_instructions_and_middle_failure(self):
        history = ConversationContext()
        instruction = 'Replace [a  b] with [a b].\nif ok:\n    preserve_indent()'
        frozen = instruction + '\nATTACHMENT_ONLY'
        history.record_request(0, instruction, frozen, attachment_paths=['example.py'])
        messages = [
            {'role': 'user', 'content': frozen},
            {'role': 'assistant', 'content': [
                {'type': 'thinking', 'thinking': 'PRIVATE', 'signature': 'signed'},
                *({'type': 'tool_use', 'id': name, 'name': 'read', 'input': {'path': name}}
                  for name in ('left', 'middle', 'right'))]},
            {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': 'left', 'content': 'L' * 5000},
                {'type': 'tool_result', 'tool_use_id': 'middle', 'is_error': True,
                 'content': 'Missing file [a  b]'},
                {'type': 'tool_result', 'tool_use_id': 'right', 'content': 'R' * 5000}]},
        ]
        cfg = CompactionConfig(keep_recent_messages=2, max_summary_chars=2400)
        for i in range(3):
            text = f'Continue {i}'
            history.record_request(len(messages), text, text)
            messages.extend([{'role': 'user', 'content': text}, {'role': 'assistant', 'content': 'Done'}])
            messages, _ = compact_messages(messages, cfg, force=True, history=history)
            history = ConversationContext.from_dict(json.loads(json.dumps(history.to_dict())))
            self.assertLessEqual(len(history.summary), cfg.max_summary_chars)
            self.assertIn(instruction, history.summary)
            self.assertIn('Missing file [a  b]', history.summary)
            self.assertIn('"is_error":true', history.summary)
            self.assertIn('"tool_use_id":"middle"', history.summary)
            self.assertNotIn('ATTACHMENT_ONLY', history.summary)
            self.assertNotIn('PRIVATE', history.summary)
            self.assertEqual(history.original_text('request:1:input'), frozen)

    def test_crowded_native_batch_retains_call_ids_and_failure_status(self):
        messages = [
            {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': f'r{i}', 'name': 'read', 'input': {'path': f'file{i}'}}
                for i in range(24)]},
            {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': f'r{i}', 'is_error': i == 12,
                 'content': 'missing file' if i == 12 else 'N' * 5000} for i in range(24)]},
            {'role': 'user', 'content': 'Continue.'},
        ]
        compacted, stats = compact_messages(messages, CompactionConfig(keep_recent_messages=1), force=True)
        self.assertEqual(stats.after_chars, estimate_message_chars(compacted))
        summary = compacted[0]['content']
        self.assertIn('read:r12', summary)
        self.assertIn('error r12: missing file', summary)
        self.assertIn('result r23:', summary)


class ProviderContinuityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tf-projection-')))

    async def provider(self, host, *replies, model='fixture'):
        requests = []

        def receive(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, stream=replies[len(requests)-1])

        config = ProviderConfig(base_url=f'https://{host}.invalid', model=model, enable_native_tools=True,
                                max_tokens=4096)
        a = AgentLoop(AgentConfig(cwd=str(self.root), provider=config, max_retries=0), event_sink=lambda _: None)
        self.addAsyncCleanup(a.close)
        await a.client.aclose()
        a.client = httpx.AsyncClient(base_url=config.base_url, transport=httpx.MockTransport(receive))
        return a, requests

    async def test_model_or_endpoint_switch_keeps_native_results_without_private_reasoning(self):
        (self.root / 'sample').write_bytes(b'READ_CONTENT')
        read = {'index': 0, 'id': 'r1', 'function': {'name': 'read', 'arguments': '{"path":"sample"}'}}
        a, requests = await self.provider('first',
            Stream(choice({'reasoning_content': 'PRIVATE_ANSWER', 'content': 'Visible.'}, 'stop'), '[DONE]'),
            Stream(choice({'reasoning_content': 'PRIVATE_TOOL', 'tool_calls': [read]}, 'tool_calls'), '[DONE]'),
            Wire(['Checked.']))
        await a.run('Reply.')
        await a.run('Check sample.')
        self.assertEqual(a.stopped_reason, 'completed')
        self.assertEqual(len(requests), 3)
        self.assertIn('PRIVATE_ANSWER', str(requests[2]))
        self.assertIn('PRIVATE_TOOL', str(requests[2]))
        self.assertNotIn(OPENAI_REASONING_SOURCE, str(requests[2]))
        snapshot = json.loads(json.dumps(a.to_snapshot()))
        b, _ = await self.provider('second')
        b.load_snapshot(snapshot)
        for instance, model, protocol in ((b, 'fixture', 'openai'), (a, 'changed', 'openai'),
                                           (b, 'fixture', 'anthropic')):
            instance.config.provider.model = model
            instance.config.provider.format = protocol
            sent = json.dumps(instance.build_request_body('')['messages'])
            for marker in ('Visible.', 'Checked.', 'READ_CONTENT', 'r1'):
                self.assertIn(marker, sent)
            self.assertNotIn('PRIVATE_', sent)
            self.assertNotIn(OPENAI_REASONING_SOURCE, sent)
        a.config.provider.model = 'fixture'
        self.assertIn('PRIVATE_TOOL', str(a.build_request_body('')))
        self.assertEqual(b.messages, snapshot['messages'])

    async def test_new_endpoint_gets_only_the_materialized_write_not_the_old_reasoning(self):
        data = 'UNIQUE' + 'q' * 5000
        reasoning = f'PRIVATE_NOTE\n<tf-write id="1" path="saved">{data}</tf-write>'
        a, _ = await self.provider('first', Stream(choice(
            {'reasoning_content': reasoning, 'content': 'Done.'}, 'stop'), '[DONE]'), model='deepseek-flash')
        await a.run('Save it.')
        self.assertEqual((self.root / 'saved').read_text(), data)
        b, requests = await self.provider('second', Wire(['OK.']), model='deepseek-flash')
        b.load_snapshot(a.to_snapshot())
        await b.run('Continue.')
        sent = json.dumps(requests[0]['messages'])
        self.assertNotIn('PRIVATE_NOTE', sent)
        self.assertEqual(sent.count(data), 1)
        self.assertIn('Done.', sent)

    async def test_large_action_without_prose_cannot_create_an_empty_foreign_assistant(self):
        data = 'q' * 5000
        a, _ = await self.provider('first', Wire([f'<tf-write id="1" path="a">{data}</tf-write>']))
        await a.run('Save.')
        self.assertEqual(a.context.records[0].status, 'success')
        self.assertEqual(a.messages[-1]['content'], '')
        b, requests = await self.provider('second', Wire(['Done.'], 'anthropic'))
        b.config.provider.format = 'anthropic'
        b.load_snapshot(a.to_snapshot())
        await b.run('Continue.')
        sent = requests[0]['messages']
        self.assertNotIn({'role': 'assistant', 'content': ''}, sent)
        self.assertEqual(str(sent).count(data), 1)
