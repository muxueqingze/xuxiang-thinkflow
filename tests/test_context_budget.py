"""Provider input estimates and deterministic history retention."""

import sys
import json
import tempfile
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.compaction import COMPACTION_HEADER, CompactionConfig, compact_messages, estimate_message_chars
from src.context_budget import estimate_message_tokens, estimate_request_tokens
from src.conversation import ConversationContext
from src.agent_loop import AgentConfig, AgentLoop
from src.provider import ProviderConfig
from src.usage_tracker import TurnUsage
from tests.stream_fixtures import text_stream


class ContextBudgetTests(unittest.TestCase):
    def test_estimate_counts_serialized_input_fields_and_ignores_generation_options(self):
        body = {
            'model': 'x' * 1000,
            'messages': [{'role': 'user', 'content': '中文'}],
            'system': '规则',
            'tools': [{'name': '读取'}],
            'max_tokens': 20_000,
            'stream': True,
        }
        encoded = '{"messages":[{"role":"user","content":"中文"}],"system":"规则","tools":[{"name":"读取"}]}'
        # Six CJK characters (中文/规则/读取) count 1 token each; the rest is UTF-8 bytes/4.
        expected = 6 + ((len(encoded.encode('utf-8')) - 6 * 3) + 3) // 4
        self.assertEqual(estimate_request_tokens(body), expected)

    def test_cjk_aware_estimate_is_conservative_and_ascii_stays_close(self):
        cjk_text = '设置上下文阈值测试' * 5000
        cjk_estimate = estimate_request_tokens({'messages': [{'role': 'user', 'content': cjk_text}]})
        self.assertGreaterEqual(cjk_estimate, len(cjk_text))
        mixed = 'カタカナ 한국어 汉字'
        self.assertGreaterEqual(estimate_request_tokens({'messages': [{'role': 'user', 'content': mixed}]}),
                                len(mixed))

        ascii_text = 'abcdefgh' * 10000
        body = {'messages': [{'role': 'user', 'content': ascii_text}]}
        serialized = json.dumps({'messages': [{'role': 'user', 'content': ascii_text}]},
                                ensure_ascii=False, separators=(',', ':'))
        old_estimate = (len(serialized.encode('utf-8')) + 3) // 4
        new_estimate = estimate_request_tokens(body)
        self.assertEqual(new_estimate, old_estimate)
        self.assertLessEqual(abs(new_estimate - old_estimate), old_estimate * 0.05)

    def test_fast_cjk_estimate_matches_character_loop_on_mixed_samples(self):
        import random
        from src.context_budget import _CJK_RANGES

        def reference(value):
            serialized = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
            cjk_chars = 0
            other_bytes = 0
            for character in serialized:
                code = ord(character)
                if any(low <= code <= high for low, high in _CJK_RANGES):
                    cjk_chars += 1
                else:
                    other_bytes += len(character.encode('utf-8'))
            return cjk_chars + (other_bytes + 3) // 4

        pool = [
            'a', 'Z', '0', ' ', '\n', '"', '\\', '{', ',', 'é', '，', '…',
            '\u3400', '\u4dbf', '\u4e00', '\u9fff', '\uf900', '\ufaff',
            '\u3040', '\u30ff', '\uac00', '\ud7af', '\U0001f600', '\u2e80',
        ]
        rng = random.Random(20261215)
        for _ in range(2000):
            sample = ''.join(rng.choice(pool) for _ in range(rng.randint(0, 40)))
            body = {'messages': [{'role': 'user', 'content': sample}], 'system': sample[:5]}
            self.assertEqual(estimate_request_tokens(body), reference(body))
        for sample in ('中文abc', 'カタカナ 한국어', '😀汉字', '', 'a"b\\c\nd'):
            message = {'role': 'user', 'content': sample}
            self.assertEqual(estimate_message_tokens(message), reference(message))

    def test_recent_budget_keeps_the_longest_contiguous_suffix(self):
        old = {'role': 'user', 'content': 'old'}
        large = {'role': 'assistant', 'content': 'large ' * 100}
        tail = [
            {'role': 'user', 'content': '短问题'},
            {'role': 'assistant', 'content': '短答复'},
        ]
        config = CompactionConfig.from_config({'compaction': {
            'max_input_tokens': 1000,
            'keep_recent_tokens': sum(map(estimate_message_tokens, tail)),
            'keep_recent_messages': 1,
        }})
        compacted, stats = compact_messages([old, large, *tail], config, force=True)
        self.assertEqual(config.max_input_tokens, 1000)
        self.assertEqual(stats.compacted_messages, 2)
        self.assertEqual(compacted[1:], tail)

        unchanged, stats = compact_messages(tail, config, force=True)
        self.assertFalse(stats.changed)
        self.assertEqual(unchanged, tail)

    def test_simultaneous_limits_reserve_the_actual_summary_once(self):
        # A different provider can omit the old reasoning while the local
        # character budget still counts the complete persisted history.
        history = [{"role": "assistant", "content": str(i), "reasoning_content": "x" * 1000}
                   for i in range(24)]
        sizes = [estimate_message_tokens({"role": "assistant", "content": m["content"]})
                 for m in history]
        request_size = (sum(sizes) + 1200, sizes)

        def retained(cap):
            config = CompactionConfig(max_chars=20000, max_input_tokens=1000, max_summary_chars=cap)
            messages, stats = compact_messages(history, config, request_size=request_size)
            self.assertTrue(stats.changed)
            self.assertLessEqual(stats.summary_chars, 1000)
            return [m['content'] for m in messages[1:]]

        self.assertEqual(retained(16000), retained(1000))

    def test_even_a_small_budget_never_splices_the_entire_body_back_on(self):
        from src.context import ContextManager
        from src.delivery import VerificationResult
        from src.executor import ExecutionResult
        from src.parser import Command

        body = '前' * 5000 + '后' * 5000
        report = VerificationResult(Path('project'), [('build', ExecutionResult(False, 'bash', stderr=body))])
        for cap in (1, 60, 120, 121, 159, 160, 161, 999):
            with self.subTest(cap=cap):
                feedback = report.to_feedback(cap)
                self.assertLessEqual(len(feedback), cap)
                if cap <= 120:
                    continue
                self.assertTrue(feedback.endswith('后'))
                ctx = ContextManager()
                ctx.record(Command('1', 'read', path='story'), ExecutionResult(True, 'read', content=body))
                record = ctx.records[0]
                record.injected = 1
                ctx.compact_history(payload_budget=cap)
                self.assertLessEqual(len(record.stdout), cap)
                kept = record.stdout.count('前') + record.stdout.count('后')
                self.assertIn(f'CLIPPED {len(body) - kept} CHARS', record.stdout)
                self.assertTrue(record.stdout.startswith('前') and record.stdout.endswith('后'))
                first = record.stdout
                ctx.compact_history(payload_budget=cap)
                self.assertEqual(record.stdout, first)

    def test_size_pressure_only_discards_oversized_unpaired_thinking(self):
        config = CompactionConfig(max_chars=2000)
        user = {"role": "user", "content": "resume"}
        for fields in ({"reasoning_content": "x" * 3000, "content": ""},
                       {"content": [{"type": "thinking", "thinking": "x" * 3000}]}):
            tail = {"role": "assistant", **fields}
            compacted, stats = compact_messages([user, tail], config)
            self.assertTrue(stats.changed)
            self.assertEqual(compacted, [user])
            self.assertEqual(stats.after_chars, len('{"content":"resume","role":"user"}'))
        for last in ({"content": "answer", "reasoning_content": "x" * 3000},
                     {"reasoning_content": "short", "content": ""},
                     {"content": [{"type": "thinking", "thinking": "x" * 3000},
                                  {"type": "text", "text": "answer"}]},
                     {"reasoning_content": "x" * 3000, "_thinkflow_actions": ["receipt:9"]}):
            latest = {"role": "assistant", **last}
            self.assertEqual(compact_messages([user, latest], config)[0][-1], latest)

    def test_oversize_final_result_keeps_its_entire_native_tool_batch(self):
        openai = [
            {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'first'}, {'id': 'second'}]},
            {'role': 'tool', 'tool_call_id': 'first', 'content': 'one'},
            {'role': 'tool', 'tool_call_id': 'second', 'content': 'two'},
        ]
        anthropic = [
            {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': 'first'}, {'type': 'tool_use', 'id': 'second'},
            ]},
            {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': 'first', 'content': 'one'},
                {'type': 'tool_result', 'tool_use_id': 'second', 'content': 'two'},
            ]},
        ]
        config = CompactionConfig(keep_recent_tokens=1)
        for batch in (openai, anthropic):
            with self.subTest(batch=batch):
                old = {'role': 'user', 'content': 'history'}
                compacted, stats = compact_messages([old, *batch], config, force=True)
                self.assertEqual(stats.compacted_messages, 1)
                self.assertEqual(compacted[1:], batch)

    def test_message_pressure_folds_old_native_batches_but_keeps_pending_feedback(self):
        user = {"role": "user", "content": "Requested."}
        calls = [{"id": str(i)} for i in range(4)]
        batch = [{"role": "assistant", "content": "", "tool_calls": calls},
                 *({"role": "tool", "tool_call_id": c["id"], "content": "ok"} for c in calls)]
        end = {"role": "assistant", "content": "Done."}
        limits = CompactionConfig(max_messages=6, keep_recent_messages=2)
        for pending in (False, True):
            history = ConversationContext()
            history.record_request(0, user["content"], user["content"])
            if pending:
                history.hold_feedback(len(batch))
            result, _ = compact_messages([user, *batch, end], limits, history=history)
            self.assertEqual(result[-1], end)
            self.assertIn(user, result)
            if pending:
                self.assertEqual(result[-6:-1], batch)
            else:
                self.assertLessEqual(len(result), limits.max_messages)
                self.assertEqual(result[1:], [user, end])
                self.assertFalse(compact_messages(result, limits, history=history)[1].changed)

    def test_retire_standalone_reasoning_before_summarizing_delivered_file_results(self):
        history = ConversationContext()
        history.record_request(0, "Prepare.", "Prepare.")
        history.record_request(4, "Preserve the ending.", "Preserve the ending.", continuation=True)
        history.hold_feedback(6)
        original = [
            {"role": "user", "content": "Prepare."},
            {"role": "user", "content": "first\n" + "x" * 900 + " UNIQUE_MIDDLE " + "y" * 900},
            {"role": "assistant", "content": "", "reasoning_content": "z" * 7000},
            {"role": "user", "content": "[THINKFLOW RESULTS]\nSuccess receipt:13"},
            {"role": "user", "content": "Preserve the ending."},
            {"role": "assistant", "content": "", "reasoning_content": "active" * 100},
            {"role": "user", "content": "[THINKFLOW RESULTS]\nNew receipt:14"},
        ]
        config = CompactionConfig(max_chars=4000, max_summary_chars=500, max_item_chars=150)
        compacted, stats = compact_messages(original, config, history=history)
        self.assertEqual(compacted, original[:2] + original[3:])
        self.assertEqual(len(original[2]["reasoning_content"]), 7000)
        self.assertLess(stats.after_chars, config.max_chars)
        self.assertEqual(history.request_positions, {0: "request:1", 3: "request:2"})
        self.assertEqual(history.pending_feedback_from, 5)
        self.assertEqual(history.active_inputs, {"request:1":"Prepare.", "request:2":"Preserve the ending."})
        self.assertFalse(compact_messages(compacted, config, history=history)[1].changed)
        saved = ConversationContext.from_dict(history.to_dict())
        self.assertEqual(saved.request_positions, history.request_positions)
        self.assertEqual(saved.pending_feedback_from, 5)

    def test_oversize_thinking_with_short_prose_retains_prior_reads_and_visible_reply(self):
        for rejected in (False, True):
            history = ConversationContext()
            history.record_request(0, "Build.", "Build.")
            history.record_request(3, "Continue.", "Continue.", continuation=True)
            messages = [
                {"role": "user", "content": "Build."},
                {"role": "user", "content": "[THINKFLOW RESULTS] receipt:2\n" + "x" * 3200},
                {"role": "assistant", "content": "Checked inputs.", "reasoning_content": "z" * 8000,
                 "_thinkflow_rejected": rejected, "_thinkflow_openai_reasoning_source": "endpoint"},
                {"role": "user", "content": "Continue."},
                {"role": "user", "content": "pending feedback"},
            ]
            history.hold_feedback(4)
            config = CompactionConfig(max_chars=5000)
            result, stats = compact_messages(messages, config, history=history)
            self.assertTrue(stats.changed)
            self.assertEqual(result, [*messages[:2], {**messages[2], "reasoning_content": ""}, *messages[3:]])
            self.assertEqual(len(messages[2]["reasoning_content"]), 8000)
            self.assertEqual(stats.after_chars, estimate_message_chars(result))
            self.assertEqual(history.request_positions, {0: "request:1", 3: "request:2"})
            self.assertEqual(history.pending_feedback_from, 4)
            self.assertFalse(compact_messages(result, config, history=history)[1].changed)

    def test_tool_feedback_survives_short_prose_next_to_the_pressure_boundary(self):
        for pending in (True, False):
            history = ConversationContext()
            messages = [
                {"role": "user", "content": "Build."},
                {"role": "user", "content": "[THINKFLOW RESULTS]\n" + "x" * 3200},
                {"role": "assistant", "content": "Checked.", "reasoning_content": "z" * (4000 if pending else 8000)},
            ]
            if pending:
                messages[-1]["_thinkflow_rejected"] = True
                history.hold_feedback(3)
                messages.append({"role": "user", "content": "Check the new version."})
            view, stats = compact_messages(messages, CompactionConfig(max_chars=5000), history=history)
            self.assertEqual([m["content"] for m in view], [m["content"] for m in messages])
            self.assertEqual(view[2], {**messages[2], "reasoning_content": ""})
            self.assertEqual(history.pending_feedback_from, 3 if pending else None)
            self.assertLess(stats.after_chars, 5000)

    def test_an_old_private_trace_cannot_be_removed_from_a_call_or_a_signed_message(self):
        raw = "z" * 6200
        for paired in ({"role":"assistant", "content":"", "reasoning_content":raw, "_thinkflow_actions":["receipt:2"]},
                       {"role":"assistant", "content":"", "reasoning_content":raw, "tool_calls":[{"id":"n"}]},
                       {"role":"assistant", "content":[{"type":"thinking","thinking":raw,"signature":"proof"}]}):
            last = {"role":"user", "content":"next"}
            view, _ = compact_messages([{"role":"user","content":"older"}, paired, last],
                                       CompactionConfig(max_chars=2500))
            # The original compactor can summarize whole earlier messages, but
            # must never silently splice their remaining fields into the history.
            self.assertTrue(view[0]["content"].startswith(COMPACTION_HEADER))
            self.assertEqual(view[-1], last)

    def test_oversize_trace_before_pending_feedback_keeps_the_actual_specification(self):
        history = ConversationContext()
        history.record_request(0, "Complete the project.", "Complete the project.")
        messages = [
            {"role": "user", "content": "Complete the project."},
            {"role": "user", "content": "SPEC " + "a" * 1600 + " required " + "b" * 1600},
            {"role": "assistant", "reasoning_content": "x" * 14000, "content": ""},
            {"role": "user", "content": "[THINKFLOW RESULTS]\nreceipt:9 has new output"},
        ]
        history.hold_feedback(3)
        view, stats = compact_messages(messages, CompactionConfig(max_chars=6000), history=history)
        self.assertEqual(view, messages[:2] + messages[-1:])
        self.assertEqual(history.pending_feedback_from, 2)
        self.assertEqual(stats.compacted_messages, 1)
        self.assertFalse(history.summary)

    def test_anthropic_summary_keeps_text_and_tools_without_flattening_thinking(self):
        older_entry = '1. role=assistant | content=old prose with clipped signature-like text'
        older_summary = COMPACTION_HEADER + '\n' + older_entry
        reasoning = [
            {'type': 'thinking', 'thinking': 'synthetic-hidden-thinking', 'signature': 'synthetic-hidden-signature'},
            {'type': 'redacted_thinking', 'data': 'synthetic-hidden-redaction'},
        ]
        source = {'role': 'assistant', 'content': [*reasoning,
            {'type': 'text', 'text': 'Visible answer before tool.'},
            {'type': 'tool_use', 'name': 'read', 'id': 'read-older', 'input': {'path': 'older.txt'}},
        ]}
        result = {'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': 'read-older', 'content': 'Visible tool result.'},
        ]}
        tail = [{'role': 'user', 'content': 'Current input.'}, {'role': 'assistant', 'content': 'Current answer.'}]
        messages = [{'role': 'user', 'content': older_summary}, source, result, *tail]
        config = CompactionConfig(max_messages=4, keep_recent_messages=2)

        def compact(force):
            history = ConversationContext(summary=older_summary, summary_entries=[older_entry], compacted_messages=1)
            return compact_messages(messages, config, force=force, history=history)

        for force in (False, True):
            with self.subTest(force=force):
                compacted, stats = compact(force)
                self.assertTrue(stats.changed)
                self.assertEqual(compacted, compact(force)[0])
                # S1: the existing summary message stays byte-identical; newly
                # compacted entries are appended in a new summary block message.
                self.assertEqual(compacted[0]['content'], older_summary)
                self.assertEqual(compacted[2:], tail)
                summary = "\n".join(message['content'] for message in compacted[:2])
                self.assertIn(older_entry, compacted[0]['content'])
                self.assertNotIn('synthetic-hidden-', summary)
                for visible in ('Visible answer before tool.', 'Visible tool result.',
                                '"type":"tool_use"', '"id":"read-older"', '"tool_use_id":"read-older"', 'older.txt'):
                    self.assertIn(visible, compacted[1]['content'])
        self.assertEqual(source['content'][:2], reasoning)

    def test_current_execution_input_is_pinned_and_latest_message_is_kept(self):
        history = ConversationContext()
        original = 'Resolve the issue using the attachment.'
        execution_input = original + '\n\n[Attachment]\n' + '正文' * 1000
        history.record_request(0, original, execution_input)
        tail = {'role': 'assistant', 'content': 'latest ' * 100}
        messages = [{'role': 'user', 'content': execution_input + '\n\n[Observation] output'}, tail]

        compacted, stats = compact_messages(
            messages, CompactionConfig(keep_recent_tokens=1), force=True, history=history,
        )
        self.assertTrue(stats.changed)
        self.assertEqual(compacted[1:], [{'role': 'user', 'content': execution_input}, tail])
        self.assertIn('role=observation | content=[Observation] output', compacted[0]['content'])
        self.assertEqual(history.request_positions, {1: 'request:1'})

    def test_character_pressure_makes_room_between_compactions(self):
        history = ConversationContext()
        # S1 raised the default threshold; keep the legacy 200k threshold here to test pressure behavior.
        config = CompactionConfig(max_chars=200_000)
        messages = []
        boundaries = []
        for i in range(49):
            messages.append({'role': 'assistant', 'content': str(i) + 'x' * 9000})
            messages, stats = compact_messages(messages, config, history=history)
            if stats.changed:
                self.assertLessEqual(stats.after_chars, config.max_chars * 3 // 4)
                boundaries.append(i)
        self.assertGreaterEqual(len(boundaries), 2)
        self.assertTrue(all(b - a >= 5 for a, b in zip(boundaries, boundaries[1:])))

    def test_oversized_active_request_and_steering_leave_a_rolling_window(self):
        history = ConversationContext()
        active = ['attachment with exact contents ' * 12000, 'retain the revised constraint']
        history.record_request(0, active[0], active[0])
        history.record_request(1, active[1], active[1], continuation=True)
        messages = [{'role': 'user', 'content': text} for text in active]
        messages += [{'role': 'assistant', 'content': 'x' * 1000} for _ in range(100)]
        config = CompactionConfig(max_messages=0, max_chars=8000)
        messages, first = compact_messages(messages, config, history=history)
        self.assertTrue(first.changed)
        self.assertGreater(first.after_chars, config.max_chars)
        for _ in range(10):
            messages.append({'role': 'assistant', 'content': 'small update'})
            messages, stats = compact_messages(messages, config, history=history)
            self.assertFalse(stats.changed)
        for text in active:
            self.assertEqual(sum(m['content'] == text for m in messages), 1)

    def test_count_limit_includes_summary_and_disabled_compaction_is_respected(self):
        config = CompactionConfig.from_config({'compaction': {
            'max_messages': 2, 'keep_recent_messages': 2,
        }})
        self.assertEqual((config.max_input_tokens, config.keep_recent_tokens), (0, 0))
        messages = [{'role': 'user', 'content': str(index)} for index in range(4)]
        compacted, stats = compact_messages(messages, config)
        self.assertEqual(stats.compacted_messages, 3)
        self.assertEqual(compacted[1:], messages[-1:])
        self.assertLessEqual(len(compacted), config.max_messages)

        config.enabled = False
        config.max_input_tokens = config.keep_recent_tokens = 1
        unchanged, stats = compact_messages(messages, config)
        self.assertFalse(stats.changed)
        self.assertEqual(unchanged, messages)


class RequestBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='thinkflow-request-budget-')
        self.root = Path(self.temp.name)
        self.events = []
        self.agent = AgentLoop(AgentConfig(cwd=str(self.root),
            provider=ProviderConfig(base_url='https://example.test', model='fixture', api_key=''),
            compaction=CompactionConfig(max_chars=0, max_messages=0, max_summary_chars=500,
                max_item_chars=100, max_input_tokens=2000, keep_recent_tokens=500)),
            event_sink=self.events.append)
        self.requests = []
        def receive(request):
            self.requests.append(json.loads(request.content))
            return httpx.Response(200, stream=text_stream('Completed.'))
        await self.agent.client.aclose()
        self.agent.client = httpx.AsyncClient(base_url='https://example.test', transport=httpx.MockTransport(receive))

    async def asyncTearDown(self):
        await self.agent.close()
        self.temp.cleanup()
        self.assertFalse(self.root.exists())

    async def test_current_request_size_total_matches_projected_message_costs(self):
        hidden = '隐' * 4000
        self.agent.messages = [
            {'role': 'assistant', 'content': [
                {'type': 'thinking', 'thinking': hidden, 'signature': 'signed'},
                {'type': 'text', 'text': 'visible answer'}]},
            {'role': 'user', 'content': 'next question'},
        ]
        total, costs = self.agent._current_request_size()
        self.assertEqual(total, sum(costs))
        self.assertLess(total, 500)
        self.assertLess(costs[0], 200)

    async def test_budget_uses_final_request_and_keeps_current_input_without_an_extra_call(self):
        self.agent.messages = [{'role': 'assistant', 'content': 'older detail ' * 4000},
                               {'role': 'user', 'content': 'previous phase complete'}]
        current = 'Current complete requirement 中文: preserve this exact instruction.'
        await self.agent.run(current)
        self.assertEqual(len(self.requests), 1)
        self.assertGreater(self.agent.compaction_count, 0)
        self.assertIn(current, json.dumps(self.requests[0], ensure_ascii=False))
        events = [event for event in self.events if event['type'] == 'context_budget']
        self.assertEqual(len(events), 1)
        self.assertLessEqual(events[0]['after_tokens_estimate'], events[0]['before_tokens_estimate'])
        self.assertEqual(events[0]['after_tokens_estimate'], estimate_request_tokens(self.requests[0]))
        self.assertEqual(self.agent.last_input_tokens_estimate, estimate_request_tokens(self.requests[0]))

    async def test_frame_changed_by_budget_observer_is_visible_only_after_the_sent_prefix(self):
        def update_plan(event):
            if event['type'] == 'context_budget':
                self.agent.task_plan['context'] = {'summary': 'Late revision'}

        self.agent.events.observers.append(update_plan)
        self.agent.messages = [{'role': 'assistant', 'content': 'older detail ' * 4000}]
        await self.agent.run('Deliver the report.')
        sent = self.requests[0]['messages']
        self.assertNotIn('Late revision', json.dumps(sent))
        next_view = self.agent.build_request_body(self.agent.build_system_prompt())['messages']
        self.assertEqual(next_view[:len(sent)], sent)
        self.assertIn('Late revision', json.dumps(next_view[len(sent):]))

    async def test_projected_read_and_old_usage_do_not_trigger_an_unneeded_compaction(self):
        original = 'retained source\n' * 1800
        await self.agent._handle_traditional_tools([
            {'id': 'write', 'name': 'write', 'input': json.dumps({'path': 'data.txt', 'content': original})},
            {'id': 'read', 'name': 'read', 'input': json.dumps({'path': 'data.txt'})},
        ])
        original_read = self.agent.messages[-1]['content']
        projected = self.agent.build_request_body(self.agent.build_system_prompt())
        self.agent.config.compaction.max_input_tokens = estimate_request_tokens(projected) + 500
        self.agent.usage.add_turn(TurnUsage(turn=0, prompt_tokens=1000000, usage_reported=True))
        await self.agent.run('Continue with the retained source.')
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.agent.compaction_count, 0)
        self.assertIn('Exact same complete content', json.dumps(self.requests[0]))
        self.assertTrue(any(message.get('content') == original_read for message in self.agent.messages))
        self.assertEqual(self.agent.last_input_tokens_estimate, estimate_request_tokens(self.requests[0]))

    async def test_disabled_compaction_respects_input_budget_option(self):
        self.agent.config.compaction.enabled = False
        self.agent.config.compaction.max_input_tokens = 1
        self.agent.messages = [{'role': 'assistant', 'content': 'keep original ' * 1000}]
        await self.agent.run('Finish.')
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.agent.compaction_count, 0)
        self.assertFalse(any(event['type'] == 'context_budget' for event in self.events))


class CombinedPressureTests(unittest.TestCase):
    def test_drop_and_regular_compaction_share_one_decision(self):
        from src.compaction import estimate_message_chars

        prior = [{'role': 'assistant', 'content': str(i) + 'y' * 900} for i in range(10)]
        messages = prior + [{'role': 'assistant', 'content': '', 'reasoning_content': 'x' * 24000}]
        costs = [estimate_message_tokens(m) for m in messages]
        config = CompactionConfig(max_chars=0, max_messages=0, max_input_tokens=2000,
                                  keep_recent_messages=2, max_summary_chars=320)
        trimmed, stats = compact_messages(messages, config, request_size=(sum(costs) + 550, costs))
        self.assertEqual(trimmed[-2:], prior[-2:])
        self.assertLessEqual(sum(map(estimate_message_tokens, trimmed)) + 550, 2000)
        self.assertEqual(stats.before_chars, estimate_message_chars(messages))
        self.assertEqual(stats.after_chars, estimate_message_chars(trimmed))
        self.assertEqual((stats.before_messages, stats.after_messages, stats.compacted_messages), (11, 3, 9))
        config.max_chars = 16000
        forced, _ = compact_messages(messages, config, force=True)
        self.assertEqual(forced, trimmed)

    def test_short_diagnostic_budget_keeps_a_visible_tail(self):
        from src.context_budget import clip_excerpt

        for label, size in (('THINKFLOW DELIVERY FEEDBACK', 60), ('', 30)):
            text = clip_excerpt('start' + 'x' * 9000 + '!', size, label=label)
            self.assertLessEqual(len(text), size)
            self.assertTrue(text.startswith('s') and text.endswith('!'))
            self.assertIn('clipped', text.lower())


if __name__ == '__main__':
    unittest.main()
