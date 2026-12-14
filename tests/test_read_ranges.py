"""Read the needed code, edit it exactly, and keep the rest of the file intact."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
import secrets
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent_loop import AgentConfig, AgentLoop
from src.changes import ChangeStore, content_revision
from src.executor import Executor
from src.parser import Command
from src.provider import ProviderConfig
from src.security import SecurityPolicy
from src.session import SessionStore
from tests.stream_fixtures import EventStream, block_events, finish, text_stream


class ReadRangeTests(unittest.IsolatedAsyncioTestCase):
    async def test_masked_page_preserves_other_pages_at_the_same_revision(self):
        for queued in (False, True):
            name = f"page{queued}.txt"
            self.seed('first\npassword=demo-literal\nlast\n', name)
            await self.executor.read(name, offset=1, limit=1, defer_until_feedback="a" if queued else None)
            hidden = await self.executor.read(name, offset=2, limit=1, defer_until_feedback="b" if queued else None)
            self.assertNotIn("demo-literal", hidden.content)
            if queued:
                self.executor.deliver_read_feedback({"a", "b"})
            changed = await self.command("edit", name, old_text="first", new_text="updated")
            self.assertTrue(changed.success, changed.error)
            for unknown in ("last", "demo-literal"):
                denied = await self.command("edit", name, old_text=unknown, new_text="x")
                self.assertIn("read_required", denied.error)

    async def test_python_partial_code_uses_the_same_syntax_and_never_grants_the_outside(self):
        source = ("def lookup(db, token: str):\n    token = normalize(token)\n"
                  "    return db.execute('SELECT * FROM t WHERE token = ?', (token,))\n")
        self.seed(source, 'lookup.py')
        page = await self.executor.read("lookup.py", offset=1, limit=2)
        self.assertEqual(page.content, "".join(source.splitlines(True)[:2]))
        self.assertFalse(page.revision)
        changed = await self.command("edit", "lookup.py", old_text="normalize", new_text="clean")
        self.assertTrue(changed.success, changed.error)
        outside = await self.command("edit", "lookup.py", old_text="SELECT", new_text="other")
        self.assertIn("read_required", outside.error)

    async def test_python_comparisons_local_names_and_parameter_defaults_stay_distinct(self):
        source = ("def handle(token: str | None = None):\n    raw = get_raw()\n    token = raw\n"
                  "    if token == expected:\n        return {'token': token}\n")
        self.seed(source, "symbols.py")
        self.assertEqual((await self.executor.read("symbols.py")).content, source)
        bad = 'def handle(token: str | None = "invented-literal"):\n    return token\n'
        self.seed(bad, "symbols.py")
        page = await self.executor.read("symbols.py", offset=1, limit=1)
        self.assertNotIn("invented-literal", page.content)
        self.assertFalse(page.revision)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='thinkflow-read-ranges-')
        self.root = Path(self.temp.name).resolve()
        self.executor = Executor(cwd=str(self.root))
        self.counter = 0

    def tearDown(self):
        self.executor.close()
        self.temp.cleanup()
        self.assertFalse(self.root.exists())

    def seed(self, content, path='source.txt'):
        target = self.root / path
        target.write_bytes(content.encode('utf-8'))
        return target

    async def command(self, tool, path='source.txt', **kwargs):
        self.counter += 1
        return await self.executor.execute(Command(str(self.counter), tool, path=path, **kwargs))

    async def edit(self, old_text, new_text, **kwargs):
        result = await self.command('edit', old_text=old_text, new_text=new_text, **kwargs)
        self.assertTrue(result.success, result.error)
        return result

    async def test_python_parameter_and_bound_query_are_code_not_credentials(self):
        lines = ("label = '前\u2028后'\r\n"
                 "def lookup(db, token: str, name: str):\r\n"
                 "    token = normalize(token, 'token')\r\n"
                 "    row = db.execute('SELECT * FROM jobs WHERE token = ? AND name = ?', (token, name))\r\n"
                 "    return {'工作': name, 'token': row['token']}\r\n")
        path = self.seed(lines, 'jobs.py')
        result = await self.executor.read('jobs.py')
        self.assertEqual(result.content, lines)
        self.assertEqual(result.revision, content_revision(path.read_bytes()))
        self.assertEqual(self.executor.inspect_text('jobs.py')[1], lines)
        updated = await self.command("edit", "jobs.py", old_text="normalize(token,", new_text="trim(token,")
        self.assertTrue(updated.success, updated.error)
        self.assertIn("trim(token,", path.read_text(encoding="utf-8"))

    async def test_python_literals_and_prose_keep_their_masks(self):
        for filename, source in (
            ("jobs.py", "def run(token: str = 'demo-literal'):\n    return token\n"),
            ("jobs.py", 'token: bytes = b"demo-literal"\n'),
            ("jobs.py", "password: str = r'demo-literal'\n"),
            ("demo.py", 'password = "demo-literal"\n'),
            ("jobs.py", "def run(token: str):\n    # token=demo-literal\n    return token\n"),
            ("query.py", 'db.execute("SELECT * FROM jobs WHERE token = demo-literal AND id = ?", (i,))\n'),
            ("doc.py", "doc = '''\ntoken=demo-literal\n'''\n"),
            ("notes.md", 'token: demo-literal\n'),
            ("demo.py", "def run(:\n    password='demo-literal'\n"),
        ):
            with self.subTest(filename=filename, source=source):
                self.seed(source, filename)
                result = await self.executor.read(filename)
                self.assertNotIn("demo-literal", result.content)
                self.assertIn("[REDACTED]", result.content)
                self.assertFalse(result.revision)
                refused = await self.command('write', filename, content='overwrite')
                self.assertIn('read_required', refused.error)

    async def test_masked_reread_preserves_existing_proof_only_for_the_same_bytes(self):
        source = 'def demo():\n    record(token="sample-key")\n    return 1\n'
        written = await self.command("write", "work.py", content=source)
        self.assertTrue(written.success)
        first = await self.executor.read("work.py")
        self.assertNotIn("sample-key", first.content)
        self.assertFalse(first.revision)
        old = '    record(token="sample-key")\n    return 1'
        new = old[:-1] + "2"
        edited = await self.command("edit", "work.py", old_text=old, new_text=new)
        self.assertTrue(edited.success, edited.error)
        path = self.root / "work.py"
        path.write_bytes(source.replace("sample-key", "peer-value").encode())
        second = await self.executor.read("work.py")
        self.assertNotIn("peer-value", second.content)
        refused = await self.command("edit", "work.py", old_text="peer-value", new_text="overwritten")
        self.assertIn("read_required", refused.error)
        self.assertIn("peer-value", path.read_text(encoding="utf8"))
        path.write_bytes(source.replace(old, new).encode())
        refused = await self.command("write", "work.py", content="outdated")
        self.assertFalse(refused.success)

    async def test_masked_lines_partition_an_acknowledged_read_after_restart(self):
        original = '状态 = draft\r\npassword="private-example"\r\nvalue = 7\r\n'
        path = self.seed(original)
        result = await self.executor.read('source.txt', defer_until_feedback="page")
        self.assertNotIn("private-example", result.content)
        self.assertFalse(result.revision)
        pending = json.loads(json.dumps(self.executor.snapshot_read_baselines()))
        self.assertNotIn("private-example", str(pending))
        self.executor.restore_read_baselines(pending)
        refused = await self.command("edit", old_text="draft", new_text="out")
        self.assertIn("read_required", refused.error)
        self.executor.deliver_read_feedback({"page"})
        await self.edit("draft", "已完成")
        await self.edit("value = 7", "value = 42")
        for old in ('private-example', 'password=', '已完成\r\npassword'):
            refused = await self.command("edit", old_text=old, new_text="out")
            self.assertIn("read_required", refused.error)
        self.assertIn('read_required', (await self.command("write", content="all")).error)
        self.assertEqual(path.read_bytes(), original.replace('draft', '已完成').replace('7', '42').encode())

    async def test_lost_or_clipped_masked_result_never_authorizes_the_tail(self):
        text = 'before\npassword=opaque\non-the-last-line'
        self.seed(text)
        await self.executor.read('source.txt', defer_until_feedback='drop')
        self.executor.deliver_read_feedback(set())
        self.executor.max_read_chars = 24
        result = await self.executor.read('source.txt')
        self.assertTrue(result.truncated)
        refused = await self.command('edit', old_text='last-line', new_text='tail')
        self.assertIn('read_required', refused.error)

    async def test_disjoint_reads_support_sequential_exact_edits_without_full_write_grant(self):
        original = 'untouched header\r\nfirst 中文 = 1\r\nunseen gap\r\nsecond = 2\r\nuntouched tail'
        path = self.seed(original)
        for line in (2, 4):
            read = await self.executor.read('source.txt', offset=line, limit=1)
            self.assertTrue(read.success, read.error)
            self.assertFalse(read.truncated)
            self.assertEqual(read.revision, '')
            self.assertIn(f'Lines {line}-{line} of 5', read.read_note)
        await self.edit('first 中文 = 1', 'first 中文 = 100\r\nextra = 9')
        await self.edit('second = 2', 'second = 3')
        await self.edit('extra = 9\r\n', '')
        expected = original.replace('first 中文 = 1', 'first 中文 = 100').replace('second = 2', 'second = 3')
        self.assertEqual(path.read_bytes(), expected.encode())
        self.seed('copy source', 'copy.txt')
        for tool, kwargs in (('write', {'content': 'replacement'}), ('append', {'content': 'tail'}),
                             ('touch', {}), ('copy', {'path': 'copy.txt', 'dest': 'source.txt'})):
            with self.subTest(tool=tool):
                result = await self.command(tool, **kwargs)
                self.assertIn('read_required', result.error)
        self.assertEqual(path.read_bytes(), expected.encode())

    async def test_adjacent_ranges_merge_but_gaps_and_duplicate_text_remain_uneditable(self):
        path = self.seed('first\nsecond\nthird\nlast\n')
        await self.executor.read('source.txt', offset=1, limit=1)
        await self.executor.read('source.txt', offset=3, limit=1)
        refused = await self.command('edit', old_text='first\nsecond\nthird', new_text='combined')
        self.assertIn('read_required', refused.error)
        await self.executor.read('source.txt', offset=2, limit=1)
        await self.edit('first\nsecond\nthird', 'combined')
        self.assertEqual(path.read_text(), 'combined\nlast\n')
        path.write_bytes(b'duplicate\nspacer\nduplicate\n')
        await self.executor.read('source.txt', offset=1, limit=1)
        refused = await self.command('edit', old_text='duplicate', new_text='unique')
        self.assertIn('唯一', refused.error)
        self.assertEqual(path.read_bytes(), b'duplicate\nspacer\nduplicate\n')
        path.write_bytes(b'ababab\nUNSEEN')
        await self.executor.read('source.txt', offset=1, limit=1)
        refused = await self.command('edit', old_text='abab', new_text='EDIT')
        self.assertIn('唯一', refused.error)
        self.assertEqual(path.read_bytes(), b'ababab\nUNSEEN')

    async def test_changed_version_replaces_observations_even_when_size_and_mtime_match(self):
        path = self.seed('head\nfirst\nlast\n')
        await self.executor.read('source.txt', offset=1, limit=2)
        info = path.stat()
        path.write_bytes(b'head\nother\nlast\n')
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        refused = await self.command('edit', old_text='head', new_text='HEAD')
        self.assertIn('revision_conflict', refused.error)
        await self.executor.read('source.txt', offset=3, limit=1)
        refused = await self.command('edit', old_text='head', new_text='HEAD')
        self.assertIn('read_required', refused.error)
        await self.edit('last', 'LAST')
        self.assertEqual(path.read_bytes(), b'head\nother\nLAST\n')

    async def test_partial_read_keeps_matching_full_baseline_and_new_full_read_restores_it(self):
        path = self.seed('first\nsecond\n')
        full = await self.executor.read('source.txt')
        self.assertEqual(full.revision, content_revision(path.read_bytes()))
        await self.executor.read('source.txt', offset=2, limit=1)
        self.assertTrue((await self.command('append', content='third\n')).success)
        path.write_bytes(b'external\nsecond\n')
        await self.executor.read('source.txt', offset=2, limit=1)
        self.assertIn('read_required', (await self.command('write', content='replacement')).error)
        await self.executor.read('source.txt', offset=1, limit=2)
        self.assertTrue((await self.command('write', content='replacement')).success)

    async def test_clipped_and_redacted_views_only_authorize_actual_unredacted_characters(self):
        path = self.seed('header\n中文abcd\nlast')
        self.executor.max_read_chars = 3
        result = await self.executor.read('source.txt', offset=2, limit=1)
        self.assertEqual(result.content, '中文a')
        self.assertTrue(result.truncated)
        self.assertIn('Line 2 clipped', result.read_note)
        self.assertNotIn('read offset=2', result.read_note)
        refused = await self.command('edit', old_text='中文abcd', new_text='full')
        self.assertIn('read_required', refused.error)
        await self.edit('中文a', '看过')
        self.assertEqual(path.read_bytes(), 'header\n看过bcd\nlast'.encode())
        self.executor.max_read_chars = 200000
        path.write_bytes(b'header\npassword=fixture-secret\nlast')
        result = await self.executor.read('source.txt', offset=2, limit=1)
        self.assertIn('[REDACTED]', result.content)
        refused = await self.command('edit', old_text='password=fixture-secret', new_text='changed')
        self.assertIn('read_required', refused.error)

    async def test_range_bounds_empty_file_and_large_file_tail(self):
        self.seed('')
        result = await self.executor.read('source.txt', offset=1, limit=1)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.content, '')
        for arguments in ({'offset': 0}, {'offset': True}, {'limit': 0}, {'limit': '1'}, {'offset': 2}):
            with self.subTest(arguments=arguments):
                self.assertFalse((await self.executor.read('source.txt', **arguments)).success)
        self.seed('x' * (8 * 1024 * 1024 + 1) + '\nTARGET 中文')
        result = await self.executor.read('source.txt', offset=2, limit=1)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.content, 'TARGET 中文')
        self.assertEqual(result.read_note, '[Lines 2-2 of 2]')

    async def test_unconfirmed_change_and_revert_require_a_fresh_range(self):
        store = ChangeStore(self.root / 'private', self.root)
        self.executor.set_change_store(store)
        path = self.seed('head\nfirst\ntail')
        await self.executor.read('source.txt', offset=2, limit=1)
        with patch.object(store, 'complete', side_effect=OSError('receipt fault')):
            result = await self.command('edit', old_text='first', new_text='second')
        self.assertEqual(result.status, 'unknown')
        self.assertEqual(path.read_bytes(), b'head\nsecond\ntail')
        self.assertIn('revision_conflict', (await self.command('edit', old_text='second', new_text='third')).error)
        await self.executor.read('source.txt', offset=2, limit=1)
        changed = await self.edit('second', 'third')
        store.revert(changed.change_id, content_revision(path.read_bytes()))
        refused = await self.command('edit', old_text='second', new_text='fourth')
        self.assertIn('revision_conflict', refused.error)

    async def test_same_response_read_cannot_grant_an_unseen_file_until_feedback(self):
        original = secrets.token_hex(32)
        path = self.seed(original)
        agent = AgentLoop(AgentConfig(cwd=str(self.root), provider=ProviderConfig(
            base_url='https://example.test', model='fixture', api_key='', enable_native_tools=False)),
            event_sink=lambda event: None)
        requests = []

        def receive(request):
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 1:
                self.assertNotIn(original, str(body))
                text = ('<tf-read id="1" path="source.txt" />'
                        '<tf-write id="2" path="source.txt">blind</tf-write>')
            else:
                self.assertEqual(len(requests), 2)
                self.assertIn(original, str(body))
                self.assertEqual(path.read_text(), original)
                text = ('<tf-write id="3" path="source.txt">updated</tf-write>'
                        '<tf-read id="4" path="source.txt" />'
                        '<tf-append id="5" path="source.txt">!</tf-append>Done.')
            return httpx.Response(200, stream=text_stream(text))

        try:
            await agent.client.aclose()
            agent.client = httpx.AsyncClient(base_url='https://example.test', transport=httpx.MockTransport(receive))
            self.assertTrue(await agent._run_one_turn())
            self.assertEqual(path.read_text(), original)
            self.assertIn('read_required', agent.context.records[-1].error)
            await agent._run_one_turn()
            self.assertEqual(path.read_text(), 'updated!')
            self.assertEqual([r.status for r in agent.context.records],
                             ['success', 'conflict', 'success', 'success', 'success'])
            self.assertEqual(len(requests), 2)
        finally:
            await agent.close()

    async def test_failed_cancelled_and_compacted_requests_cannot_deliver_a_read(self):
        secret = secrets.token_hex(32)
        original = ('untouched line\n' * 500) + secret + ('\nlast line' * 500)
        path = self.seed(original)
        agent = AgentLoop(AgentConfig(cwd=str(self.root), max_retries=0, provider=ProviderConfig(
            base_url='https://example.test', model='fixture', api_key='', enable_native_tools=False)),
            event_sink=lambda event: None)
        requests = []
        waiting = asyncio.Event()

        async def receive(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return httpx.Response(200, stream=text_stream('<tf-read id="1" path="source.txt" need_result="true" />'))
            if len(requests) == 2:
                return httpx.Response(503, text='try later')
            if len(requests) == 3:
                waiting.set()
                await asyncio.Event().wait()
            self.assertNotIn(secret, str(requests[-1]))
            return httpx.Response(200, stream=text_stream('<tf-write id="2" path="source.txt">blind</tf-write>'))

        try:
            await agent.client.aclose()
            agent.client = httpx.AsyncClient(base_url='https://example.test', transport=httpx.MockTransport(receive))
            self.assertTrue(await agent._run_one_turn())
            self.assertFalse(await agent._run_one_turn())
            self.assertIn(secret, str(requests[-1]))
            retry = asyncio.create_task(agent._run_one_turn())
            await asyncio.wait_for(waiting.wait(), 2)
            retry.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await retry
            refused = await agent.executor.execute(Command('probe', 'write', path='source.txt', content='blind'))
            self.assertIn('read_required', refused.error)
            agent.messages.append({'role': 'user', 'content': 'Continue.'})
            agent.config.compaction.keep_recent_messages = 1
            agent.config.compaction.keep_recent_tokens = 0
            self.assertTrue(agent.compact(force=True).changed)
            self.assertTrue(await agent._run_one_turn())
            self.assertIn('read_required', agent.context.records[-1].error)
            self.assertEqual(path.read_text(), original)
        finally:
            await agent.close()

    async def test_pending_full_read_does_not_broaden_later_edit_or_attachment(self):
        path = self.seed('one\ntwo\nthree\n')
        await self.executor.read('source.txt', offset=1, limit=1)
        await self.executor.read('source.txt', defer_until_feedback='full')
        await self.edit('one', 'ONE')
        self.executor.deliver_read_feedback({'full'})
        self.assertIn('read_required', (await self.command('write', content='blind')).error)
        await self.edit('ONE', 'One')
        await self.executor.read('source.txt', defer_until_feedback='older')
        path.write_bytes(b'new attachment')
        self.executor.grant_read_revision(str(path), content_revision(path.read_bytes()))
        self.executor.deliver_read_feedback({'older'})
        self.assertTrue((await self.command('write', content='confirmed')).success)

    async def test_direct_registry_read_grants_its_caller_the_returned_version(self):
        path = self.seed('original')
        agent = AgentLoop(AgentConfig(cwd=str(self.root)), event_sink=lambda event: None)
        try:
            for options in ({}, {'call_id': 'sdk-read'}):
                path.write_text('original', encoding='utf-8')
                read = await agent.tool_registry.execute('read', {'path': 'source.txt'}, **options)
                self.assertEqual(read.content, 'original')
                write = await agent.tool_registry.execute('write', {'path': 'source.txt', 'content': 'updated'})
                self.assertTrue(write.success, write.error)
                self.assertEqual(path.read_text(), 'updated')
        finally:
            await agent.close()

    async def test_delivered_empty_file_and_clipped_line_grant_only_the_visible_bytes(self):
        empty = self.seed('', 'empty')
        partial = self.seed('abcdefgh\nsecond', 'partial')
        agent = AgentLoop(AgentConfig(cwd=str(self.root), max_read_chars=3, provider=ProviderConfig(
            base_url='https://example.test', model='fixture', api_key='', enable_native_tools=False)),
            event_sink=lambda event: None)
        replies = iter([
            '<tf-read id="1" path="empty" /><tf-read id="2" path="partial" offset="1" limit="1" />',
            '<tf-write id="3" path="empty">filled</tf-write>'
            '<tf-edit id="4" path="partial"><old>abc</old><new>ABC</new></tf-edit>'
            '<tf-edit id="5" path="partial"><old>def</old><new>DEF</new></tf-edit>',
        ])

        def receive(request):
            return httpx.Response(200, stream=text_stream(next(replies)))

        try:
            await agent.client.aclose()
            agent.client = httpx.AsyncClient(base_url='https://example.test', transport=httpx.MockTransport(receive))
            await agent._run_one_turn()
            await agent._run_one_turn()
            self.assertEqual(empty.read_bytes(), b'filled')
            self.assertEqual(partial.read_bytes(), b'ABCdefgh\nsecond')
            self.assertIn('read_required', agent.context.records[-1].error)
        finally:
            await agent.close()

    @asynccontextmanager
    async def open_read_session(self, store, replies=(), *, max_read_chars=200_000):
        requests = []
        responses = iter(replies)

        def receive(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, stream=text_stream(next(responses)))

        provider = ProviderConfig(base_url='https://example.test', model='fixture', enable_native_tools=False)
        client = httpx.AsyncClient(base_url=provider.base_url, transport=httpx.MockTransport(receive))
        config = AgentConfig(cwd=str(store.cwd), provider=provider, max_read_chars=max_read_chars,
                             security=SecurityPolicy(allowed_roots=[str(self.root)]))
        agent = AgentLoop(config, event_sink=lambda event: None)
        agent.client = client
        store.bind(agent)
        try:
            yield agent, requests
        finally:
            store.unbind()
            await agent.close()

    async def test_resumed_session_grants_delivered_full_reads_at_the_saved_version(self):
        unchanged = self.seed('stable original', 'stable.txt')
        changed = self.seed('external version one', 'changed.txt')
        store = SessionStore(str(self.root / 'session.json'), cwd=str(self.root))
        reads = '<tf-read id="1" path="stable.txt" /><tf-read id="2" path="changed.txt" />'
        async with self.open_read_session(store, (reads, 'Both reads received.')) as (agent, requests):
            await agent.run('Read the two files.')
            feedback = str(requests[-1]['messages'])
            self.assertIn('stable original', feedback)
            self.assertIn('external version one', feedback)

        changed.write_bytes(b'external version two')
        reopened = SessionStore(str(store.path), cwd=str(self.root))
        reply = '<tf-write id="3" path="stable.txt">replacement</tf-write>Done.'
        async with self.open_read_session(reopened, (reply,)) as (resumed, requests):
            resumed.load_snapshot(reopened.load())
            await resumed.run('Replace the stable file using its prior read.')
            self.assertEqual(len(requests), 1)
            self.assertEqual(resumed.context.records[-1].status, 'success')
            self.assertEqual(unchanged.read_bytes(), b'replacement')
            refused = await resumed.tool_registry.execute('write', {'path': 'changed.txt', 'content': 'blind'})
            self.assertIn('revision_conflict', refused.error)
            self.assertEqual(changed.read_bytes(), b'external version two')

    async def test_resumed_session_keeps_range_clip_and_redaction_boundaries(self):
        partial = self.seed('before\nedit this\nuntouched', 'partial.txt')
        prefix = 'abcdefghijklmnopqrstuvwx'
        clipped = self.seed(prefix + 'Zsuffix\nlast', 'clipped.txt')
        redacted = self.seed('password=fixture-secret\n', 'redacted.txt')
        store = SessionStore(str(self.root / 'session.json'), cwd=str(self.root))
        reads = ('<tf-read id="1" path="partial.txt" offset="2" limit="1" />'
                 '<tf-read id="2" path="clipped.txt" offset="1" limit="1" />'
                 '<tf-read id="3" path="redacted.txt" />')
        async with self.open_read_session(store, (reads, 'Reads received.'), max_read_chars=len(prefix)) as (agent, requests):
            await agent.run('Read the three views.')
            feedback = str(requests[-1]['messages'])
            for visible in ('edit this', prefix, '[REDACTED]'):
                self.assertIn(visible, feedback)
            for hidden in ('untouched', 'Zsuffix', 'fixture-secret'):
                self.assertNotIn(hidden, feedback)

        reopened = SessionStore(str(store.path), cwd=str(self.root))
        async with self.open_read_session(reopened) as (resumed, _):
            resumed.load_snapshot(reopened.load())
            for path, unseen in ((partial, 'untouched'), (clipped, 'Zsuffix'), (redacted, 'fixture-secret')):
                with self.subTest(path=path.name):
                    before = path.read_bytes()
                    write = await resumed.tool_registry.execute('write', {'path': path.name, 'content': 'blind'})
                    self.assertIn('read_required', write.error)
                    edit = await resumed.tool_registry.execute('edit', {
                        'path': path.name, 'old_text': unseen, 'new_text': 'blind'})
                    self.assertIn('read_required', edit.error)
                    self.assertEqual(path.read_bytes(), before)
            for path, visible in ((partial, 'edit this'), (clipped, prefix)):
                before = path.read_bytes()
                result = await resumed.tool_registry.execute('edit', {
                    'path': path.name, 'old_text': visible, 'new_text': 'updated'})
                self.assertTrue(result.success, result.error)
                self.assertEqual(path.read_bytes(), before.replace(visible.encode(), b'updated'))

    async def test_pending_legacy_and_foreign_snapshots_do_not_grant_reads(self):
        known = self.seed('already delivered', 'known.txt')
        pending = self.seed('awaiting delivery', 'pending.txt')
        store = SessionStore(str(self.root / 'session.json'), cwd=str(self.root))
        replies = ('<tf-read id="1" path="known.txt" />', 'Read received.', '<tf-read id="2" path="pending.txt" />')
        async with self.open_read_session(store, replies) as (agent, requests):
            await agent.run('Read the known file.')
            self.assertTrue(await agent._run_one_turn())
            self.assertEqual(agent.context.records[-1].status, 'success')
            self.assertIn('awaiting delivery', str(agent.messages))
            self.assertIn('already delivered', str(requests[1]['messages']))
            self.assertNotIn('awaiting delivery', str(requests[-1]['messages']))

        reopened = SessionStore(str(store.path), cwd=str(self.root))
        legacy = SessionStore(str(self.root / 'legacy.json'), cwd=str(self.root))
        legacy_data = reopened.load()
        del legacy_data['read_baselines']
        legacy.save(legacy_data, history=False)
        other_root = self.root / 'other-workspace'
        other_root.mkdir()
        foreign = SessionStore(str(store.path), cwd=str(other_root))
        for session, target in ((reopened, pending), (legacy, known), (foreign, known)):
            with self.subTest(session=session.path.name, workspace=session.cwd.name):
                before = target.read_bytes()
                async with self.open_read_session(session) as (resumed, _):
                    resumed.load_snapshot(session.load())
                    refused = await resumed.tool_registry.execute('write', {'path': str(target), 'content': 'blind'})
                    self.assertIn('read_required', refused.error)
                self.assertEqual(target.read_bytes(), before)

    async def test_text_and_native_paths_batch_reads_then_edit_the_visible_ranges(self):
        originals = {name: ('unchanged\n' * 500 + f'{name} = 1\n' + 'tail\n' * 500) for name in ('alpha', 'beta')}
        for name, value in originals.items():
            self.seed(value, name + '.txt')
        agent = AgentLoop(AgentConfig(cwd=str(self.root),
            provider=ProviderConfig(base_url='https://example.test', model='fixture', api_key='', max_tokens=2048,
                                    enable_native_tools=False),
            security=SecurityPolicy(allowed_roots=[str(self.root)], bash_policy='unrestricted', approval_mode='approve_all')),
            event_sink=lambda event: None)
        requests = []
        def receive(request):
            body = json.loads(request.content)
            requests.append(body)
            if agent.config.provider.enable_native_tools:
                provider = agent.config.provider.format
                self.assertIn('NATIVE = 1', str(body['messages']))
                args = {'path': provider + '.txt', 'old_text': 'NATIVE = 1', 'new_text': 'NATIVE = 2'}
                call_id = 'edit-' + provider
                if provider == 'anthropic':
                    stream = block_events(0, {'type': 'tool_use', 'id': call_id, 'name': 'edit', 'input': args})
                    return httpx.Response(200, stream=EventStream(stream + finish('tool_use')))
                call = {'index': 0, 'id': call_id, 'function': {'name': 'edit', 'arguments': json.dumps(args)}}
                frame = {'choices': [{'delta': {'tool_calls': [call]}, 'finish_reason': 'tool_calls'}]}
                return httpx.Response(200, content='data: ' + json.dumps(frame) + '\n\ndata: [DONE]\n\n')
            if len(requests) == 1:
                text = ('<tf-read id="1" path="alpha.txt" offset="501" limit="1" />'
                        '<tf-read id="2" path="beta.txt" offset="501" limit="1" />')
            elif len(requests) == 2:
                feedback = str(body['messages'][-1]['content'])
                self.assertIn('alpha = 1', feedback)
                self.assertIn('beta = 1', feedback)
                self.assertNotIn('unchanged', feedback)
                self.assertIn('Lines 501-501 of 1001', feedback)
                text = ('<tf-edit id="3" path="alpha.txt"><old>alpha = 1</old><new>alpha = 2</new></tf-edit>'
                        '<tf-edit id="4" path="beta.txt"><old>beta = 1</old><new>beta = 2</new></tf-edit>Done.')
            else:
                self.fail('unnecessary extra model request')
            return httpx.Response(200, stream=text_stream(text))
        try:
            await agent.client.aclose()
            agent.client = httpx.AsyncClient(base_url=agent.config.provider.base_url, transport=httpx.MockTransport(receive))
            await agent.run('Update both target lines.')
            self.assertEqual(len(requests), 2)
            self.assertEqual([record.tool for record in agent.context.records], ['read', 'read', 'edit', 'edit'])
            self.assertTrue(all(record.status == 'success' for record in agent.context.records))
            for name, original in originals.items():
                self.assertEqual((self.root / (name + '.txt')).read_bytes(), original.replace(f'{name} = 1', f'{name} = 2').encode())
            agent.config.provider.enable_native_tools = True
            for provider in ('openai', 'anthropic'):
                agent.config.provider.format = provider
                name = provider + '.txt'
                self.seed('before\nNATIVE = 1\nafter', name)
                await agent._handle_traditional_tools([
                    {'id': 'read-' + provider, 'name': 'read',
                     'input': json.dumps({'path': name, 'offset': 2, 'limit': 1})},
                    {'id': 'blind-' + provider, 'name': 'edit',
                     'input': json.dumps({'path': name, 'old_text': 'NATIVE = 1', 'new_text': 'blind'})}])
                self.assertEqual((self.root / name).read_bytes(), b'before\nNATIVE = 1\nafter')
                self.assertIn('read_required', agent.context.records[-1].error)
                content = agent.messages[-2 if provider == 'openai' else -1]['content']
                text = content if provider == 'openai' else content[0]['content']
                self.assertIn('NATIVE = 1\n', text)
                self.assertIn('[Lines 2-2 of 3]', text)
                await agent._run_one_turn()
                self.assertEqual((self.root / name).read_bytes(), b'before\nNATIVE = 2\nafter')
            agent.reset_session()
            refused = await agent.executor.execute(Command('1', 'edit', path='openai.txt', old_text='NATIVE = 2', new_text='NATIVE = 3'))
            self.assertIn('read_required', refused.error)
        finally:
            await agent.close()


if __name__ == '__main__':
    unittest.main()
