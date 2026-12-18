import asyncio
import sys
import tempfile
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.agent_loop import AgentConfig, AgentLoop
from src.compaction import COMPACTION_HEADER, CompactionConfig, compact_messages
from src.context_budget import estimate_message_tokens, estimate_request_tokens
from src.conversation import ConversationContext
from src.feedback import project_read_results
from src.provider import ProviderConfig


def progress(messages, count=12):
    for index in range(count):
        messages.extend([
            {'role': 'assistant', 'content': f'Completed step {index}: ' + 'output ' * 120},
            {'role': 'user', 'content': f'[Tool observation {index}] ' + 'details ' * 120},
        ])


class PrefixStabilityTests(unittest.IsolatedAsyncioTestCase):
    def test_repeated_compaction_keeps_emitted_summary_and_prefix_bytes(self):
        request = 'Review the transport script and write the report.'
        history = ConversationContext()
        history.record_request(0, request, request)
        messages = [{'role': 'user', 'content': request}]
        progress(messages, 8)
        config = CompactionConfig(max_messages=8, keep_recent_messages=4, max_summary_chars=8000)
        first_messages, first = compact_messages(messages, config, history=history)
        self.assertTrue(first.changed)
        first_summary = first_messages[0]['content']
        self.assertIn(COMPACTION_HEADER, first_summary)
        self.assertEqual(first_messages[1], {'role': 'user', 'content': request})
        prefix_after_first = [dict(message) for message in first_messages[:2]]
        self.assertEqual(history.summary_blocks, [first_summary])

        progress(first_messages, 2)
        second_messages, second = compact_messages(first_messages, config, force=True, history=history)
        self.assertTrue(second.changed)
        self.assertEqual(second_messages[0]['content'], first_summary)
        self.assertEqual(second_messages[:2], prefix_after_first)
        self.assertEqual(history.summary_blocks[0], first_summary)
        self.assertEqual(len(history.summary_blocks), 2)
        self.assertIn(COMPACTION_HEADER, history.summary_blocks[1])
        self.assertNotEqual(history.summary_blocks[1], first_summary)

    def test_summary_blocks_merge_only_under_size_pressure(self):
        history = ConversationContext()
        history.record_request(0, 'req', 'req')
        history.summary_entries = [f'{index}. role=user | content=' + '条' * 80
                                   for index in range(1, 201)]
        history.compacted_messages = 200
        block = lambda name: (COMPACTION_HEADER + f'\n{name}\n' + '旧' * 45000
                              + '\n[END COMPACTED CONTEXT]')
        block1, block2 = block('B1'), block('B2')
        history.summary_blocks = [block1, block2]
        history.summary = block1
        messages = [
            {'role': 'user', 'content': block1},
            {'role': 'user', 'content': block2},
            {'role': 'assistant', 'content': '中' * 8500},
            {'role': 'user', 'content': '果' * 12000},
        ]
        config = CompactionConfig(max_input_tokens=100_000, max_summary_chars=16_000,
                                  max_chars=0, max_messages=0, keep_recent_messages=30)
        costs = [estimate_message_tokens(message) for message in messages]
        request_size = (sum(costs), costs)
        self.assertGreater(request_size[0], config.max_input_tokens)

        compacted, stats = compact_messages(messages, config, history=history,
                                            request_size=request_size)
        self.assertTrue(stats.changed)
        self.assertEqual(len(history.summary_blocks), 1)
        self.assertLessEqual(estimate_request_tokens({'messages': compacted}),
                             config.max_input_tokens)
        self.assertLessEqual(len(history.summary_blocks[0]), config.max_summary_chars)
        self.assertIn('Omitted older compacted entries', compacted[0]['content'])
        self.assertEqual(len(history.summary_entries), 200)

        # Without pressure the existing blocks stay byte-identical.
        relaxed = CompactionConfig(max_input_tokens=500_000, max_summary_chars=16_000,
                                   max_chars=0, max_messages=0, keep_recent_messages=30)
        calm_history = ConversationContext.from_dict(history.to_dict())
        calm_history.summary_blocks = [block1, block2]
        unchanged, calm_stats = compact_messages(messages, relaxed, history=calm_history,
                                                 request_size=request_size)
        self.assertFalse(calm_stats.changed)
        self.assertEqual(unchanged, messages)
        self.assertEqual(calm_history.summary_blocks, [block1, block2])

        # Explicit force compaction also resolves the over-limit state.
        forced_history = ConversationContext.from_dict(history.to_dict())
        forced_history.summary_blocks = [block1, block2]
        forced, forced_stats = compact_messages(messages, config, force=True,
                                                history=forced_history, request_size=request_size)
        self.assertTrue(forced_stats.changed)
        self.assertEqual(len(forced_history.summary_blocks), 1)
        self.assertLessEqual(estimate_request_tokens({'messages': forced}),
                             config.max_input_tokens)

    async def test_second_compaction_keeps_provider_request_prefix_bytes(self):
        with tempfile.TemporaryDirectory(prefix='thinkflow-prefix-') as root:
            config = CompactionConfig(max_messages=8, keep_recent_messages=4, max_summary_chars=8000)
            agent = AgentLoop(AgentConfig(
                cwd=root,
                provider=ProviderConfig(base_url='https://example.invalid', model='fixture'),
                compaction=config,
            ))
            try:
                request = 'Review the transport script.'
                agent.conversation.record_request(0, request, request)
                agent.messages = [{'role': 'user', 'content': request}]
                progress(agent.messages, 8)
                self.assertTrue(agent.compact(force=False).changed)
                first_body = agent.build_request_body('')['messages']
                first_summary = first_body[0]['content']
                prefix = [dict(message) for message in first_body[:2]]
                progress(agent.messages, 2)
                self.assertTrue(agent.compact(force=True).changed)
                second_body = agent.build_request_body('')['messages']
                self.assertEqual(second_body[0]['content'], first_summary)
                self.assertEqual(second_body[:2], prefix)
            finally:
                await agent.close()

    def test_default_config_long_run_bounds_summary_blocks_and_entries(self):
        history = ConversationContext()
        history.record_request(0, 'Main task', 'Main task')
        messages = [{'role': 'user', 'content': 'Main task'}]
        config = CompactionConfig()
        first_block = None
        merges = 0
        for step in range(80):
            for index in range(20):
                messages.append({'role': 'assistant', 'content': f'step {step}-{index} ' + 'x' * 150})
                messages.append({'role': 'user', 'content': f'obs {step}-{index} ' + 'y' * 150})
            before_blocks = len(history.summary_blocks)
            compacted, stats = compact_messages(messages, config, history=history)
            if stats.changed:
                messages = compacted
            self.assertLessEqual(len(messages), config.max_messages)
            self.assertLessEqual(len(history.summary_blocks), 4)
            self.assertLessEqual(len(history.summary_entries), 1000)
            if history.summary_blocks:
                if first_block is None:
                    first_block = history.summary_blocks[0]
                elif len(history.summary_blocks) < before_blocks:
                    merges += 1
                    first_block = history.summary_blocks[0]
                else:
                    self.assertEqual(history.summary_blocks[0], first_block)
            positions = [key for key, ref in history.request_positions.items() if ref == 'request:1']
            self.assertTrue(positions)
            self.assertTrue(messages[positions[0]]['content'].startswith('Main task'))
            self.assertIn('Main task', history.recall('request:1', 0, 100))
        self.assertGreater(merges, 0)
        # Force compaction also resolves over-limit state and respects the caps.
        for index in range(80):
            messages.append({'role': 'assistant', 'content': f'extra {index} ' + 'z' * 150})
        forced, forced_stats = compact_messages(messages, config, force=True, history=history)
        self.assertTrue(forced_stats.changed)
        self.assertLessEqual(len(forced), config.max_messages)
        self.assertLessEqual(len(history.summary_blocks), 4)
        self.assertLessEqual(len(history.summary_entries), 1000)

    def test_summary_entry_compaction_keeps_range_and_receipt_references(self):
        history = ConversationContext()
        history.record_request(1, 'Main', 'Main')
        history.summary_entries = [
            f'{index}. role=user | content=entry {index} | full output: receipt:{index}:stdout (10 chars; use recall)'
            for index in range(1, 1001)
        ]
        history.compacted_messages = 1000
        history.summary_blocks = ['old block']
        messages = [{'role': 'user', 'content': 'old block'}, {'role': 'user', 'content': 'Main'}]
        messages += [{'role': 'assistant', 'content': f'x {index} ' + 'z' * 200} for index in range(40)]
        authority = {f'receipt:{index}:stdout': 10 for index in (1, 100, 200)}
        compacted, stats = compact_messages(messages, CompactionConfig(max_messages=10, keep_recent_messages=4),
                                            force=True, history=history, authoritative_outputs=authority)
        self.assertTrue(stats.changed)
        self.assertLessEqual(len(history.summary_entries), 1000)
        merged = history.summary_entries[0]
        self.assertIn('1-200. role=merged', merged)
        self.assertEqual(merged.rpartition(' | refs=')[2].split(', '), list(authority))
        self.assertTrue(any(COMPACTION_HEADER in m['content'] for m in compacted if isinstance(m.get('content'), str)))
        positions = [key for key, ref in history.request_positions.items() if ref == 'request:1']
        self.assertTrue(positions)
        self.assertEqual(compacted[positions[0]]['content'], 'Main')

    def test_default_thresholds_keep_current_character_scope(self):
        config = CompactionConfig()
        self.assertEqual((config.max_chars, config.max_input_tokens), (200_000, 0))
        history = ConversationContext()
        # Token pressure is off by default; a 55k-token request under the char cap stays intact.
        messages = [{'role': 'assistant', 'content': 'x' * 20_000} for _ in range(8)]
        unchanged, stats = compact_messages(messages, config, history=history,
                                            request_size=(55_000, [5_000] * len(messages)))
        self.assertFalse(stats.changed)
        self.assertEqual(unchanged, messages)
        # Exceeding the current 200k-char default compacts the history.
        bigger = [{'role': 'assistant', 'content': 'x' * 20_000} for _ in range(11)]
        compacted, bigger_stats = compact_messages(bigger, config, history=ConversationContext())
        self.assertTrue(bigger_stats.changed)
        self.assertEqual(compacted[0]['role'], 'user')

    def test_read_projection_after_compaction_is_explicit_not_silent(self):
        payload = ''.join(f'line-{index:04d}: complete content\n' for index in range(400))
        header = '[THINKFLOW RECEIPT id="{identifier}" tool="read" status="success"]\n'
        def call(identifier):
            return {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': identifier, 'type': 'function',
                 'function': {'name': 'read', 'arguments': '{}'}}]}
        messages = [
            call('read-1'),
            {'role': 'tool', 'tool_call_id': 'read-1', 'content': header.format(identifier='read-1') + payload},
            call('read-2'),
            {'role': 'tool', 'tool_call_id': 'read-2', 'content': header.format(identifier='read-2') + payload},
        ]
        complete = {'read-1': len(payload), 'read-2': len(payload)}
        before = project_read_results(messages, complete)
        self.assertIn('Exact same complete content as read result read-1', before[-1]['content'])
        self.assertNotIn(payload, before[-1]['content'])
        compacted, stats = compact_messages(
            messages, CompactionConfig(keep_recent_messages=2, max_item_chars=200,
                                       max_summary_chars=8000),
            force=True, history=ConversationContext(),
        )
        self.assertTrue(stats.changed)
        self.assertTrue(any(COMPACTION_HEADER in m['content'] for m in compacted if isinstance(m.get('content'), str)))
        after = project_read_results(compacted, complete)
        self.assertIn(payload, after[-1]['content'])
        self.assertNotIn('Exact same complete content', after[-1]['content'])
        self.assertIn('[THINKFLOW NOTE]', after[-1]['content'])
        self.assertIn('compacted away', after[-1]['content'])
        self.assertIn('retained here', after[-1]['content'])
        # A standalone complete read with no missing source keeps the original contract.
        standalone = messages[-1]
        self.assertEqual(project_read_results([standalone], {'read-2': len(payload)}), [standalone])


if __name__ == '__main__':
    unittest.main()
