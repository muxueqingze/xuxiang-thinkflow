"""Exercise file commit and observation boundaries without a model service."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent_loop import AgentConfig, AgentLoop
from src.changes import ChangeStore, read_optional_bytes
from src.executor import Executor
from src.parser import Command
from src.provider import ProviderConfig
from tests.stream_fixtures import text_stream


class EffectCommitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='thinkflow-effect-'))).resolve()
        self.executor = Executor(cwd=str(self.root))
        self.addCleanup(self.executor.close)
        self.source = self.root / 'source.txt'
        self.target = self.root / 'target.txt'
        self.source.write_bytes(b'first\nsecond\nthird')

    def agent(self, *responses):
        requests = []

        def receive(request):
            requests.append(json.loads(request.content))
            reply = responses[len(requests) - 1]
            return reply if isinstance(reply, httpx.Response) else httpx.Response(200, stream=text_stream(reply))

        provider = ProviderConfig(base_url='https://example.test', model='fixture', enable_native_tools=False)
        client = httpx.AsyncClient(base_url=provider.base_url, transport=httpx.MockTransport(receive))
        agent = AgentLoop(AgentConfig(cwd=str(self.root), provider=provider, max_retries=0),
                          event_sink=lambda event: None)
        agent.client = client
        self.addAsyncCleanup(agent.close)
        return agent, requests

    async def test_append_readback_fault_stops_without_a_change_store(self):
        agent, requests = self.agent('<tf-append id="1" path="source.txt">-once</tf-append>', 'Unexpected retry')
        await agent.executor.read(self.source.name)
        expected = self.source.read_bytes() + b'-once'

        def readback(path):
            data = read_optional_bytes(path)
            if data == expected:
                raise OSError('verification unavailable')
            return data

        with patch('src.executor.read_optional_bytes', readback):
            await agent.run('Append once.')
        self.assertEqual(self.source.read_bytes(), expected)
        self.assertEqual(agent.context.records[-1].status, 'unknown')
        self.assertEqual(agent.stopped_reason, 'unconfirmed_side_effect')
        self.assertEqual(len(requests), 1)

    async def test_only_post_replace_sync_failure_is_uncertain_without_a_store(self):
        command = Command('1', 'write', path=self.target.name, content='persist')
        with patch('src.changes.os.replace', side_effect=OSError('replace failed')):
            result = await self.executor.execute(command)
        self.assertEqual(result.status_str, 'failed')
        self.assertFalse(self.target.exists())
        with patch('src.changes._sync_directory', side_effect=OSError('directory sync failed')):
            result = await self.executor.execute(command)
        self.assertEqual(result.status_str, 'unknown')
        self.assertEqual(self.target.read_bytes(), b'persist')
        self.assertIn('read_required', (await self.executor.execute(command)).error)

    async def test_post_replace_peer_write_never_confirms_our_bytes(self):
        from src.changes import atomic_write_bytes

        def race(path, *args, **kwargs):
            atomic_write_bytes(path, *args, **kwargs)
            Path(path).write_bytes(b"from peer")

        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                store = ChangeStore(self.root / "receipts", self.root) if recorded else None
                self.executor.set_change_store(store)
                target = self.root / ("recorded.txt" if recorded else "direct.txt")
                command = Command("1", "append", path=target.name, content="user text")
                with patch("src.executor.atomic_write_bytes", race):
                    result = await self.executor.execute(command)
                self.assertEqual(result.status_str, "unknown")
                self.assertIn("revision_conflict", result.error)
                self.assertEqual(target.read_bytes(), b"from peer")
                self.assertIn("read_required", (await self.executor.execute(command)).error)
                if store:
                    self.assertEqual(store.list_changes()[0]["status"], "unknown")

    async def test_copy_uses_actual_source_revision_and_replaces_old_destination_grant(self):
        await self.executor.read(self.source.name)
        self.source.write_bytes(b'changed\nsecond\nthird')
        self.target.write_bytes(b'old')
        await self.executor.read(self.target.name)
        copy = Command('1', 'copy', path=self.source.name, dest=self.target.name)
        self.assertTrue((await self.executor.execute(copy)).success)
        edit = Command('2', 'edit', path=self.target.name, old_text='second', new_text='NEW')
        self.assertIn('read_required', (await self.executor.execute(edit)).error)
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
        await self.executor.read(self.source.name)
        self.assertTrue((await self.executor.execute(Command('3', 'copy', path=self.source.name, dest='known'))).success)
        self.assertTrue((await self.executor.execute(Command('4', 'append', path='known', content='!'))).success)
        self.assertEqual((self.root / 'known').read_bytes(), self.source.read_bytes() + b'!')

    async def test_copy_transfers_independent_acknowledged_ranges_only(self):
        await self.executor.read(self.source.name, offset=2, limit=1)
        await self.executor.read(self.source.name, defer_until_feedback='pending')
        copy = Command('1', 'copy', path=self.source.name, dest=self.target.name)
        self.assertTrue((await self.executor.execute(copy)).success)
        self.executor.deliver_read_feedback({'pending'})
        write = Command('2', 'write', path=self.target.name, content='blind')
        self.assertIn('read_required', (await self.executor.execute(write)).error)
        unseen = Command('3', 'edit', path=self.target.name, old_text='first', new_text='blind')
        self.assertIn('read_required', (await self.executor.execute(unseen)).error)
        seen = Command('4', 'edit', path=self.target.name, old_text='second', new_text='visible')
        self.assertTrue((await self.executor.execute(seen)).success)
        self.assertEqual(self.target.read_bytes(), b'first\nvisible\nthird')
        self.assertEqual(self.source.read_bytes(), b'first\nsecond\nthird')

    async def test_resume_pending_full_read_waits_for_an_accepted_request(self):
        first, requests = self.agent('<tf-read id="1" path="source.txt" />', httpx.Response(503))
        await first.run('Read source.')
        self.assertEqual(len(requests), 2)
        snapshot = json.loads(json.dumps(first.to_snapshot()))
        resumed, requests = self.agent('<tf-write id="2" path="source.txt">updated</tf-write>Done.')
        resumed.load_snapshot(snapshot)
        self.assertTrue(resumed.executor.has_pending_reads)
        probe = await resumed.tool_registry.execute('write', {'path': self.source.name, 'content': 'blind'})
        self.assertIn('read_required', probe.error)
        await resumed.run('Continue.')
        self.assertEqual(len(requests), 1)
        self.assertIn('first\nsecond\nthird', '\n'.join(m['content'] for m in requests[0]['messages']))
        self.assertFalse(resumed.executor.has_pending_reads)
        self.assertEqual(self.source.read_bytes(), b'updated')

    async def test_resume_only_grants_retained_range_in_its_workspace(self):
        await self.executor.read(self.source.name, offset=2, limit=1, defer_until_feedback='part')
        await self.executor.read(self.source.name, defer_until_feedback='full')
        snapshot = json.loads(json.dumps(self.executor.snapshot_read_baselines()))
        other = Executor(cwd=str(self.root / 'other'))
        self.addCleanup(other.close)
        other.restore_read_baselines(snapshot)
        self.assertFalse(other.has_pending_reads)
        self.executor.restore_read_baselines(snapshot)
        self.executor.deliver_read_feedback({'part'})
        unseen = Command('1', 'edit', path=self.source.name, old_text='third', new_text='blind')
        self.assertIn('read_required', (await self.executor.execute(unseen)).error)
        visible = Command('2', 'edit', path=self.source.name, old_text='second', new_text='visible')
        self.assertTrue((await self.executor.execute(visible)).success)
        self.assertEqual(self.source.read_bytes(), b'first\nvisible\nthird')

    async def test_later_edit_invalidates_pending_even_if_bytes_return_to_initial_state(self):
        await self.executor.read(self.source.name, offset=2, limit=1)
        await self.executor.read(self.source.name, defer_until_feedback='old')
        for previous, new in (('second', '2'), ('2', 'second')):
            result = await self.executor.execute(Command(new, 'edit', path=self.source.name,
                                                         old_text=previous, new_text=new))
            self.assertTrue(result.success, result.error)
        self.executor.restore_read_baselines(self.executor.snapshot_read_baselines())
        self.executor.deliver_read_feedback({'old'})
        write = Command('3', 'write', path=self.source.name, content='blind')
        self.assertIn('read_required', (await self.executor.execute(write)).error)

    async def test_private_intent_directory_sync_failure_does_not_publish_an_unknown_change(self):
        store = ChangeStore(self.root / 'receipts', self.root)
        self.executor.set_change_store(store)
        with patch('src.changes._sync_directory', side_effect=OSError('intent sync failed')):
            result = await self.executor.execute(Command('1', 'write', path=self.target.name, content='persist'))
        self.assertEqual(result.status_str, 'failed')
        self.assertFalse(self.target.exists())
        self.assertEqual(ChangeStore(store.root, self.root).list_changes(), [])

    async def test_failed_completion_sync_preserves_the_unconfirmed_intent(self):
        store = ChangeStore(self.root / 'receipts', self.root)
        self.executor.set_change_store(store)
        with patch('src.changes._sync_directory', side_effect=[None, None, OSError('completion sync failed'), None]):
            result = await self.executor.execute(Command('1', 'write', path=self.target.name, content='persist'))
        self.assertEqual(result.status_str, 'unknown')
        self.assertEqual(self.target.read_bytes(), b'persist')
        intent, = ChangeStore(store.root, self.root).list_changes()
        self.assertEqual((intent['id'], intent['status']), (result.change_id, 'unknown'))
        self.assertFalse(intent['can_revert'])
