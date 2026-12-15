"""Offline checks for information that must survive until its first request."""
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from src.agent_loop import AgentConfig, AgentLoop
from src.compaction import CompactionConfig
from src.provider import ProviderConfig
from tests.stream_fixtures import SlowSSE, Wire, scripted_client


class FeedbackFidelityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tf-feedback-')))

    async def scripted(self, *replies, provider=None, steering=None, compaction=None):
        requests = []

        agent = AgentLoop(AgentConfig(cwd=str(self.root),
            provider=provider or ProviderConfig(base_url='https://fixture.invalid', model='fixture',
                                                enable_native_tools=False),
            compaction=compaction or CompactionConfig()), event_sink=lambda _: None, steering_source=steering,
            client_factory=scripted_client(requests, replies))
        self.addAsyncCleanup(agent.close)
        return agent, requests

    async def test_candidate_contents_in_question_do_not_hide_which_one_was_read(self):
        choices = ['A' * 128, 'B' * 128]
        question = 'Which version is data.txt? ' + ' or '.join(choices)
        for actual in choices:
            (self.root / 'data.txt').write_bytes(actual.encode())
            agent, requests = await self.scripted(Wire(['<tf-read id="1" path="data.txt" />']), Wire(['Done.']))
            await agent.run(question)
            result = requests[1]['messages'][-1]['content']
            self.assertIn('stdout: ' + actual, result)
            self.assertNotIn('earlier retained message text', result)
            self.assertEqual(len(agent.executor.snapshot_read_baselines()['full']), 1)

    async def test_steering_holds_first_read_batch_until_accepted_then_releases_it(self):
        for name in ('A', 'B'):
            (self.root / name).write_bytes(('x' * 55000 + 'MID_' + name + 'y' * 55000).encode())
        incoming = [{'prompt': 'Focus on the middle.'}]

        async def steer():
            return [incoming.pop()] if incoming else []

        # The S1 default thresholds (1M chars / 100k tokens) intentionally no longer
        # compact this fixture; set the legacy character threshold explicitly.
        agent, requests = await self.scripted(
            Wire(['<tf-read id="1" path="A" />\n<tf-read id="2" path="B" />']),
            Wire(['Done.']), Wire(['Next answer.']), steering=steer,
            compaction=CompactionConfig(max_chars=200_000))
        await agent.run('Read both.')
        self.assertEqual(len(requests), 2)
        first = json.dumps(requests[1]['messages'])
        for marker in ('MID_A', 'MID_B', 'Focus on the middle.'):
            self.assertIn(marker, first)
        self.assertEqual(len(agent.executor.snapshot_read_baselines()['full']), 2)
        self.assertIsNone(agent.conversation.pending_feedback_from)
        await agent.run('Next request.')
        later = json.dumps(requests[2]['messages'])
        self.assertIn('COMPACTED CONTEXT', later)
        self.assertNotIn('MID_A', later)
        self.assertNotIn('MID_B', later)

    async def test_native_batch_remains_paired_across_rejected_request_and_restore(self):
        payload = 'x' * 4000 + 'READ_MIDDLE' + 'y' * 4000
        (self.root / 'input').write_bytes(payload.encode())
        for protocol in ('openai', 'anthropic'):
            provider = ProviderConfig(base_url='https://fixture.invalid', model='fixture',
                                      format=protocol, max_tokens=2048)
            limits = CompactionConfig(max_chars=2000, keep_recent_messages=1)
            agent, _ = await self.scripted(httpx.Response(503, text='unavailable'), provider=provider, compaction=limits)
            agent.messages.append({'role': 'user', 'content': 'old ' * 3000})
            await agent._handle_traditional_tools([{'id': 'use1', 'name': 'read',
                'input': json.dumps({'path': 'input'})}])
            agent.config.max_retries = 0
            await agent.run('Additional request.')
            self.assertIn('503', agent.last_error)
            self.assertGreater(agent.compaction_count, 0)
            restored, requests = await self.scripted(Wire(['Done.'], protocol), provider=provider, compaction=limits)
            restored.load_snapshot(json.loads(json.dumps(agent.to_snapshot())))
            self.assertIsNotNone(restored.conversation.pending_feedback_from)
            await restored.run('Continue.')
            sent = json.dumps(requests[0]['messages'])
            self.assertIn(payload, sent)
            self.assertIn('tool_calls' if protocol == 'openai' else 'tool_use', sent)
            self.assertIn('tool_call_id' if protocol == 'openai' else 'tool_result', sent)
            self.assertIsNone(restored.conversation.pending_feedback_from)

    async def test_write_materializes_when_budget_removes_its_only_source(self):
        code = 'ANSWER = 987654321'
        (self.root / 'data.txt').write_bytes(b'fixture')
        for budget in (0, 4000):
            filename = f'answer-{budget}.py'
            reasoning = ('Prior reasoning. ' * 1000 + f'\n<tf-write id="1" path="{filename}">{code}</tf-write>'
                         '\n<tf-read id="2" path="data.txt" />')
            agent, requests = await self.scripted(
                SlowSSE([{'delta': {'reasoning_content': reasoning}, 'finish_reason': 'stop'}]),
                Wire(['Done.']), provider=ProviderConfig(base_url='https://fixture.invalid',
                                                        model='deepseek-flash', enable_native_tools=True),
                compaction=CompactionConfig(max_input_tokens=budget))
            await agent.run('Implement the file and read data.txt.')
            sent = json.dumps(requests[1]['messages'])
            self.assertEqual((self.root / filename).read_bytes(), code.encode())
            self.assertEqual(sent.count(code), 1)
            self.assertEqual(code in requests[1]['messages'][-1]['content'], bool(budget))
            self.assertEqual('COMPACTED CONTEXT' in sent, bool(budget))
            self.assertNotIn('_thinkflow_', sent)
