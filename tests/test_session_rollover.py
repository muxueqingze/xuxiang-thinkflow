"""Offline checks for CLI/SDK live checkpoints and explicit session switches."""
import asyncio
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
from src.session import SessionStore, StaleSessionError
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
