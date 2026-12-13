"""Checkpoint boundaries for SDK callers and desktop users resuming interrupted work."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.agent_loop import AgentConfig, AgentLoop
from src.desktop_service import DesktopService
from src.parser import Command
from src.provider import ProviderConfig
from src.session import SessionStore
from tests.stream_fixtures import Wire


class CheckpointFidelityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tf-checkpoint-'))).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.enterContext(patch.dict(os.environ, THINKFLOW_HOME=str(self.root / 'home')))
        self.enterContext(patch('src.desktop_service.resolve_system_prompt', return_value='Local fixture'))
        self.requests = []
        self.sent = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

        async def respond(request):
            self.requests.append(request)
            self.sent.set()
            await self.release.wait()
            protocol = 'anthropic' if 'anthropic-version' in request.headers else 'openai'
            return httpx.Response(200, stream=Wire(['Local reply.'], protocol))

        # Retain the production client's URL and session headers, replacing only transport.
        client = httpx.AsyncClient
        self.enterContext(patch.object(httpx, 'AsyncClient', new=lambda **kwargs:
            client(**kwargs, transport=httpx.MockTransport(respond), trust_env=False)))

    def sdk(self):
        provider = ProviderConfig(format='anthropic', base_url='https://fixture.invalid',
                                  model='fixture', max_tokens=1024, enable_native_tools=False)
        agent = AgentLoop(AgentConfig(cwd=str(self.workspace), provider=provider), event_sink=lambda _: None)
        self.addAsyncCleanup(agent.close)
        return agent

    async def desktop(self, profile='live', *, session=None, endpoint='https://fixture.invalid'):
        service = DesktopService()
        self.addAsyncCleanup(service.close)
        await service.dispatch('initialize', {'data_dir': str(self.root / profile),
                               'config': {'base_url': endpoint, 'model': 'fixture', 'provider': 'openai'}})
        await service.dispatch('open_workspace', {'cwd': str(self.workspace), 'session_id': session})
        return service

    async def submit(self, service, identifier, prompt, **fields):
        await service.dispatch('submit_input', {'session_id': service.session_id, 'command_id': identifier,
                                                'prompt': prompt, **fields})

    async def test_unknown_intent_preserves_the_active_request_on_restart(self):
        store = SessionStore(str(self.root / "checkpoint.json"), cwd=str(self.workspace))
        agent = self.sdk()
        store.bind(agent)
        await agent.run("First.")
        await agent.run("Second.")
        agent._tool_event("tool_started", Command("1", "write", path="pending", content="x"), "text")
        restored = self.sdk()
        restored.load_snapshot(store.load())
        [record] = restored.context.receipts_for_request("request:2")
        self.assertEqual(record.status, "unknown")
        self.assertIn("不要重放", restored.build_runtime_status_message()["content"])

    async def test_exported_checkpoint_can_be_saved_after_more_work_and_reset(self):
        agent = self.sdk()
        await agent.run('First request.')
        agent.task_plan['context'] = {'decisions': ['Original decision']}
        checkpoint = agent.to_snapshot()
        await agent.run('Later request.')
        agent.task_plan['context']['decisions'].append('Future decision')
        self.assertEqual(len(checkpoint['messages']), 2)
        agent.reset_session()
        store = SessionStore(str(self.root / 'held.json'), cwd=str(self.workspace))
        store.save(checkpoint, history=False)
        saved = store.load()
        self.assertEqual([m['role'] for m in saved['messages']], ['user', 'assistant'])
        self.assertEqual(saved['messages'][0]['content'], 'First request.')
        self.assertEqual(len(saved['conversation']['requests']), 1)
        self.assertEqual(saved['task_plan']['context']['decisions'], ['Original decision'])

    async def test_nested_provider_blocks_are_independent_in_both_directions(self):
        source, restored = self.sdk(), self.sdk()
        await source.run('Keep the original answer.')
        checkpoint = source.to_snapshot()
        restored.load_snapshot(checkpoint)
        checkpoint['messages'][-1]['content'][0]['text'] = 'Edited by the host.'
        for agent in (source, restored):
            self.assertEqual(agent.messages[-1]['content'][0]['text'], 'Local reply.')
        restored.messages[-1]['content'][0]['text'] = 'Edited by the branch.'
        self.assertEqual(checkpoint['messages'][-1]['content'][0]['text'], 'Edited by the host.')
        self.assertEqual(source.messages[-1]['content'][0]['text'], 'Local reply.')

    async def test_snapshot_owns_attachment_paths_and_usage_across_branches(self):
        source, restored = self.sdk(), self.sdk()
        await source.run('Edit notes.', attachment_paths=['notes.txt'], user_request='Review.')
        checkpoint = source.to_snapshot()
        restored.load_snapshot(checkpoint)
        entry = checkpoint['conversation']['requests'][0]
        entry['attachment_paths'].append('later.txt')
        checkpoint['usage']['runs'][0]['elapsed'] = -101
        for agent in (source, restored):
            self.assertEqual(agent.conversation.requests[0]['attachment_paths'], ['notes.txt'])
            self.assertGreaterEqual(agent.usage.runs[0].elapsed, 0)

    async def test_restart_while_waiting_for_first_response_keeps_admitted_input(self):
        service = await self.desktop()
        path = self.workspace / 'notes.txt'
        path.write_text('Frozen note 8842', encoding='utf-8')
        preview = await service.dispatch('read_workspace_file', {'path': path.name})
        prompt = 'Keep the original constraint 117.'
        self.release.clear()
        await self.submit(service, 'first', prompt,
                          attachments=[{'path': path.name, 'revision': preview['revision']}])
        await asyncio.wait_for(self.sent.wait(), 5)
        self.assertIn(b'Frozen note 8842', self.requests[0].content)
        # Freeze only what was durable before a response, tool event or orderly shutdown.
        shutil.copytree(self.root / 'live', self.root / 'restart')
        await service.dispatch('cancel')
        self.release.set()
        path.write_text('Changed on disk 9001', encoding='utf-8')
        resumed = await self.desktop('restart', session=service.session_id)
        state = resumed.state()
        self.assertEqual(state['messages'][0]['content'], prompt)
        self.assertTrue(state['queue_paused'])
        receipt = await resumed.dispatch('get_input_receipt', {'session_id': service.session_id, 'command_id': 'first'})
        self.assertEqual(receipt['receipt']['status'], 'interrupted')
        self.assertIsNone(resumed.task)
        self.assertEqual(len(self.requests), 1)
        await self.submit(resumed, 'followup', 'Continue the previous task.')
        await resumed.dispatch('resume_queue')
        await asyncio.wait_for(resumed.task, 5)
        self.assertEqual(len(self.requests), 2)
        wire = json.loads(self.requests[-1].content)['messages']
        user_text = '\n'.join(m['content'] for m in wire if m['role'] == 'user')
        self.assertEqual(user_text.count(prompt), 1)
        self.assertEqual(user_text.count('Frozen note 8842'), 1)
        self.assertNotIn('Changed on disk 9001', user_text)
        self.assertIn('Continue the previous task.', user_text)
        self.assertIn(prompt, resumed.agent.conversation.recall('request:1'))
        self.assertIn('Frozen note 8842', resumed.agent.conversation.recall('request:1:input'))

    async def test_committed_refresh_read_is_settled_after_torn_completion(self):
        service = await self.desktop()
        (self.workspace / 'notes.txt').write_bytes(b'Updated text')
        journal = service._journal

        def interrupt(event):
            if event['type'] == 'tool_completed':
                raise OSError('interrupted after receipt')
            journal(event)

        with patch.object(service, '_journal', side_effect=interrupt), self.assertRaisesRegex(OSError, 'after receipt'):
            await service.agent._execute_command(Command('refresh_test', 'read', path='notes.txt'), channel='refresh')
        shutil.copytree(self.root / 'live', self.root / 'restart')
        resumed = await self.desktop('restart', session=service.session_id)
        self.assertEqual(resumed.session_id, service.session_id)
        self.assertFalse(resumed.state()['recovery_required'])
        self.assertEqual([(r.id, r.status) for r in resumed.agent.context.records], [('refresh_test', 'success')])
        self.assertEqual(self.requests, [])

    async def test_desktop_fork_gets_a_distinct_persistent_provider_session(self):
        service = await self.desktop(endpoint='https://opencode.ai/zen/go')
        await self.submit(service, 'first', 'Initial task.')
        await asyncio.wait_for(service.task, 5)
        original, provider_id = service.session_id, service.agent.session_id
        self.assertEqual(self.requests[-1].headers['x-opencode-session'], provider_id)
        await service.dispatch('fork_session')
        branch, branch_id = service.session_id, service.agent.session_id
        self.assertNotEqual(original, branch)
        self.assertNotEqual(provider_id, branch_id)
        await self.submit(service, 'next', 'Branch only.')
        await asyncio.wait_for(service.task, 5)
        self.assertEqual(self.requests[-1].headers['x-opencode-session'], branch_id)
        await service.dispatch('resume_session', {'session_id': original})
        self.assertEqual(service.agent.session_id, provider_id)
        self.assertNotIn('Branch only.', str(service.agent.messages))
        await service.dispatch('resume_session', {'session_id': branch})
        self.assertEqual(service.agent.session_id, branch_id)
        self.assertEqual(service.agent.client.headers['x-opencode-session'], branch_id)
        self.assertEqual(len(self.requests), 2)
