"""Interpreter selection and opt-in checks against the actual desktop Python bundle."""
import asyncio
from contextlib import ExitStack
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.agent_loop import AgentConfig, AgentLoop
from src.executor import Executor, ExecutionCancelled, ExecutionResult
from src.parser import StreamingParser
from src.process_owner import spawn_owned
from src.security import SecurityPolicy
from src.session import SessionStore


class PythonSelection(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which('node'), 'npm launcher requires Node.js')
    def test_postinstall_uses_unactivated_interpreter_site_policy(self):
        from venv import EnvBuilder

        script = Path(__file__).resolve().parents[1] / 'scripts' / 'npm-postinstall.js'
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            venv = work / 'unactivated'
            EnvBuilder(with_pip=False).create(venv)
            python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
            # Observe pip arguments in the selected interpreter, without installing a package.
            (work / 'pip.py').write_text(
                'import json, sys\nprint(json.dumps([sys.prefix, sys.argv[1:]]))\n', encoding='utf8')
            env = {**os.environ, 'THINKFLOW_PYTHON': str(python), 'THINKFLOW_SKIP_PY_DEPS': '0',
                   'THINKFLOW_PIP_USER': '1', 'PIP_NO_INDEX': '1'}
            env.pop('VIRTUAL_ENV', None)
            env.pop('PYTHONSAFEPATH', None)
            result = subprocess.check_output(['node', script], cwd=work, env=env, timeout=20)
            prefix, args = json.loads(result.splitlines()[-1])
            self.assertEqual(Path(prefix).resolve(), venv.resolve())
            self.assertEqual(args, ['install', '-r', str(script.parents[1] / 'requirements.txt')])

    async def test_source_frozen_and_explicit_interpreters(self):
        executor = Executor()
        self.addCleanup(executor.close)
        frozen_executable = str(Path('bundle').resolve() / 'thinkflow-service.exe')
        bundled = Path(frozen_executable).parent / 'python'
        for frozen, configured, expected in (
            (False, '', [frozen_executable, '-X', 'utf8', '-']),
            (True, '', [str(bundled / 'python.exe'), '-X', 'utf8', str(bundled / 'thinkflow_stdin.py')]),
            (False, 'chosen-python', ['chosen-python', '-X', 'utf8', '-']),
            (True, 'chosen-python', ['chosen-python', '-X', 'utf8', '-']),
        ):
            with self.subTest(frozen=frozen, configured=configured), \
                    patch.object(sys, 'frozen', frozen, create=True), \
                    patch.object(sys, 'executable', frozen_executable), \
                    patch.dict(os.environ, {'THINKFLOW_PYTHON': configured}), \
                    patch.object(executor, '_run_process', new_callable=AsyncMock) as run:
                run.return_value = ExecutionResult(True)
                await executor.python('print(42)')
                run.assert_awaited_once_with(expected, shell=False, tool='python', stdin='print(42)', cwd=None)

    async def test_source_uses_current_environment_without_python_on_path(self):
        with tempfile.TemporaryDirectory() as workspace:
            executor = Executor(workspace)
            self.addCleanup(executor.close)
            executor.request_text = {'request:1': 'input'}.__getitem__
            environment = os.environ.copy()
            environment.pop('THINKFLOW_PYTHON', None)
            environment['PATH'] = workspace
            code = 'import json, sys; print(json.dumps([sys.executable, sys.prefix, sys.stdin.read()]))'
            with patch.dict(os.environ, environment, clear=True), \
                    patch.object(sys, 'frozen', False, create=True):
                for ref, stdin in ((None, ''), ('request:1', 'input')):
                    with self.subTest(ref=ref):
                        result = await executor.python(code, ref=ref)
                        self.assertTrue(result.success, result.error)
                        executable, prefix, actual_stdin = json.loads(result.stdout)
                        self.assertEqual(os.path.normpath(executable), os.path.normpath(sys.executable))
                        self.assertEqual(prefix, sys.prefix)
                        self.assertEqual(actual_stdin, stdin)


RUNTIME = os.environ.get('THINKFLOW_TEST_PYTHON_RUNTIME')


class PythonRequestInput(unittest.IsolatedAsyncioTestCase):
    async def test_original_and_frozen_stdin_after_resume_and_receipt_replay(self):
        with tempfile.TemporaryDirectory() as workspace:
            config = AgentConfig(cwd=workspace)
            store = SessionStore(str(Path(workspace) / 'session.json'))
            original = '头🐈\r\n' * 12000 + '票价=13\r\0尾'
            frozen = original + '\r\n[附录]\n甲\r'
            code = 'import hashlib, sys\nprint(hashlib.sha256(sys.stdin.read().encode()).hexdigest())'
            agent = AgentLoop(config, event_sink=lambda _: None)
            try:
                agent.conversation.record_request(0, original, frozen)
                store.save(agent.to_snapshot())
            finally:
                await agent.close()
            agent = AgentLoop(config, event_sink=lambda _: None)
            try:
                agent.load_snapshot(store.load())
                command = StreamingParser(allow_legacy_tags=False).feed(
                    f'<tf-python id="1" ref="request:1">{code}</tf-python>')[0]
                args = {'code': code, 'ref': 'request:1:input'}
                with patch('src.executor.spawn_owned', wraps=spawn_owned) as spawn:
                    plain = await agent._execute_command(command)
                    expanded = await agent._execute_traditional_result('python', args, tool_id='frozen')
                    for result, expected in ((plain, original), (expanded, frozen)):
                        self.assertTrue(result.success, result.error)
                        self.assertEqual(result.stdout.strip(), hashlib.sha256(expected.encode()).hexdigest())
                    self.assertEqual(spawn.await_count, 2)
                    self.assertTrue(all(call.kwargs['shell'] is False for call in spawn.await_args_list))
                    replay = await agent._execute_command(command)
                    self.assertEqual(replay.stdout, plain.stdout)
                    command.ref = args['ref']
                    conflict = await agent._execute_command(command)
                    self.assertIn('conflicts', conflict.error)
                    self.assertEqual(spawn.await_count, 2)
            finally:
                await agent.close()

    async def test_invalid_reference_rejected_before_starting_python(self):
        with tempfile.TemporaryDirectory() as workspace:
            agent = AgentLoop(AgentConfig(cwd=workspace), event_sink=lambda _: None)
            try:
                agent.conversation.record_request(0, 'plain', 'plain')
                with patch('src.executor.spawn_owned', new_callable=AsyncMock) as spawn:
                    for ref in (None, '', 'request:0', 'request:1:input', 'request:2'):
                        with self.subTest(ref=ref):
                            args = {'code': 'print(42)', 'ref': ref}
                            result = await agent._execute_traditional_result('python', args, tool_id=f'id-{ref}')
                            self.assertFalse(result.success)
                            direct = await agent.tool_registry.execute('python', args)
                            self.assertFalse(direct.success)
                    spawn.assert_not_awaited()
            finally:
                await agent.close()


@unittest.skipUnless(RUNTIME and os.name == 'nt', 'set THINKFLOW_TEST_PYTHON_RUNTIME to a built backend/python directory')
class BundledPython(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.runtime = Path(RUNTIME).resolve()
        self.host_python = sys.executable
        temporary = tempfile.TemporaryDirectory(prefix='workspace-', dir=self.runtime.parent.parent)
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.executor = Executor(str(self.workspace), security=SecurityPolicy(
            allowed_roots=[str(self.workspace)], max_bash_output_chars=100))
        self.addCleanup(self.executor.close)
        stack = self.enterContext(ExitStack())
        stack.enter_context(patch.object(sys, 'frozen', True, create=True))
        stack.enter_context(patch.object(sys, 'executable', str(self.runtime.parent / 'thinkflow-service.exe')))
        clean_env = os.environ.copy()
        for name in ('THINKFLOW_PYTHON', 'PYTHONHOME', 'PYTHONPATH'):
            clean_env.pop(name, None)
        clean_env['PATH'] = os.pathsep.join([os.path.join(os.environ['SystemRoot'], 'System32'), os.environ['SystemRoot']])
        stack.enter_context(patch.dict(os.environ, clean_env, clear=True))

    async def test_packaged_plugin_imports_sibling_module_and_receives_json(self):
        from src.interfaces import ExternalInterfaces, InterfaceConfig
        from src.plugins import load_plugins

        folder = self.workspace / "插件"
        folder.mkdir()
        (folder / "sibling.py").write_text('label = "本地"\n', encoding="utf-8")
        (folder / "main.py").write_text(
            'import json, sys, sibling\nprint(sibling.label, sys.argv[1], json.load(sys.stdin)["note"])\n',
            encoding="utf-8")
        manifest = {"api_version": 1, "name": "fixture", "tools": [{
            "name": "note", "command": ["python", "./main.py", "参数"], "description": "fixture",
            "parameters": {"type": "object"}}]}
        (folder / "thinkflow-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        plugin, = load_plugins([str(folder)], str(self.workspace))
        interfaces = ExternalInterfaces(InterfaceConfig(), str(self.workspace), executor=self.executor)
        result = await interfaces.run_custom_tool(plugin.tools[0], {"note": "中文"})
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.stdout.strip(), "本地 参数 中文")

    async def test_stdlib_utf8_stdin_and_workspace_import(self):
        (self.workspace / 'local_module.py').write_text('value = "工作区"\n', encoding='utf8')
        result = await self.executor.python('''from __future__ import annotations
import csv, io, json, sqlite3, statistics, pathlib, ssl, hashlib, bz2, lzma, ctypes
import sys, os, __main__, local_module
assert statistics.mean([1, 2, 3]) == 2
assert list(csv.reader(io.StringIO("a,b\\n1,2")))[1] == ["1", "2"]
assert sqlite3.connect(":memory:").execute("select 42").fetchone()[0] == 42
assert lzma.decompress(lzma.compress(b"hello")) == b"hello"
assert bz2.decompress(bz2.compress(b"hello")) == b"hello"
assert sys.argv == ["-"] and __file__ == "<stdin>"
assert __main__.__dict__ is globals()
assert sys.flags.isolated and sys.flags.utf8_mode
assert pathlib.Path.cwd().name.startswith("workspace-")
pathlib.Path("中文.txt").write_text(local_module.value)
assert pathlib.Path("中文.txt").read_text() == "工作区"
pathlib.Path("child").mkdir()
pathlib.Path("child/after_chdir.py").write_text("value = 42")
os.chdir("child")
import after_chdir
assert after_chdir.value == 42
print("中文输入输出:" + local_module.value)
print(json.dumps({"executable": sys.executable, "pid": os.getpid()}))
''')
        self.assertTrue(result.success, result.error)
        output = self.executor.outputs.recall(result.output_refs['stdout'])
        self.assertIn('中文输入输出:工作区', output)
        details = json.loads(output.splitlines()[-1])
        self.assertEqual(Path(details['executable']), self.runtime / 'python.exe')
        self.assertNotEqual(details['pid'], os.getpid())

    async def test_request_ref_keeps_exact_stdin_and_workspace_import(self):
        original = '中文\r\n\0🐈\r尾'
        (self.workspace / 'local_module.py').write_text('value = 42\n', encoding='utf8')
        self.executor.request_text = {'request:1': original}.__getitem__
        result = await self.executor.python(
            'import sys, local_module\nassert local_module.value == 42\n'
            'assert sys.argv == ["-"] and __file__ == "<stdin>"\n'
            'print(sys.stdin.read().encode().hex())', ref='request:1')
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.stdout.strip(), original.encode().hex())

    async def test_explicit_override_uses_chosen_interpreter(self):
        with patch.dict(os.environ, {'THINKFLOW_PYTHON': self.host_python}):
            result = await self.executor.python('import sys; print(sys.executable); print("显式覆盖")')
        self.assertTrue(result.success, result.error)
        output = self.executor.outputs.recall(result.output_refs['stdout'])
        self.assertIn(self.host_python, output)
        self.assertIn('显式覆盖', output)

    async def test_nonzero_output_and_traceback(self):
        result = await self.executor.python('import sys\nprint("x" * 500 + "输出尾部")\nprint("错误输出", file=sys.stderr)\nsys.exit(7)')
        self.assertFalse(result.success)
        self.assertEqual(result.exit_code, 7)
        self.assertTrue(result.truncated)
        self.assertTrue(result.stdout.rstrip().endswith('输出尾部'))
        self.assertEqual(result.stderr.strip(), '错误输出')
        self.assertEqual(len(self.executor.outputs.path_for(result.output_refs['stdout']).read_text(encoding='utf8').strip()), 504)
        traceback = await self.executor.python('raise ValueError("中文异常")')
        self.assertEqual(traceback.exit_code, 1)
        self.assertIn('中文异常', traceback.stderr)
        self.assertIn('<stdin>', self.executor.outputs.recall(traceback.output_refs['stderr']))

    async def test_cancel_stops_process_and_retains_output(self):
        task = asyncio.create_task(self.executor.python('''import pathlib, time, sys
print("取消前输出", flush=True)
pathlib.Path("ready").touch()
time.sleep(0.5)
pathlib.Path("late").touch()
time.sleep(30)
'''))
        try:
            async with asyncio.timeout(5):
                while not (self.workspace / 'ready').exists():
                    await asyncio.sleep(.01)
            task.cancel()
            with self.assertRaises(ExecutionCancelled) as raised:
                await task
            self.assertEqual(raised.exception.result.status_str, 'cancelled')
            self.assertIn('取消前输出', raised.exception.result.stdout)
            await asyncio.sleep(.6)
            self.assertFalse((self.workspace / 'late').exists())
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


if __name__ == '__main__':
    unittest.main()
