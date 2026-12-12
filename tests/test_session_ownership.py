"""Cross-host saves, concurrent readers and interrupted journal folds, offline."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from src import output_store
from src.agent_loop import AgentConfig, AgentLoop
from src.parser import Command
from src.provider import ProviderConfig
from src.session import InvalidSessionError, SessionStore, StaleSessionError


class SessionOwnershipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix='thinkflow-ownership-'))
        self.root = Path(directory).resolve()
        self.enterContext(patch.dict(os.environ, THINKFLOW_HOME=str(self.root / 'home')))

    def store(self, name='session.json'):
        return SessionStore(str(self.root / name), cwd=str(self.root))

    def agent(self, store):
        def offline(_):
            raise AssertionError('The persistence fixture cannot contact a model')

        config = AgentConfig(cwd=str(self.root), provider=ProviderConfig(model='offline'))
        client = httpx.AsyncClient(transport=httpx.MockTransport(offline), trust_env=False)
        with patch.object(AgentLoop, '_new_http_client', return_value=client):
            agent = AgentLoop(config, event_sink=lambda _: None)
        store.bind(agent)
        self.addAsyncCleanup(agent.close)
        return agent

    async def test_observing_a_newer_revision_does_not_adopt_it_before_successful_install(self):
        writer = self.agent(self.store())
        writer.events.emit('turn_started')
        observer = self.store()
        old = self.agent(observer)
        old.load_snapshot(observer.load())
        result = await writer._execute_command(Command('1', 'append', path='ledger.txt', content='A'))
        self.assertTrue(result.success)
        latest = observer.load()
        self.assertEqual(latest['executed_ids'], ['1'])
        with self.assertRaises(StaleSessionError):
            old.events.emit('turn_started')
        with patch.object(old.outputs, 'load', side_effect=OSError('missing volume')):
            with self.assertRaises(OSError):
                old.load_snapshot(latest)
        with self.assertRaises(StaleSessionError):
            old.events.emit('turn_started')
        old.load_snapshot(latest)
        old.events.emit('turn_started')
        self.assertEqual(self.store().load()['context']['records'][0]['status'], 'success')
        self.assertEqual((self.root / 'ledger.txt').read_bytes(), b'A')

    async def test_two_agents_bound_before_initial_save_do_not_replace_one_another(self):
        first, second = self.agent(self.store()), self.agent(self.store())
        first.events.emit('turn_started')
        with self.assertRaises(StaleSessionError):
            second.events.emit('turn_started')
        self.assertEqual(self.store().load()['session_id'], first.session_id)

    def test_two_desktop_instances_cannot_replace_a_later_transcript_and_queue(self):
        first, second = self.store(), self.store()
        snap = dict(session_id='same', desktop=dict(transcript=[], input_commands=[]))
        first.save(snap, history=False)
        stale = second.load()
        stale['desktop']['title'] = 'second'
        snap['desktop']['transcript'].append(dict(id='turn', role='assistant', content='Complete.'))
        snap['desktop']['input_commands'].append(dict(id='next', status='queued'))
        first.save(snap, history=False, incremental=True)
        for incremental in (True, False):
            with self.assertRaises(StaleSessionError):
                second.save(stale, history=False, incremental=incremental)
            self.assertEqual(self.store().load(), snap)
        current = second.load()
        current['desktop']['title'] = 'accepted'
        second.save(current, history=False)
        self.assertEqual(self.store().load(), current)

    def test_cross_host_overwrite_is_rejected_but_a_detached_branch_is_writable(self):
        original = self.store()
        cli = dict(session_id='s', messages=[dict(role='user', content='Keep me')])
        desktop = {**cli, 'desktop': {'transcript': [], 'input_commands': [{'id': 'only-here'}]}}
        original.save(desktop, history=False)
        branch, data = original.fork_archive(desktop)
        self.assertNotIn('desktop', data)
        self.assertNotEqual(data['session_id'], desktop['session_id'])
        data['messages'][0]['content'] = 'Branch'
        self.assertEqual(desktop['messages'][0]['content'], 'Keep me')
        branch.save(data, history=False)
        for store, foreign in ((original, cli), (branch, desktop)):
            before = store.path.read_bytes()
            with self.assertRaises(InvalidSessionError):
                SessionStore(str(store.path)).save(foreign, history=False, incremental=True)
            self.assertEqual(store.path.read_bytes(), before)
            self.assertEqual(store.changes_path.read_bytes(), b'')
        self.assertEqual(original.load(), desktop)
        self.assertEqual(branch.load(), data)

    def test_equal_filenames_in_two_workspaces_do_not_make_deltas_interchangeable(self):
        a = self.store('left/session.json')
        b = self.store('right/session.json')
        for store in (a, b):
            store.save(dict(session_id='copy', executed_ids=[]), history=False)
        a.save(dict(session_id='copy', executed_ids=['1']), history=False, incremental=True)
        payload = a.changes_path.read_bytes()
        b.changes_path.write_bytes(payload)
        with self.assertRaises(InvalidSessionError):
            self.store('right/session.json').load()
        with self.assertRaises(InvalidSessionError):
            self.store('right/session.json').save(dict(session_id='new'), history=False)
        self.assertEqual(b.changes_path.read_bytes(), payload)

    def test_second_interrupted_upgrade_preserves_old_and_new_receipts(self):
        seed = self.store()
        seed.path.write_text(json.dumps(dict(session_id='s', executed_ids=[],
                                            _thinkflow_checkpoint='legacy')), encoding='utf-8')
        legacy = dict(checkpoint='legacy', changes=[[['executed_ids'], 'tail', 0, ['1']]])
        seed.changes_path.write_text(json.dumps(legacy) + '\n', encoding='utf-8')
        original = Path.write_bytes

        def stop_after_replacing_base(path, content):
            if path == seed.changes_path and content == b'':
                raise OSError('interrupted before truncation')
            return original(path, content)

        for turn in (1, 2):
            current = self.store()
            snap = current.load()
            snap['turn_count'] = turn
            with patch.object(Path, 'write_bytes', stop_after_replacing_base):
                with self.assertRaisesRegex(OSError, 'before truncation'):
                    current.save(snap, history=False)
            if turn == 1:
                # A previous version could append behind a folded legacy prefix.
                checkpoint = json.loads(current.path.read_bytes())['_thinkflow_checkpoint']
                tail = dict(checkpoint=checkpoint, snapshot=current.path.name,
                            changes=[[['executed_ids'], 'tail', 1, ['2']]])
                with current.changes_path.open('ab') as stream:
                    stream.write((json.dumps(tail) + '\n').encode())
        self.assertEqual(self.store().load(), dict(session_id='s', executed_ids=['1', '2'], turn_count=2))

    def test_only_new_local_output_names_are_rechecked_but_metadata_is_always_validated(self):
        store = self.store()
        outputs = output_store.OutputStore(root=store.output_dir)
        ref = outputs.put_text('A')
        data = dict(session_id='s', outputs=outputs.to_dict())
        store.save(data, history=False)
        new_ref = outputs.put_text('B')
        data['outputs'] = outputs.to_dict()
        with patch.object(output_store, '_filename', wraps=output_store._filename) as validate:
            store.save(data, history=False, incremental=True)
            validate.assert_called_once_with(new_ref)
        data['outputs']['entries'][ref]['chars'] = True
        with self.assertRaisesRegex(ValueError, 'Invalid output chars'):
            store.save(data, history=False, incremental=True)
        data['outputs'] = outputs.to_dict()
        data['outputs']['entries']['invalid'] = dict(chars=1, bytes=1)
        with self.assertRaisesRegex(ValueError, 'ref must be output'):
            store.save(data, history=False, incremental=True)
        self.assertEqual(self.store().load()['outputs'], outputs.to_dict())

    @staticmethod
    def event(sid, kind, identifier='1'):
        return dict(type='tool_' + kind, channel='text', session_id=sid, id=identifier,
                    input_hash='hash', tool='append', path='ledger.txt', request_ref='request:1')

    def test_recovers_only_the_tail_of_a_verified_closed_journal(self):
        store = self.store()
        store.save({'session_id': 'old'}, history=False)
        store._journal(self.event('old', 'started'))
        store._journal(self.event('old', 'completed'))
        store.save({'session_id': 'active'}, history=False)
        store._journal(self.event('active', 'started', '2'))
        before = store.journal_path.read_bytes()
        reader = self.store()
        with patch.object(reader, '_execution_entry', wraps=reader._execution_entry) as decode:
            restored = reader.load(settle_intents=False)
            self.assertEqual(decode.call_count, 1)
        self.assertNotIn('_thinkflow_settled_journal', restored)
        self.assertEqual(restored['executed_ids'], ['2'])
        self.assertEqual(restored['context']['records'][0]['status'], 'unknown')
        self.assertEqual(store.journal_path.read_bytes(), before)

    def test_completion_between_snapshot_and_intent_read_cannot_hide_the_receipt(self):
        writer, reader = self.store(), self.store()
        state = dict(session_id='s', context=dict(records=[]), executed_ids=['1'],
                     command_fingerprints={'1': 'hash'})
        writer.save(state, history=False)
        writer._journal(self.event('s', 'started'))
        self.assertEqual(reader.load()['context']['records'][0]['status'], 'unknown')
        recover = reader._recover_intents

        def commit_then_read(*args, **kwargs):
            state['context']['records'].append(dict(id='1', tool='append', status='success'))
            writer.save(state, history=False, incremental=True)
            writer._journal(self.event('s', 'completed'))
            return recover(*args, **kwargs)

        with patch.object(reader, '_recover_intents', commit_then_read):
            with self.assertRaises(StaleSessionError):
                reader.load()
        self.assertEqual(reader.load()['context']['records'][0]['status'], 'success')

    def test_in_place_rewrite_with_same_size_timestamp_and_tail_rechecks_the_prefix(self):
        store = self.store()
        store.save({'session_id': 'active'}, history=False)
        for key in ('1', '8', '9'):
            store._journal(self.event('active', 'started', key))
            store._journal(self.event('active', 'completed', key))
        store.save(store.load(), history=False)
        stat = store.journal_path.stat()
        lines = store.journal_path.read_bytes().splitlines(keepends=True)
        lines[1] = lines[1].replace(b'"id": "1"', b'"id": "2"')
        store.journal_path.write_bytes(b''.join(lines))
        os.utime(store.journal_path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(store.journal_path.stat().st_size, stat.st_size)
        self.assertEqual(store.journal_path.stat().st_ino, stat.st_ino)
        restored = self.store().load()
        self.assertEqual(restored['executed_ids'], ['1'])
        self.assertEqual(restored['context']['records'][0]['status'], 'unknown')

    def test_interleaved_session_ids_cannot_settle_a_foreign_unmatched_intent(self):
        store = self.store()
        store.save({'session_id': 'old'}, history=False)
        store._journal(self.event('old', 'started', '8'))
        store._journal(self.event('old', 'completed', '8'))
        store._journal(self.event('other', 'started'))
        store._journal(self.event('old', 'started'))
        store._journal(self.event('old', 'completed'))
        store.save({'session_id': 'next'}, history=False)
        restarted = self.store()
        self.assertEqual(restarted.load()['context']['records'], [])
        restarted.save({'session_id': 'other'}, history=False)
        restored = self.store().load()
        self.assertEqual(restored['executed_ids'], ['1'])
        self.assertEqual(restored['context']['records'][0]['status'], 'unknown')
