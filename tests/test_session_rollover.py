"""Offline checks for CLI/SDK live checkpoints and explicit session switches."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import renderer
from src.cli import current_permission_mode, handle_slash_command, interactive_loop_v2, select_session
from src.context import _command_hash
from src.interactive_controller import InteractiveController
from src.parser import Command
from src.runtime import create_agent
from src.session import InvalidSessionError, SessionStore, StaleSessionError
from src.tui import run_tui


class SessionRolloverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cwd = self.enterContext(tempfile.TemporaryDirectory(prefix='thinkflow-rollover-'))
        self.root = Path(self.cwd)
        self.enterContext(patch.dict(os.environ, THINKFLOW_HOME=str(self.root / 'home')))
        self.enterContext(patch.object(renderer, 'render_info'))

    def agent(self, store=None):
        agent = create_agent({'context': {'enabled': False}, 'security': {'profile': 'open'}},
                             '', cwd=self.cwd, event_sink=lambda _: None, session_store=store)
        self.addAsyncCleanup(agent.close)
        return agent

    async def test_custom_session_never_adopts_or_overwrites_neighboring_json(self):
        active = SessionStore(str(self.root / 'live.json'), cwd=self.cwd)
        first = self.agent(active)
        first.events.emit('turn_started')
        other = self.root / 'dialogue.json'
        original = b'{"version":1,"messages":[],"context":{},"game_title":"sample"}'
        other.write_bytes(original)
        self.assertEqual(active.discover(), [active.path])
        self.assertFalse(other.with_suffix('.index').exists())

        # Previous builds could already have indexed arbitrary project data.
        stat = other.stat()
        other.with_suffix('.index').write_text(json.dumps({
            'version': 2, 'source': [stat.st_mtime_ns, stat.st_size, 0, 0],
            'info': {'start': '', 'digest': 'unrelated'},
        }), encoding='utf-8')
        self.assertEqual(active.discover(), [active.path])
        with self.assertRaisesRegex(ValueError, 'ThinkFlow'):
            select_session(first, other, active, replay=False)
        self.assertEqual(active.path, self.root / 'live.json')

        # --session PATH without --resume starts by saving a new turn.
        bound = self.agent(SessionStore(str(other), cwd=self.cwd))
        with self.assertRaisesRegex(ValueError, 'ThinkFlow'):
            bound.events.emit('turn_started')
        self.assertEqual(other.read_bytes(), original)

    def test_retention_counts_only_owned_archives_and_upgrades_a_v05_ledger(self):
        active = SessionStore(str(self.root / 'live.json'), cwd=self.cwd)
        legacy = dict(version=1, messages=[dict(role='user', content='Original')],
                      context={}, executed_ids=[], turn_count=1)
        active.path.write_text(json.dumps(legacy), encoding='utf-8')
        self.assertEqual(active.load(), legacy)
        active.save(legacy, history=False, incremental=True)
        self.assertIn('_thinkflow_checkpoint', json.loads(active.path.read_bytes()))
        history = self.root / 'history'
        history.mkdir()
        foreign = history / '20250503-010203-deadbeef.json'
        foreign.write_bytes(b'{"project":"unrelated"}')
        os.utime(foreign, (10, 10))
        active._save_history_snapshot(legacy, keep=1)
        active._save_history_snapshot({**legacy, 'turn_count': 2}, keep=1)
        self.assertEqual(foreign.read_bytes(), b'{"project":"unrelated"}')
        self.assertFalse(foreign.with_suffix('.index').exists())
        archive, = (item for item in history.glob('*.json') if item != foreign)
        self.assertEqual(SessionStore(str(archive)).load()['turn_count'], 2)

    def test_nonstandard_path_keeps_legacy_delta_when_another_session_uses_the_same_stem(self):
        path = self.root / 'job.snapshot'
        store = SessionStore(str(path))
        path.write_text(json.dumps(dict(session_id='s', executed_ids=[], _thinkflow_checkpoint='old')),
                        encoding='utf-8')
        entry = dict(checkpoint='old', changes=[[['executed_ids'], 'tail', 0, ['1']]])
        store.changes_path.write_text(json.dumps(entry) + '\n', encoding='utf-8')
        original = store.changes_path.read_bytes()
        other = SessionStore(str(self.root / 'job.json'))
        with self.assertRaises(InvalidSessionError):
            other.save({'session_id': 'unrelated'}, history=False)
        self.assertFalse(other.exists())
        # Two legacy snapshots might both predate the explicit owner field.
        other.path.write_text(json.dumps(dict(session_id='other', _thinkflow_checkpoint='different')),
                              encoding='utf-8')
        with self.assertRaises(InvalidSessionError):
            other.save({'session_id': 'other'}, history=False)
        self.assertEqual(store.changes_path.read_bytes(), original)
        data = store.load()
        self.assertEqual(data['executed_ids'], ['1'])
        data['executed_ids'].append('2')
        store.save(data, history=False, incremental=True)
        self.assertEqual(SessionStore(str(path)).load()['executed_ids'], ['1', '2'])
        with self.assertRaises(InvalidSessionError):
            other.save({'session_id': 'unrelated'}, history=False)
        self.assertEqual(store.load(), data)

    def test_upgrade_interrupted_between_base_replacement_and_legacy_log_truncation(self):
        store = SessionStore(str(self.root / "upgrade.json"))
        store.save({"session_id": "s", "executed_ids": []}, history=False)
        old = json.loads(store.path.read_bytes())["_thinkflow_checkpoint"]
        legacy = json.dumps({"checkpoint": old, "changes": [[["executed_ids"], "tail", 0, ["1"]]]}) + "\n"
        store.changes_path.write_text(legacy, encoding="utf8")
        reopened = SessionStore(str(store.path))
        state = reopened.load()
        state["executed_ids"].append("2")
        reopened.save(state, history=False)
        store.changes_path.write_text(legacy, encoding="utf8")
        self.assertEqual(SessionStore(str(store.path)).load(), state)

    @unittest.skipUnless(os.name == "nt", "Windows filenames")
    def test_windows_session_and_sidecars_allow_casing_changes(self):
        first = SessionStore(str(self.root / "Confirmed.Note"))
        first.save({"session_id": "same", "turn_count": 1}, history=False)
        first.save({"session_id": "same", "turn_count": 2}, history=False, incremental=True)
        other = SessionStore(str(self.root / "confirmed.note"))
        self.assertEqual(other.load()["turn_count"], 2)

    def test_history_rotation_is_per_source_and_preserves_occupied_names(self):
        one = SessionStore(str(self.root / "first.snapshot"))
        two = SessionStore(str(self.root / "second.json"))
        data = {"messages": [{"role": "user", "content": "Original"}]}
        history = self.root / "history"
        history.mkdir()
        import datetime
        stamp = datetime.datetime.fromtimestamp(1234567890).strftime("%Y%m%d-%H%M%S")
        occupied = history / f"{stamp}-{one._snapshot_digest(data)[:8]}.json"
        original = b'{"_history_digest":"cache","contents":["asset"]}'
        occupied.write_bytes(original)
        with patch("src.session.time.time", return_value=1234567890):
            one._save_history_snapshot(data, keep=1)
            two._save_history_snapshot(data, keep=1)
            two._save_history_snapshot({**data, "turn_count": 2}, keep=1)
        self.assertEqual(occupied.read_bytes(), original)
        self.assertFalse(occupied.with_suffix(".index").exists())
        owners = [json.loads(p.read_bytes())["_history_source"] for p in history.glob("*.json") if p != occupied]
        self.assertCountEqual(owners, [one.path.name, two.path.name])

    def test_custom_paths_preserve_unrelated_index_and_change_logs(self):
        for suffix in ('.index', '.changes.jsonl', '.execution.jsonl'):
            with self.subTest(suffix=suffix):
                store = SessionStore(str(self.root / (suffix[1:] + '.json')))
                foreign = store.path.with_suffix(suffix)
                original = b'{"program":"other"}'
                foreign.write_bytes(original)
                with self.assertRaises(InvalidSessionError):
                    store.save({'session_id': 'new'}, history=False)
                self.assertEqual(foreign.read_bytes(), original)
                self.assertFalse(store.exists())

        store = SessionStore(str(self.root / 'existing.json'))
        store.save({'session_id': 'first'}, history=False)
        index = store.path.with_suffix('.index')
        index.write_bytes(original)
        self.assertIn('error', store.inspect(store.path))
        with self.assertRaises(InvalidSessionError):
            store.save({'session_id': 'second'}, history=False)
        self.assertEqual(index.read_bytes(), original)

        active = SessionStore(str(self.root / 'also-existing.json'))
        active.save({'session_id': 'active'}, history=False)
        active.journal_path.write_bytes(original)
        with self.assertRaises(InvalidSessionError):
            active._journal(dict(type='tool_started', id='1', session_id='active'))
        self.assertEqual(active.journal_path.read_bytes(), original)
        active.changes_path.write_bytes(original)
        with self.assertRaises(InvalidSessionError):
            SessionStore(str(active.path)).save({'session_id': 'active'}, history=False)
        self.assertEqual(active.changes_path.read_bytes(), original)

    def test_delta_replacement_same_size_and_time_cannot_be_overwritten(self):
        store = SessionStore(str(self.root / "guarded.json"))
        store.save({"session_id": "s", "executed_ids": []}, history=False)
        store.save({"session_id": "s", "executed_ids": ["a"]}, history=False, incremental=True)
        stat = store.changes_path.stat()
        foreign = b'{"other":true}'.ljust(stat.st_size)
        replacement = self.root / "external"
        replacement.write_bytes(foreign)
        os.utime(replacement, ns=(stat.st_mtime_ns, stat.st_mtime_ns))
        os.replace(replacement, store.changes_path)
        with self.assertRaises(StaleSessionError):
            store.save({"session_id": "s", "executed_ids": ["a", "b"]}, history=False, incremental=True)
        self.assertEqual(store.changes_path.read_bytes(), foreign)

    def test_checkpoint_replacement_during_read_never_hides_committed_receipts(self):
        writer = SessionStore(str(self.root / 'session.json'))
        data = {'session_id': 'same', 'context': {'records': []}}
        writer.save(data, history=False)
        data['context']['records'].append({'id':'1', 'status':'success'})
        writer.save(data, history=False, incremental=True)
        reader = SessionStore(str(writer.path))
        original = Path.open

        def replace_before_delta(path, mode='r', *args, **kwargs):
            if path == writer.changes_path and mode == 'rb':
                with patch.object(Path, 'open', original):
                    writer.save(data, history=False)
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, 'open', replace_before_delta):
            with self.assertRaises(StaleSessionError):
                reader.load()
        self.assertEqual(reader.load(), data)

    async def test_interrupted_run_is_recoverable_after_starting_a_different_task(self):
        original = SessionStore(cwd=self.cwd)
        first = self.agent(original)
        first.messages.append({'role': 'user', 'content': 'Interrupted task'})
        first.events.emit('turn_started')
        await first._execute_command(Command('1', 'append', path='effect.txt', content='once'))
        await first._execute_command(Command('2', 'read', path='effect.txt'))
        # End at the durable intent, without a receipt or a run_finished archive.
        pending = Command('3', 'append', path='effect.txt', content='pending')
        first._remember_command(pending.id, _command_hash(pending))
        first._tool_event('tool_started', pending, 'text')
        self.assertFalse((original.path.parent / 'history').exists())
        self.assertGreater(original.changes_path.stat().st_size, 0)

        active = SessionStore(cwd=self.cwd)
        second = self.agent(active)
        second.messages.append({'role': 'user', 'content': 'Different task'})
        second.events.emit('turn_started')
        self.assertEqual(active.load()['executed_ids'], [])
        archive, = (p for p in active.discover() if p.parent.name == 'history')
        old = SessionStore(str(archive)).load()
        self.assertEqual(old['messages'], first.messages)
        self.assertEqual([(r['id'], r['status']) for r in old['context']['records']],
                         [('1', 'success'), ('2', 'success'), ('3', 'unknown')])
        live_bytes = original.path.read_bytes()
        select_session(second, archive, active, replay=False)
        self.assertNotEqual(active.path, original.path)
        self.assertNotEqual(second.session_id, first.session_id)
        self.assertIn('once', second.context.recall('receipt:2:stdout'))
        self.assertEqual(second.outputs.root, active.output_dir.resolve())
        self.assertEqual((await second._execute_command(pending)).status_str, 'unknown')
        self.assertEqual((self.root / 'effect.txt').read_text(), 'once')
        self.assertEqual(original.path.read_bytes(), live_bytes)

    async def test_stale_writer_stops_before_journaling_or_executing_another_tool(self):
        current = SessionStore(cwd=self.cwd)
        first = self.agent(current)
        first.events.emit('turn_started')
        stale = SessionStore(cwd=self.cwd)
        second = self.agent(stale)
        select_session(second, current.path, stale, replay=False)
        await first._execute_command(Command('1', 'append', path='one.txt', content='once'))
        journal = current.journal_path.read_bytes()
        with self.assertRaises(StaleSessionError):
            await second._execute_command(Command('2', 'touch', path='two.txt'))
        with self.assertRaises(StaleSessionError):
            stale.save(second.to_snapshot())
        self.assertFalse((self.root / 'two.txt').exists())
        self.assertEqual(current.journal_path.read_bytes(), journal)
        self.assertEqual(SessionStore(cwd=self.cwd).load()['executed_ids'], ['1'])
        select_session(second, current.path, stale, replay=False)
        await second._execute_command(Command('2', 'touch', path='two.txt'))
        self.assertEqual(SessionStore(cwd=self.cwd).load()['executed_ids'], ['1', '2'])

    def test_another_process_replaced_same_size_checkpoint_with_equal_timestamps(self):
        store = SessionStore(cwd=self.cwd)
        store.save({'session_id': 's', 'context': {'records': [{'id': '1', 'status': 'failed'}]}},
                   history=False)
        stale = store.load()
        timestamps = {p: p.stat().st_mtime_ns for p in (store.path, store.changes_path)}
        subprocess.run([sys.executable, '-B', '-c',
                        'from src.session import SessionStore; import sys; '
                        's = SessionStore(sys.argv[1]); data = s.load(); '
                        'data["context"]["records"][0]["id"] = "2"; s.save(data, history=False)',
                        str(store.path)], cwd=Path(__file__).resolve().parents[1], check=True)
        for path, stamp in timestamps.items():
            os.utime(path, ns=(stamp, stamp))
        with self.assertRaises(StaleSessionError):
            store.save(stale, history=False, incremental=True)
        self.assertEqual(store.load()['context']['records'][0]['id'], '2')

    async def test_new_preserves_previous_branch_and_does_not_duplicate_completed_history(self):
        store = SessionStore(cwd=self.cwd)
        agent = self.agent(store)
        agent.messages.append({'role': 'user', 'content': 'Completed task'})
        agent.events.emit('run_finished')
        saved_id = agent.session_id
        handle_slash_command('/new', agent, store)
        self.assertNotEqual(saved_id, agent.session_id)
        self.assertEqual(store.load()['messages'], [])
        archive, = (store.path.parent / 'history').glob('*.json')
        self.assertEqual(SessionStore(str(archive)).load()['session_id'], saved_id)

    async def test_no_autosave_new_is_memory_only_in_both_composers(self):
        store = SessionStore(cwd=self.cwd)
        store.save({'session_id': 'old', 'messages': [{'role': 'user', 'content': 'Keep me'}]}, history=False)
        original = store.path.read_bytes()
        for full_screen in (False, True):
            with self.subTest(full_screen=full_screen), create_pipe_input() as terminal, \
                    create_app_session(input=terminal, output=DummyOutput()):
                agent = self.agent()
                agent.messages.append({'role': 'user', 'content': 'Clear only this'})
                runner = (run_tui(agent, store=store, autosave=False, handle_slash=handle_slash_command,
                                  current_permission_mode=current_permission_mode) if full_screen
                          else interactive_loop_v2(agent, store=store, autosave=False))
                app = asyncio.create_task(runner)
                try:
                    terminal.send_text('/new\r')
                    async with asyncio.timeout(5):
                        while agent.messages:
                            await asyncio.sleep(.01)
                    terminal.send_text('/exit\r')
                    await asyncio.wait_for(app, 5)
                finally:
                    if not app.done():
                        app.cancel()
                        await asyncio.gather(app, return_exceptions=True)
                self.assertEqual(store.path.read_bytes(), original)
                self.assertFalse((store.path.parent / 'history').exists())
        handle_slash_command('/save', agent, store, autosave=False)
        self.assertEqual(store.load()['session_id'], agent.session_id)

    async def test_terminal_run_has_one_final_save_with_or_without_bound_observer(self):
        for bound in (True, False):
            with self.subTest(bound=bound):
                store = SessionStore(cwd=self.cwd)
                agent = self.agent(store if bound else None)
                agent._run_one_turn = AsyncMock(return_value=False)
                ui = InteractiveController(agent, store, True, lambda: None)
                with patch.object(store, 'save', wraps=store.save) as save:
                    ui.submit('One request')
                    await ui._runner
                    self.assertEqual(save.call_count, 1)
                self.assertEqual(store.load()['messages'][0]['content'], 'One request')


if __name__ == '__main__':
    unittest.main()
