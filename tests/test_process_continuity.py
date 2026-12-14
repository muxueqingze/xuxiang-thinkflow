"""Local process receipts survive archival errors and late cancellation."""
import asyncio
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from src import Command
from src.agent_loop import AgentConfig, AgentLoop
from src.executor import ExecutionCancelled
from src.output_capture import OutputCapture
from src.output_store import OutputStore, _OutputWriter
from src.provider import ProviderConfig
from src.recall import recall_text
from src.security import SecurityPolicy
from src.usage_tracker import SessionUsage, TurnUsage


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_shell_output_decodes_multibyte_chunks_and_masks_the_archive(self):
        class Pipe:
            async def read(self, size):
                return stream.read(1)

        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tf-encoding-'))).resolve()
        store = OutputStore(root=root)
        cases = [('utf-8', 0, '申领清单-𠮷')]
        if os.name == 'nt':
            cases.extend([('cp936', 936, '申领清单-北馆'), ('gb18030', 54936, '申领清单-𠮷')])
        for encoding, page, name in cases:
            with self.subTest(encoding=encoding):
                stream = io.BytesIO(f'files\r\n{name}.txt 标记123\r\n'.encode(encoding))
                capture = OutputCapture(store, 200, ['标记123'])
                text, truncated = await capture.read(Pipe(), console_page=page)
                expected = f'files\r\n{name}.txt [REDACTED]\r\n'
                self.assertEqual((text, truncated), (expected, False))
                self.assertEqual(store.path_for(capture.ref).read_bytes(), expected.encode())

    @unittest.skipUnless(os.name == 'nt', 'Windows cmd stderr')
    async def test_shell_diagnostics_distinguish_utf8_from_the_active_console_page(self):
        class Pipe:
            async def read(self, size):
                return stream.read(1)

        store = OutputStore(root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())
        for encoding in ('utf-8', 'cp936'):
            stream = io.BytesIO(("'tail' 不是命令 隐藏123\r\n").encode(encoding))
            capture = OutputCapture(store, 200, ['隐藏123'])
            text, truncated = await capture.read(Pipe(), console_page=936, prefer_utf8=True)
            self.assertFalse(truncated)
            self.assertEqual(text, "'tail' 不是命令 [REDACTED]\r\n")
            self.assertEqual(store.path_for(capture.ref).read_bytes(), text.encode())

    async def test_small_chunks_keep_exact_unicode_tail_and_full_archive(self):
        class Pipe:
            def __init__(self, data):
                self.data = io.BytesIO(data)

            async def read(self, size):
                return self.data.read(79)

        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tf-tail-'))).resolve()
        store = OutputStore(root=root)
        for repeats in (1, 5000):
            raw = '台北𠮷\r\nitem=ok\n' * repeats
            capture = OutputCapture(store, 4001)
            preview, truncated = await capture.read(Pipe(raw.encode()))
            self.assertEqual(preview, raw[-4001:])
            self.assertEqual(truncated, len(raw) > 4001)
            self.assertEqual(capture.chars, len(raw))
            self.assertEqual(store.path_for(capture.ref).read_bytes(), raw.encode())


class ProcessReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tf-owned-'))).resolve()
        self.enterContext(patch.dict(os.environ, {'THINKFLOW_PYTHON': str(Path(sys.executable).resolve())}))
        self.agent = AgentLoop(AgentConfig(cwd=str(self.root),
            provider=ProviderConfig(base_url='https://offline.invalid', model='fixture'),
            security=SecurityPolicy(allowed_roots=[str(self.root)], approval_mode='approve_all',
                                    max_bash_output_chars=256)), event_sink=lambda _: None)
        self.addAsyncCleanup(self.agent.close)
        self.archive = self.root / 'outputs'
        self.agent.bind_output_store(self.archive)

    @unittest.skipUnless(os.name == 'nt', 'Windows cmd builtin')
    async def test_missing_pipeline_command_reports_readable_shell_error(self):
        name = "missing_thinkflow_program"
        result = await self.agent._execute_command(Command('1', 'bash', cmd=f'echo ok | {name}'))
        self.assertFalse(result.success)
        self.assertIn(name, result.stderr)
        self.assertNotIn("\ufffd", result.stderr)

    @unittest.skipUnless(os.name == 'nt', 'Windows cmd builtin')
    async def test_directory_listing_without_a_python_codepage_alias(self):
        import ctypes
        (self.root / 'file.txt').write_bytes(b'sample')
        with patch.object(ctypes.windll.kernel32, 'GetConsoleOutputCP', return_value=54936):
            result = await self.agent._execute_command(Command('1', 'bash', cmd='dir /b'))
        self.assertTrue(result.success, result.error)
        self.assertIn('file.txt', result.stdout)
        self.assertEqual(list(self.archive.glob('*.part')), [])

    @unittest.skipUnless(os.name == 'nt', 'Windows cmd builtin')
    async def test_windows_directory_listing_preserves_representable_names(self):
        import ctypes
        cp = ctypes.windll.kernel32.GetConsoleOutputCP()
        name = '申领清单-北馆.txt'
        try:
            name.encode("gb18030" if cp == 54936 else f'cp{cp}' if cp else 'oem')
        except (LookupError, UnicodeEncodeError):
            self.skipTest('Console code page cannot print this name')
        (self.root / name).write_bytes(b'sample')
        result = await self.agent._execute_command(Command('1', 'bash', cmd='dir /b'))
        self.assertTrue(result.success, result.error)
        self.assertIn(name, result.stdout)
        self.assertIn(name, self.agent.context.recall(result.output_refs['stdout']))

    async def test_partial_spool_failure_keeps_committed_effect_and_other_channel(self):
        write = _OutputWriter.write

        def fail_large(writer, text):
            if len(text) > 512:
                write(writer, text[:32])
                raise OSError('spool full')
            return write(writer, text)

        cmd = Command('1', 'python', cmd=(
            "from pathlib import Path\nimport sys\n"
            "with Path('committed').open('a') as f: f.write('X')\n"
            "sys.stdout.write('z' * 200000 + 'FINAL')\n"
            "sys.stderr.write('separate diagnostic')"))
        with patch.object(_OutputWriter, 'write', new=fail_large):
            result = await self.agent._execute_command(cmd)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.stdout, 'z' * 251 + 'FINAL')
        self.assertTrue(result.truncated)
        self.assertIn('stdout', result.archive_error)
        self.assertIn('spool full', self.agent._format_tool_result(result))
        self.assertIn('spool full', self.agent.context.records[-1].to_injection_string())
        self.assertEqual(result.output_refs, {'stderr': 'receipt:1:stderr'})
        self.assertIn('separate diagnostic', self.agent.context.recall('receipt:1:stderr'))
        self.assertEqual(list(self.archive.glob('*.part')), [])
        self.assertEqual(len(self.agent.outputs.entries), 1)
        replay = await self.agent._execute_command(cmd)
        self.assertIn('spool full', self.agent._format_tool_result(replay))
        self.assertEqual((self.root / 'committed').read_bytes(), b'X')
        record = self.agent.context.records[-1]
        record.injected = 1
        self.agent.context.compact_history(payload_budget=0)
        self.assertNotIn('stdout', record.output_refs)
        self.assertNotIn('receipt:1:stdout', self.agent.context.output_index)

    async def test_unavailable_archive_directory_cannot_erase_the_completed_command(self):
        blocked = self.root / 'occupied'
        blocked.write_bytes(b'ordinary file')
        self.agent.bind_output_store(blocked)
        result = await self.agent._execute_command(Command('1', 'python', cmd="print('ready')"))
        self.assertTrue(result.success)
        self.assertEqual(result.stdout.strip(), 'ready')
        self.assertIn('stdout', result.archive_error)
        self.assertFalse(result.truncated)
        self.assertEqual(result.output_refs, {})
        self.assertEqual(result.output_sizes["stdout"], len(result.stdout))
        self.assertNotIn("仅保留预览", self.agent._format_tool_result(result))
        record = self.agent.context.records[-1]
        self.assertNotIn("THINKFLOW TRUNCATED", record.to_injection_string())
        record.injected = 1
        self.agent.context.compact_history(payload_budget=0)
        self.assertEqual(record.output_refs, {})
        self.assertEqual(blocked.read_bytes(), b'ordinary file')

    async def test_failed_process_recalls_the_whole_stderr_through_its_error_reference(self):
        result = await self.agent._execute_command(Command("1", "python",
            cmd="import sys; sys.stderr.write('FIRST' + 'z' * 600 + 'LAST'); sys.exit(7)"))
        self.assertEqual(result.stderr, result.error)
        self.assertTrue(result.truncated)
        self.assertEqual(result.output_sizes["error"], 609)
        self.assertIn("FIRST", self.agent.context.recall("receipt:1:error"))
        self.assertEqual(len(self.agent.outputs.entries), 1)

    async def test_archive_commit_failure_preserves_the_real_nonzero_exit(self):
        code = "import sys\nsys.stderr.write('bad input')\nsys.exit(7)"
        with patch('src.output_store.os.fsync', side_effect=OSError('sync failed')):
            result = await self.agent._execute_command(Command('2', 'python', cmd=code))
        self.assertFalse(result.success)
        self.assertEqual((result.exit_code, result.error), (7, 'bad input'))
        self.assertIn('sync failed', result.archive_error)
        self.assertFalse(result.truncated)
        self.assertEqual(result.output_refs, {})
        self.assertEqual(list(self.archive.glob('*.part')), [])

    async def test_cancellation_during_exit_or_timeout_keeps_the_settled_receipt(self):
        stop = self.agent.executor._stop_process_tree
        for identifier, timeout in (('3', False), ('4', True)):
            with self.subTest(timeout=timeout):
                stopped, release = asyncio.Event(), asyncio.Event()

                async def finishing(proc):
                    await stop(proc)
                    stopped.set()
                    await release.wait()

                code = "import time\nprint('LAST_LINE', flush=True)"
                if timeout:
                    code += "\ntime.sleep(15)"
                self.agent.executor.security.bash_timeout_seconds = 1 if timeout else 5
                with patch.object(self.agent.executor, '_stop_process_tree', new=finishing):
                    task = asyncio.create_task(self.agent._execute_command(Command(identifier, 'python', cmd=code)))
                    try:
                        await asyncio.wait_for(stopped.wait(), 5)
                        task.cancel()
                        await asyncio.sleep(0)
                        task.cancel()
                    finally:
                        release.set()
                    with self.assertRaises(ExecutionCancelled) as raised:
                        await asyncio.wait_for(task, 5)
                result = raised.exception.result
                self.assertEqual(result.timed_out, timeout)
                self.assertEqual(result.success, not timeout)
                self.assertIsNotNone(result.exit_code)
                record = self.agent.context.records[-1]
                self.assertEqual(record.status, 'failed' if timeout else 'success')
                self.assertIn('LAST_LINE', self.agent.context.recall(record.output_refs['stdout']))


class RecallAndUsageTests(unittest.TestCase):
    def test_literal_match_takes_precedence_over_context_and_embedded_newlines(self):
        query = 'CHECK FAILED\r\n  expected='
        text = 'A' * 65532 + query + '11 actual=12\r\nnext'
        for limit, expected in ((len(query), query), (160, query + '11 actual=12')):
            reply = recall_text(io.StringIO(text, newline=''), len(text), 'receipt:1:stderr',
                                'output', 0, limit, query)
            body = reply.split('\n', 1)[1].split('\n[Continue search:', 1)[0]
            self.assertIn(expected, body)
            self.assertLessEqual(len(body), limit)
            self.assertIn(f'offset={65532 + len(query)} ', reply)

    def test_legacy_duration_carries_forward_once_across_resumes(self):
        usage = SessionUsage.from_dict({'elapsed': 135, 'turns': [{'turn': 1, 'prompt_tokens': 120}]})
        with patch('src.usage_tracker.time.perf_counter', side_effect=[10, 14, 50, 52]):
            for expected in (139, 141):
                usage.start_run()
                usage.finish_run()
                usage = SessionUsage.from_dict(usage.to_dict())
                self.assertEqual(usage.elapsed, expected)
        modern = {'elapsed': 4, 'runs': [{'start_time': 10, 'end_time': 14, 'elapsed': 4}]}
        self.assertEqual(SessionUsage.from_dict(modern).elapsed, 4)

    def test_partial_reasoning_never_presents_negative_text_usage(self):
        turn = TurnUsage(turn=1, http_attempts=1, successful_responses=1)
        turn.observe_usage({'prompt_tokens': 10, 'completion_tokens_details': {'reasoning_tokens': 8}})
        self.assertFalse(turn.usage_reported)
        self.assertEqual((turn.reasoning_tokens, turn.text_tokens), (8, 0))
        old = {**turn.to_dict(), 'text_tokens': -8}
        self.assertEqual(SessionUsage.from_dict({'turns': [old]}).total_text_tokens, 0)
        turn.observe_usage({'completion_tokens': 11}, final=True)
        self.assertTrue(turn.usage_reported)
        self.assertEqual((turn.reasoning_tokens, turn.text_tokens), (8, 3))
