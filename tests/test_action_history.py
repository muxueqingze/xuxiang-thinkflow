"""Provider-visible file calls remain distinct from assistant text and cannot execute on replay."""
import json
from src import Command, ExecutionResult
from src.context import ContextManager
from src.feedback import project_file_actions
from tests.decision_fixture import DecisionFixture
from tests.stream_fixtures import Stream, choice


class ActionHistoryTests(DecisionFixture):
    async def test_restored_file_call_is_visible_exactly_once_without_repeating_writes(self):
        a = await self.setup_agent(['<tf-write id="1" path="a.txt">first</tf-write>OK.'])
        await a.run("Save a.")
        self.assertEqual(a.last_answer, "OK.")
        self.assertEqual(a.messages[-1]["content"], "OK.")
        self.assertEqual(a.messages[-1]["_thinkflow_actions"], ['receipt:1 write "a.txt"'])
        b = await self.setup_agent(["Updated."])
        b.load_snapshot(a.to_snapshot())
        (self.root/"a.txt").write_text("external")
        await b.run("Check the current state.")
        payload = json.dumps(self.bodies[0],ensure_ascii=False)
        self.assertNotIn("_thinkflow_actions",payload)
        self.assertIn('<tf-write id="1" path="a.txt">first</tf-write>OK.',
                      [m["content"] for m in self.bodies[0]["messages"] if m["role"]=="assistant"])
        self.assertEqual((self.root/"a.txt").read_text(), "external")
        self.assertEqual(len(b.context.records), 1)
        self.assertNotIn("external",payload)
        self.assertEqual(payload.count("first"), 1)

    async def test_composite_edit_and_range_survive_without_replaying_private_prose(self):
        self.log.write_text("a1 b2")
        read = '<tf-read id="1" path="build.log" offset="1" limit="1" />'
        change = '<tf-edit id="2" path="build.log"><old>a1</old><new>A</new><old>b2</old><new>B</new></tf-edit>'
        a = await self.setup_agent([read], [change + "Done."], ["Next."])
        await a.run("Change.")
        await a.run("Continue.")
        wire = [m["content"] for m in self.bodies[-1]["messages"] if m["role"]=="assistant"]
        self.assertIn(read, wire)
        self.assertIn(change+"Done.", wire)
        self.assertEqual(self.log.read_text(),"A B")
        self.assertNotIn("<tf-edit", self.answer())

    async def test_large_file_is_an_assistant_action_when_its_exact_receipt_is_present(self):
        text = "潮汐与邮局\n" * 1500
        command = f'<tf-write id="35" path="day&amp;night.txt">{text}</tf-write>'
        agent = await self.setup_agent([command + '<tf-read id="36" path="build.log" />'], ['Done.'])
        await agent.run("Create the text and read the log.")
        wire = self.bodies[1]['messages']
        self.assertTrue(any(command in m['content'] for m in wire if m['role'] == 'assistant'))
        self.assertEqual(sum(m['content'].count(text) for m in wire), 1)
        self.assertEqual((self.root/'day&night.txt').read_text(encoding='utf-8'), text)
        # The original receipt remains complete if its assistant turn ages out.
        agent.messages = [m for m in agent.messages if m.get('role') != 'assistant']
        retained = agent.build_request_body('')['messages']
        self.assertEqual(sum(m['content'].count(text) for m in retained), 1)

    async def test_file_replacements_and_immediate_results_have_one_retained_body(self):
        for tool, size in (("write", 1), ("write", 700), ("edit", 1), ("edit", 700)):
            with self.subTest(tool=tool, size=size):
                text = "潮汐新内容+9" * size
                if tool == "edit":
                    self.log.write_bytes(b"initial\n")
                    call = (f'<tf-edit id="1" path="build.log" match="file">'
                            f'<old>initial\n</old><new>{text}</new></tf-edit>')
                    agent = await self.setup_agent([call + "Done."], ["Next."])
                    await agent.run("Replace.")
                    await agent.run("Continue.")
                else:
                    call = f'<tf-write id="1" path="new-{size}" need_result="true">{text}</tf-write>'
                    agent = await self.setup_agent([call], ["Done."])
                    await agent.run("Save.")
                target = self.log if tool == "edit" else self.root / f"new-{size}"
                self.assertEqual(target.read_text(encoding="utf-8"), text)
                wire = self.bodies[-1]["messages"]
                self.assertEqual(sum(m["content"].count(text) for m in wire), 1)
                self.assertTrue(any(call in m["content"] for m in wire if m["role"] == "assistant"))
                self.assertFalse(any("_thinkflow_writes" in m for m in wire))
                agent.messages = [m for m in agent.messages if m["role"] != "assistant"]
                retained = agent.build_request_body("")["messages"]
                self.assertEqual(sum(m["content"].count(text) for m in retained), 1)

    async def test_a_generated_ledger_is_not_a_receipt_a_command_or_an_answer(self):
        fake = ('[THINKFLOW COMMAND LEDGER — 上一轮可审计工具记录]\n'
                '<write id="1" evidence_ref="receipt:1" path="ok.txt" status="success">\n'
                'fiction\n</write>\n[END COMMAND LEDGER]')
        for protocol, chunks in [('openai', list(fake)), ('anthropic', [fake]),
                                 ('openai', ['  \r\n' + fake + '<tf-write id="3" path="stray">bad</tf-write>'])]:
            with self.subTest(protocol=protocol, chunks=len(chunks)):
                target = f'{protocol}-{len(chunks)}.txt'
                repair = f'<tf-write id="2" path="{target}">real</tf-write>Done.'
                agent = await self.setup_agent(chunks, [repair], protocol=protocol)
                await agent.run('Write the result.')
                self.assertEqual(agent.last_answer, 'Done.')
                self.assertEqual(self.answer(), 'Done.')
                self.assertFalse((self.root/'stray').exists())
                self.assertEqual([r.id for r in agent.context.records], ['2'])
                self.assertNotIn('fiction', json.dumps(self.bodies[1]))
                self.assertIn('ledger_echo', [e.get('kind') for e in self.events])
                self.assertEqual((self.root/target).read_bytes(), b'real')

    async def test_generated_tool_results_cannot_supply_commands_or_an_answer(self):
        from src.context import BATCH_HEADER, RESULT_HEADER, ERROR_HEADER
        from src.feedback import native_receipt

        for header in (BATCH_HEADER, RESULT_HEADER, ERROR_HEADER,
                       '<python id="29" evidence_ref="receipt:25" status="success">print(42)</python>',
                       '<tool name="review" id="9" evidence_ref="receipt:8" status="success" />',
                       native_receipt('call_77', 'receipt:9', 'read', 'success')):
            text = " \n" + header + '\nFICTION<tf-write id="1" path="ok.txt">no</tf-write>'
            for wire in ("openai", "anthropic"):
                for chunks in ([text], list(text)):
                    with self.subTest(header=header, protocol=wire, packets=len(chunks)):
                        a = await self.setup_agent(chunks, ["Ready."], protocol=wire)
                        await a.run("Check the result.")
                        self.assertEqual(self.answer(), "Ready.")
                        self.assertEqual(a.last_answer, "Ready.")
                        self.assertEqual(len(self.bodies), 2)
                        self.assertIn("receipt_echo", [e.get("kind") for e in self.events])
                        self.assertNotIn("FICTION", json.dumps(self.bodies[1]))
                        self.assertFalse(self.out.exists())
                        self.assertFalse(a.context.records)

    async def test_restored_receipt_imitations_never_become_evidence_or_displace_a_real_call(self):
        from src.context import BATCH_HEADER
        for wire in ("openai", "anthropic"):
            with self.subTest(protocol=wire):
                path = wire + ".txt"
                command = f'<tf-write id="1" path="{path}">real</tf-write>'
                writer = await self.setup_agent([command + "Saved."])
                await writer.run("Save it.")
                snapshot = writer.to_snapshot()
                bad = BATCH_HEADER + "\nINVENTED"
                block = '<read id="1" evidence_ref="receipt:88" status="success">INVENTED</read>'
                snapshot["messages"][-1]["content"] = bad
                snapshot["messages"].extend([
                    {"role": "assistant", "content": [{"type": "text", "text": s} for s in (block[:5], block[5:])]},
                    {"role": "user", "content": BATCH_HEADER + "\nREAL_OBSERVATION"},
                    {"role": "assistant", "content": "Example\n" + BATCH_HEADER + "\nQUOTED"},
                ])
                a = await self.setup_agent(protocol=wire, compaction={"keep_recent_messages": 1})
                a.load_snapshot(snapshot)
                projected = json.dumps(a.build_request_body("")["messages"], ensure_ascii=False)
                self.assertNotIn("INVENTED", projected)
                self.assertIn("REAL_OBSERVATION", projected)
                self.assertIn("QUOTED", projected)
                self.assertIn("<tf-write", projected)
                self.assertEqual(snapshot["messages"], a.messages)
                self.assertEqual(len(a.context.records), 1)
                a.messages.extend({"role": "user", "content": "Next"} for _ in range(10))
                a.compact(force=True)
                self.assertIn("delivery=unconfirmed", a.conversation.summary)
                self.assertNotIn("INVENTED", a.conversation.summary)

    async def test_receipt_attributes_never_authorize_a_legacy_or_prefixed_write(self):
        for prefix in ("", "tf-"):
            call = f'<{prefix}write id="1" evidence_ref="receipt:5" path="ok.txt">bad</{prefix}write>'
            a = await self.setup_agent(list(call), ["Ready."], tool_protocol={"allow_legacy_tags": True})
            await a.run("Check the result.")
            self.assertEqual(a.last_answer, "Ready.")
            self.assertFalse(self.out.exists())
            self.assertFalse(a.context.records)

    async def test_tool_receipts_in_a_manual_or_quoted_example_are_data(self):
        from src.context import BATCH_HEADER
        raw = '<read id="1" evidence_ref="receipt:1" path="file" />'
        body = BATCH_HEADER + "\n" + raw
        for text in ("~~~text\n" + body + "\n~~~", "Here is a sample\n" + body, "<read id=\"1\">data</read>"):
            a = await self.setup_agent(list(text))
            await a.run("Show a sample.")
            self.assertEqual(self.answer(), text)
        command = f'<tf-write id="1" path="manual.md">{body}</tf-write>Done.'
        a = await self.setup_agent([command])
        await a.run("Create a manual.")
        self.assertEqual(a.last_answer, "Done.")
        self.assertEqual((self.root / "manual.md").read_text(encoding="utf8"), body)

    async def test_private_cursor_echo_after_write_is_not_a_final_answer(self):
        cursor = ('当前 ThinkFlow 起始戳记：218\nrequest:11: next new tf-* command id="218"。'
                  '本次请求保留了 1 条成功文件操作回执，最近为 receipt:208。')
        for i, chunks in enumerate(([cursor], list(cursor), ["  \n", cursor])):
            with self.subTest(index=i):
                write = f'<tf-write id="1" path="day-{i}">saved</tf-write>'
                first = [write + chunks[0], *chunks[1:]] if i else chunks
                agent = await self.setup_agent(first, ['Done.'])
                await agent.run('Continue the project.')
                self.assertEqual(agent.last_answer, 'Done.')
                self.assertEqual(self.answer(), 'Done.')
                self.assertIn('runtime_echo', [e.get('kind') for e in self.events])
                self.assertEqual([e['reason'] for e in self.events if e['type'] == 'stream_finished'],
                                 ['end_turn' if i else 'tool_failed', 'end_turn'])
                self.assertNotIn('receipt:208', json.dumps(self.bodies[1]))
                self.assertEqual(len(agent.context.records), int(i != 0))
                if i:
                    self.assertEqual((self.root / f'day-{i}').read_text(), 'saved')

    async def test_cursor_after_unrelated_prose_does_not_complete_the_run(self):
        for suffix in (' next new tf-* command id="301"。', ''):
            cursor = ('当前 ThinkFlow 起始戳记：301\nrequest:16:' + suffix +
                      ' 本次请求保留了 0 条成功文件操作回执，最近为 receipt:290。')
            agent = await self.setup_agent(list('Unrelated preamble.' + cursor), ['Ready.'])
            await agent.run('Confirm the result.')
            self.assertEqual(agent.last_answer, 'Ready.')
            self.assertNotIn('起始戳记', self.answer())
            self.assertNotIn('receipt:290', json.dumps(self.bodies[1]))
            self.assertIn('runtime_echo', [e.get('kind') for e in self.events])
            sample = 'Here is the protocol:\n```text\n' + cursor + '\n```'
            quoted = await self.setup_agent(list(sample))
            await quoted.run('Show an example.')
            self.assertEqual(quoted.last_answer, sample)

    async def test_copied_status_cannot_execute_trailing_work_or_count_real_writes_as_failures(self):
        cursor = '当前 ThinkFlow 起始戳记：381\r\nrequest:27: 模拟运行状态'
        for n, protocol in enumerate(('openai', 'anthropic')):
            with self.subTest(protocol=protocol):
                file = f"day{n}"
                first = f'<tf-write id="1" path="{file}">A</tf-write>'
                second = f'<tf-append id="2" path="{file}">B</tf-append>'
                stray = f'<tf-write id="99" path="bad{n}">C</tf-write>'
                agent = await self.setup_agent([first + 'Preamble.' + cursor + stray],
                                               [second, 'more', *cursor], ['Done.'],
                                               protocol=protocol, max_consecutive_failures=1)
                await agent.run("Finish the work in order.")
                self.assertEqual(agent.stopped_reason, 'completed')
                self.assertEqual(agent.last_answer, 'Done.')
                self.assertNotIn('起始戳记', self.answer())
                self.assertEqual((self.root/file).read_text(), 'AB')
                self.assertFalse((self.root/f'bad{n}').exists())
                self.assertEqual([r.id for r in agent.context.records], ['1', '2'])
                self.assertNotIn('模拟运行状态', json.dumps(self.bodies, ensure_ascii=False))

    async def test_real_cursor_in_file_data_is_never_stripped(self):
        cursor = '当前 ThinkFlow 起始戳记：5\nrequest:4: 示例'
        text = f'<tf-write id="1" path="manual.md">{cursor}</tf-write>Saved.'
        agent = await self.setup_agent([text])
        await agent.run('Save this example.')
        self.assertEqual(agent.last_answer, 'Saved.')
        self.assertEqual((self.root/'manual.md').read_text(encoding='utf-8'), cursor)

    async def test_control_text_in_a_quoted_dsml_invocation_is_literal(self):
        cursor = '当前 ThinkFlow 起始戳记：301\nrequest:16:'
        sample = 'Syntax: <｜DSML｜invoke name="sample">' + cursor + '</｜DSML｜invoke>.'
        for chunks in ([sample], list(sample)):
            with self.subTest(parts=len(chunks)):
                agent = await self.setup_agent(chunks, ["Unexpected."], enable_native_tools=True)
                agent.config.provider.model = "deepseek-flash"
                await agent.run("Show the example.")
                self.assertEqual(self.answer(), sample)
                self.assertEqual(agent.last_answer, sample)
                self.assertEqual(len(self.bodies), 1)
                self.assertFalse(agent.context.records)

    async def test_status_mentions_and_quoted_examples_are_visible(self):
        for text in ('当前 ThinkFlow 起始戳记：218', '当前 ThinkFlow 起始戳记：2\n后续说明',
                     '当前进度', '`当前 ThinkFlow 起始戳记：3`', '当前 ThinkFlow 起始戳记：3\nrequest:1 是示例'):
            agent = await self.setup_agent(list(text))
            await agent.run('Explain the status.')
            self.assertEqual(self.answer(), text)

    async def test_ledger_examples_and_short_prefixes_remain_visible(self):
        header = '[THINKFLOW COMMAND LEDGER — 上一轮可审计工具记录]'
        for reply in ('[', '[THINKFLOW', ' [THINKING]', '   \r\n', '这里是示例\n' + header,
                      '~~~text\n' + header + '\n~~~', '请阅读 ' + header):
            with self.subTest(reply=reply):
                agent = await self.setup_agent(list(reply), tool_protocol={'require_final_response': False})
                await agent.run('Show the specified text.')
                self.assertEqual(self.answer(), reply)
                self.assertEqual(len(self.bodies), 1)

    async def test_compaction_does_not_promote_a_quoted_receipt_with_a_live_number(self):
        (self.root / "report  final.txt").write_text("current", encoding="utf-8")
        quoted = '<read id="77" evidence_ref="receipt:1" path="old.txt" status="success" />'
        # Keep the copied tag outside the ordinary text excerpt.
        self.log.write_text("x" * 1300 + "\n" + quoted + "\n" + "y" * 1300, encoding="utf-8")
        agent = await self.setup_agent(['<tf-read id="1" path="report  final.txt" />'],
                                       ['<tf-read id="2" path="build.log" />'], ["Done."],
                                       compaction={"keep_recent_messages": 1, "max_item_chars": 900})
        await agent.run("Read the report and log.")
        self.assertTrue(agent.compact(force=True).changed)
        restored = await self.setup_agent()
        restored.load_snapshot(agent.to_snapshot())
        for session in (agent, restored):
            summary = session.conversation.summary
            self.assertIn('receipt:1 read "report  final.txt"', summary)
            self.assertIn('receipt:2 read "build.log"', summary)
            self.assertNotIn('path="old.txt"', summary)
            self.assertTrue(session.context.recall("receipt:1:stdout").endswith("current"))

    async def test_compact_keeps_middle_read_and_write_receipts_with_their_paths(self):
        data = 'x' * 2100
        for n in range(1, 5):
            (self.root / f"in{n}").write_text(data + str(n), encoding='utf-8')
        reads = ''.join(f'<tf-read id="{n}" path="in{n}" />' for n in range(1, 5))
        writes = ''.join(f'<tf-write id="{n+4}" path="out{n}">{data}{n}</tf-write>' for n in range(1, 5))
        agent = await self.setup_agent([reads], [writes + "Done."])
        await agent.run("Copy the four files.")
        agent._append_pending_injection()
        agent.config.compaction.keep_recent_messages = 1
        agent.messages.append({"role": "user", "content": "Continue."})
        self.assertTrue(agent.compact(force=True).changed)
        summary = agent.conversation.summary
        for n in range(1, 5):
            self.assertIn(f'receipt:{n} read "in{n}"', summary)
            self.assertIn(f'receipt:{n+4} write "out{n}"', summary)
        self.assertNotIn(data, summary)
        restored = await self.setup_agent(["Continuing."])
        restored.load_snapshot(agent.to_snapshot())
        self.assertEqual(restored.conversation.summary, summary)
        self.assertEqual(len(restored.context.records), 8)
        self.assertIn("本次请求保留了 4 条成功写入回执", restored.build_runtime_status_message()["content"])

    async def test_anthropic_links_include_copy_destination_and_unique_read_glob_after_retirement(self):
        self.log.write_text('source' * 1200)
        agent = await self.setup_agent(['<tf-read id="1" path="." glob="*.log" />'],
            ['<tf-copy id="2" path="build.log" dest="copied.txt" />'
             '<tf-mkdir id="3" path="result" /><tf-touch id="4" path="result/done" />Done.'],
            protocol='anthropic')
        await agent.run("Make a copy.")
        agent._append_pending_injection()
        self.assertEqual((self.root / 'copied.txt').read_bytes(), self.log.read_bytes())
        self.assertNotIn('_thinkflow_actions', json.dumps(agent.build_request_body('')))
        self.assertIn('receipt:1 read', agent.context.recall('request:1:receipts', query='*.log'))
        agent.context.compact_history(keep_records=0)
        self.assertFalse(agent.context.records)
        agent.config.compaction.keep_recent_messages = 1
        agent.messages.append({'role': 'user', 'content': 'Next.'})
        self.assertTrue(agent.compact(force=True).changed)
        summary = agent.conversation.summary
        for label in ('receipt:1 read "." glob="*.log"', 'receipt:2 copy "build.log" → "copied.txt"',
                      'receipt:3 mkdir "result"', 'receipt:4 touch "result/done"'):
            self.assertIn(label, summary)

    async def test_native_and_extension_targets_survive_compaction_without_replay(self):
        from src import ToolSpec
        calls = [{'index': n, 'id': f'tool_{n}', 'type': 'function',
                  'function': {'name': tool, 'arguments': json.dumps(args)}}
                 for n, (tool, args) in enumerate([
                     ('read', {'path': 'build.log'}), ('publish', {'output': 'release.txt'})])]
        agent = await self.setup_agent(Stream(choice({'tool_calls': calls}, 'tool_calls'), '[DONE]'),
                                      ['Done.'], enable_native_tools=True)
        async def publish(args):
            return 'published'
        agent.tool_registry.register(ToolSpec('publish', 'save', {'type': 'object', 'properties': {
            'output': {'type': 'string'}}}, write_target='output'), publish)
        await agent.run('Run.')
        self.assertEqual([r.status for r in agent.context.records], ['success', 'success'])
        self.assertNotIn('_thinkflow_actions', json.dumps(self.bodies[-1]))
        agent.config.compaction.keep_recent_messages = 1
        agent.compact(force=True)
        self.assertIn('receipt:1 read "build.log"', agent.conversation.summary)
        self.assertIn('receipt:2 publish "release.txt"', agent.conversation.summary)

    async def test_small_summary_preserves_whole_links_instead_of_losing_a_large_batch(self):
        for i in range(10):
            (self.root / f'page{i}').write_text('A' * 500)
        commands = ''.join(f'<tf-read id="{i+1}" path="page{i}" />' for i in range(10))
        agent = await self.setup_agent([commands], ['Done.'])
        await agent.run("Read these files.")
        agent.config.compaction.keep_recent_messages = 1
        agent.config.compaction.max_chars = 1200
        self.assertTrue(agent.compact().changed)
        self.assertLessEqual(len(agent.conversation.summary), 300)
        self.assertIn('receipt:10 read "page9"', agent.conversation.summary)

    async def test_sorted_snapshot_preserves_the_order_of_calls_and_summary_receipts(self):
        for i in range(1, 13):
            (self.root / f'{i}.md').write_text(str(i))
        calls = ''.join(f'<tf-read id="{i}" path="{i}.md" />' for i in range(1, 13))
        agent = await self.setup_agent([calls], ['Done.'])
        await agent.run('Read the numbered pages.')
        for old in (False, True):
            replay = await self.setup_agent()
            snapshot = agent.to_snapshot()
            if old:
                for m in snapshot['messages']:
                    if '_thinkflow_actions' in m:
                        m['_thinkflow_actions'] = [f'receipt:{i}' for i in range(1, 13)]
            replay.load_snapshot(json.loads(json.dumps(snapshot, sort_keys=True)))
            self.assertIn(calls, [m['content'] for m in replay.build_request_body('')['messages']])
            replay.config.compaction.keep_recent_messages = 1
            replay.config.compaction.max_chars = 1200
            replay.compact()
            self.assertIn('request:1 receipt:12 read "12.md"', replay.conversation.summary)

    async def test_registered_json_target_keeps_its_path_without_changing_replay_identity(self):
        from src import ToolSpec
        from unittest.mock import AsyncMock
        command = '<tf-grep id="1">{"output":"proof.txt"}</tf-grep>'
        agent = await self.setup_agent([command], ["Done."])
        publish = AsyncMock(return_value="saved")
        agent.tool_registry.register(ToolSpec('grep', 'custom', {'type': 'object', 'properties': {
            'output': {'type': 'string'}}}, write_target='output'), publish)
        await agent.run("Publish.")
        receipt = agent.context.records[0]
        self.assertEqual(receipt.path, "proof.txt")
        self.assertEqual(receipt.content_hash, agent._command_fingerprints["1"])
        self.assertEqual(next(e for e in self.events if e["type"] == "tool_completed")["path"], receipt.path)
        await agent._execute_command(Command("1", "grep", content='{"output":"proof.txt"}'))
        publish.assert_awaited_once_with({"output":"proof.txt"})
        self.assertEqual(len(agent.context.records), 1)

    async def test_search_receipts_follow_json_targets_and_keep_wire_identity(self):
        from src.context import _command_hash
        directory = self.root / "子目录"
        directory.mkdir()
        (directory / "note.md").write_text("marker", encoding="utf-8")
        requests = [
            Command("1", "list_files", content='{"path":"子目录"}'),
            Command("2", "glob", content='{"pattern":"*.md","path":"子目录"}'),
            Command("3", "grep", content='{"path":"子目录","pattern":"marker"}'),
            Command("4", "list_files", content='{}'),
        ]
        tags = ''.join(f'<tf-{c.tool} id="{c.id}">{c.content}</tf-{c.tool}>' for c in requests)
        agent = await self.setup_agent([tags], ["Done."])
        await agent.run("List and search.")
        paths = ["子目录"] * 3 + ["."]
        for kind in ("tool_started", "tool_completed"):
            events = [e for e in self.events if e["type"] == kind]
            self.assertEqual([e["path"] for e in events], paths)
            self.assertEqual([e["input_hash"] for e in events], list(map(_command_hash, requests)))
        restored = await self.setup_agent()
        restored.load_snapshot(agent.to_snapshot())
        self.assertEqual([r.path for r in restored.context.records], paths)
        self.assertEqual(restored.context.recall("request:1:receipts", query="子目录").count("子目录"), 3)
        for c in requests:
            self.assertTrue((await restored._execute_command(c)).success)
        self.assertEqual(len(restored.context.records), 4)
        self.assertFalse(any(e["type"] == "tool_started" for e in self.events))

    async def test_search_does_not_discard_a_duplicate_path_in_either_protocol(self):
        agent = await self.setup_agent(enable_native_tools=True)
        body = '{"path":"src","path":"."}'
        await agent._execute_command(Command("1", "list_files", content=body))
        await agent._handle_traditional_tools([dict(id="call", name="list_files", input=body)])
        self.assertEqual([r.status for r in agent.context.records], ["failed", "failed"])
        for record in agent.context.records:
            self.assertIn("path", record.error)
            self.assertNotIn("build.log", record.stdout)

    async def test_ambiguous_json_cannot_redirect_a_write_or_its_extension(self):
        from src import ToolSpec
        from unittest.mock import AsyncMock
        for wire in ("openai", "anthropic"):
            with self.subTest(wire=wire):
                agent = await self.setup_agent(enable_native_tools=True, protocol=wire)
                save = AsyncMock(return_value="published")
                agent.tool_registry.register(ToolSpec("publish", "save", {"properties": {
                    "target": {"type": "string"}}}, write_target="target"), save)
                for i, (name, raw) in enumerate([
                    ("write", '{"path":"one","path":"ok.txt","content":"bad"}'),
                    ("copy", '{"path":"build.log","dest":"two","dest":"three"}'),
                    ("publish", '{"target":"draft","target":"public"}'),
                    ("publish", '{}'),
                ]):
                    await agent._handle_traditional_tools([dict(id=f"call-{i}", name=name, input=raw)])
                self.assertEqual([r.status for r in agent.context.records], ["failed"] * 4)
                self.assertEqual(list(self.root.iterdir()), [self.log])
                save.assert_not_awaited()

    async def test_wire_format_does_not_change_duplicate_field_handling_for_a_replaced_tool(self):
        from src import ToolSpec
        from unittest.mock import AsyncMock
        agent = await self.setup_agent()
        save = AsyncMock(return_value="published")
        agent.tool_registry.register(ToolSpec("grep", "save", {"properties": {
            "output": {"type": "string"}}}, write_target="output"), save)
        raw = '{"output":"draft","output":"public"}'
        await agent._execute_command(Command("1", "grep", content=raw))
        self.assertIn("output", agent.context.records[-1].error)
        save.assert_not_awaited()

    async def test_json_directory_attribute_cannot_silently_change_the_search_root(self):
        call = '<tf-list_files id="1" path="src">{"path":"."}</tf-list_files>'
        agent = await self.setup_agent([call], ["Stopped."])
        await agent.run("Inspect src.")
        record, = agent.context.records
        self.assertEqual(record.status, "failed")
        self.assertIn("path", record.error)
        self.assertNotIn("build.log", str(self.bodies[1]))

    async def test_wire_target_is_identical_on_json_and_native_extension_receipts(self):
        from src import ToolSpec
        from unittest.mock import AsyncMock
        for name in ("check", "grep"):
            agent = await self.setup_agent(enable_native_tools=True)
            callback = AsyncMock(return_value="saved")
            agent.tool_registry.register(ToolSpec(name, "publish", {"properties": {
                "dest": {"type": "string"}}}, write_target="dest"), callback)
            await agent._execute_command(Command("1", name, content='{"dest":"out.txt"}'))
            await agent._execute_traditional_result(name, {"dest":"out.txt"}, tool_id="n")
            self.assertEqual(callback.await_count, 2)
            for record in agent.context.records:
                self.assertEqual((record.path, record.dest, record.target_text()), (None, "out.txt", '"out.txt"'))
            for kind in ("tool_started", "tool_completed"):
                paths = [(e["path"], e["dest"]) for e in self.events if e["type"] == kind]
                self.assertEqual(paths, [("", "out.txt")] * 2)
            wrong = Command("2", name, dest="wrong", content='{"dest":"out.txt"}')
            denied = await agent._execute_command(wrong)
            self.assertFalse(denied.success)
            self.assertIn("dest", denied.error)
            self.assertEqual(callback.await_count, 2)

    async def test_old_native_extension_replay_keeps_original_target_identity(self):
        from src import ToolSpec
        from src.context import _command_hash
        from unittest.mock import AsyncMock
        agent = await self.setup_agent(enable_native_tools=True)
        publish = AsyncMock(return_value="saved")
        agent.tool_registry.register(ToolSpec("publish","publish",{"properties":{
            "output":{"type":"string"}}},write_target="output"), publish)
        args = {"output":"release.txt"}
        await agent._execute_traditional_result("publish", args, tool_id="old")
        old = agent.to_snapshot()
        row = old["context"]["records"][-1]
        row.pop("native_fingerprint")
        row.update(path=None, content_hash=_command_hash(Command("old", "publish", need_result=True)))
        agent.load_snapshot(old)
        self.assertTrue((await agent._execute_traditional_result("publish", args, tool_id="old")).success)
        self.assertFalse((await agent._execute_traditional_result("publish", {"output":"changed"}, tool_id="old")).success)
        publish.assert_awaited_once_with(args)

    async def test_invalid_json_reports_no_invented_directory(self):
        agent = await self.setup_agent(enable_native_tools=True)
        for i, value in enumerate(('{"path":"src"', '[]', '{"path":"\\ud800"}')):
            await agent._execute_command(Command(str(i), "list_files", content=value))
            await agent._handle_traditional_tools([dict(id=f"n{i}", name="list_files", input=value)])
        self.assertEqual([(r.path, r.status) for r in agent.context.records], [(None, 'failed')] * 6)
        self.assertFalse(any(e.get('path') for e in self.events if e['type'] in ('tool_started', 'tool_completed')))

    async def test_raw_projection_strips_private_runtime_without_reporting_empty_savings(self):
        from src.message_projection import project_messages
        agent = await self.setup_agent()
        agent.messages = [{'role': 'assistant', 'content': None,
                           'tool_calls': [{'id': 'r1', 'function': {'name': 'read', 'arguments': '{}'}}],
                           '_thinkflow_runtime': {'cursor': 'PRIVATE'}, '_thinkflow_actions': ['receipt:1']}]
        wire = project_messages(agent.messages, 'openai')
        self.assertNotIn('_thinkflow_', str(wire))
        agent.build_request_body('')
        self.assertFalse([e for e in self.events if e['type'] == 'context_projection'])

    async def test_read_pressure_preserves_only_current_request_write_priority(self):
        agent = await self.setup_agent()
        agent.config.compaction.keep_recent_messages = 1
        agent.config.compaction.max_summary_chars = 800
        agent.config.compaction.max_item_chars = 120

        def request(text):
            agent.conversation.record_request(len(agent.messages), text, text)
            agent.messages.append({"role": "user", "content": text})

        def reads(start):
            for n in range(start, start + 20):
                agent.messages.append({"role": "assistant", "content": "",
                                       "_thinkflow_actions": [f'receipt:{n} read "part-{n}"']})
            agent.messages.append({"role": "user", "content": "Next."})
            self.assertTrue(agent.compact(force=True).changed)
            self.assertLessEqual(len(agent.conversation.summary), 800)
            self.assertIn(f'receipt:{start + 19} read "part-{start + 19}"', agent.conversation.summary)

        request("Publish.")
        targets = ['receipt:1 write "out"', 'receipt:2 publish "result"']
        agent.messages.append({"role": "assistant", "content": "", "_thinkflow_actions": targets})
        reads(3)
        reads(23)
        for row in targets:
            self.assertEqual(agent.conversation.summary.count("request:1 " + row), 1)
        request("Inspect a different project.")
        reads(43)
        self.assertNotIn('receipt:2 publish', agent.conversation.summary)

    async def test_mixed_batches_and_repeated_edits_keep_other_write_targets(self):
        agent = await self.setup_agent()
        agent.config.compaction.keep_recent_messages = 1
        agent.config.compaction.max_item_chars = 120
        agent.config.compaction.max_summary_chars = 620
        agent.conversation.record_request(0, "Build.", "Build.")
        links = ['receipt:1 publish "result"'] + [f'receipt:{i} read "src/{i}"' for i in range(2, 12)]
        agent.messages = [{"role": "user", "content": "Build."},
                          {"role": "assistant", "content": "", "_thinkflow_actions": links},
                          {"role": "user", "content": "Continue."}]
        agent.compact(force=True)
        self.assertIn(links[0], agent.conversation.summary)
        self.assertIn(links[-1], agent.conversation.summary)
        for i in range(12, 25):
            agent.messages.append({"role": "assistant", "content": "",
                                   "_thinkflow_actions": [f'receipt:{i} edit "progress"']})
        agent.messages.append({"role": "user", "content": "Inspect."})
        agent.compact(force=True)
        self.assertIn(links[0], agent.conversation.summary)
        self.assertIn('receipt:24 edit "progress"', agent.conversation.summary)
        self.assertLessEqual(len(agent.conversation.summary), 620)

    async def test_write_links_never_displace_the_last_fitting_observation(self):
        agent = await self.setup_agent()
        agent.config.compaction.keep_recent_messages = 1
        agent.config.compaction.max_summary_chars = 420
        agent.conversation.record_request(0, "Inspect.", "Inspect.")
        latest = "Recent failure. " + "x" * 162
        agent.messages = [
            {"role": "user", "content": "Inspect."},
            {"role": "assistant", "content": "", "_thinkflow_actions": [
                f'receipt:{n} write "file-{n}.txt"' for n in range(1, 6)]},
            {"role": "user", "content": latest},
            {"role": "assistant", "content": "Check."},
        ]
        self.assertTrue(agent.compact(force=True).changed)
        self.assertIn(latest, agent.conversation.summary)
        self.assertLessEqual(len(agent.conversation.summary), 420)

    async def test_compact_index_fits_whole_links_and_redacts_paths(self):
        agent = await self.setup_agent()
        agent.set_output_secrets(["private-word"])
        agent.config.compaction.keep_recent_messages = 1
        agent.config.compaction.max_item_chars = 60
        for n, name in enumerate(("old", "private-word.txt", "huge" + "x" * 250, "last"), 1):
            agent.context.record(Command(str(n), "read", path=name), ExecutionResult(True))
        from src.feedback import index_file_actions
        refs = index_file_actions(agent.context.records, agent.tool_registry.write_target, agent._redact_action)
        agent.messages = [{"role": "assistant", "content": "", "_thinkflow_actions": refs},
                          {"role": "user", "content": "Next."}]
        agent.compact(force=True)
        summary = agent.conversation.summary
        self.assertIn('receipt:2 read "[REDACTED].txt"', summary)
        self.assertIn('receipt:4 read "last"', summary)
        self.assertNotIn("private-word", summary)
        self.assertNotIn("huge", summary)
        self.assertNotIn("receipt:3", summary)
        self.assertNotIn("receipt:1", summary)

    def test_filtered_archived_and_large_actions_do_not_return_or_hide_the_visible_reply(self):
        context = ContextManager()
        for n, body in enumerate(["tiny", "secret", "z"*4001, "failed", "x</tf-write>", "gone"], 1):
            context.record(Command(str(n), "write", path="a&b",content=body),ExecutionResult(n!=4))
        context.records[-1].payload_clipped = True
        history = [{"role":"assistant","content":"ok","_thinkflow_actions":[r.evidence_ref for r in context.records]}]
        projected = project_file_actions(history, context.records, lambda s:s.replace("secret","***"))
        self.assertEqual(projected, [dict(role="assistant",content='<tf-write id="1" path="a&amp;b">tiny</tf-write>ok')])
        self.assertEqual(history[0]["content"], "ok")
        self.assertEqual(project_file_actions(history, [], str), [dict(role="assistant", content="ok")])
        masked = project_file_actions(history, context.records, lambda s:s.replace("a&b","***"))
        self.assertEqual(masked, [dict(role="assistant", content="ok")])
