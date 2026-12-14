"""The provider cannot supply the result of a query it has just requested."""
import asyncio
import json

from tests.decision_fixture import DecisionFixture
from tests.stream_fixtures import Stream, Wire, choice


class ReadBoundaryTests(DecisionFixture):
    async def test_dangling_attributes_after_an_edit_are_neither_an_answer_nor_an_action(self):
        fragment = '21" cmd="python -B -c "print(1)"" />'
        for wire in ('openai', 'anthropic'):
            for chunked in (True, False):
                with self.subTest(wire=wire, chunked=chunked):
                    name = f"{wire}-{chunked}.txt"
                    body = f'<tf-write id="20" path="{name}">ok</tf-write>' + fragment
                    agent = await self.setup_agent(list(body) if chunked else [body], ["Ready."], protocol=wire)
                    await agent.run("Save the data.")
                    self.assertEqual(agent.last_answer, "Ready.")
                    self.assertEqual(self.answer(), "Ready.")
                    self.assertEqual([r.tool for r in agent.context.records], ["write"])
                    self.assertEqual((self.root / name).read_bytes(), b"ok")
                    self.assertIn("orphan_tool_attributes", [e["kind"] for e in self.events
                                                             if e["type"] == "provider_protocol_error"])
        for i, text in enumerate([fragment, "~~~xml\n" + fragment + "\n~~~"]):
            a = await self.setup_agent([f'<tf-write id="1" path="sample-{i}">ok</tf-write>' + text])
            await a.run("Repeat this literal after writing. " + (fragment if not i else "Use a fenced sample."))
            self.assertEqual(a.last_answer, text)

    async def test_unambiguous_search_roots_share_the_normal_read_batch(self):
        (self.root / "src").mkdir()
        (self.root / "src" / "file.txt").write_bytes(b"UNIQUE")
        first = ('<tf-list_files id="1" />'
                 '<tf-list_files id="2" path="src" />'
                 '<tf-glob id="3" path="src">{"pattern":"*.txt"}</tf-glob>'
                 '<tf-grep id="4" path="src">{"pattern":"UNIQUE"}</tf-grep>')
        agent = await self.setup_agent(list(first), ["Read."])
        await agent.run("List and search.")
        self.assertEqual(len(self.bodies), 2)
        records = agent.context.records
        self.assertEqual([r.status for r in records], ["success"] * 4)
        self.assertEqual([r.path for r in records], [".", "src", "src", "src"])
        self.assertIn("build.log", records[0].stdout)
        for record in records[1:]:
            self.assertIn("file.txt", record.stdout)
            self.assertNotIn("build.log", record.stdout)

    async def test_empty_paired_directory_queries_use_the_existing_optional_body(self):
        (self.root / "src").mkdir()
        (self.root / "src/name.txt").write_bytes(b"ok")
        a = await self.setup_agent(list(
            '<tf-list_files id="1" path="src"></tf-list_files>'
            '<tf-list_files id="2" path="src">\n  </tf-list_files>'), ["Checked."])
        await a.run("Inspect both.")
        self.assertEqual(len(self.bodies), 2)
        self.assertEqual([r.status for r in a.context.records], ["success", "success"])
        for item in a.context.records:
            self.assertIn("name.txt", item.stdout)
            self.assertNotIn("build.log", item.stdout)

    async def test_unsupported_directory_attributes_point_to_the_typed_body(self):
        a = await self.setup_agent(['<tf-list_files id="1" path="src" recursive="true"/>'], ["Stopped."])
        await a.run("Inspect only.")
        failed, = a.context.records
        self.assertEqual(failed.status, "failed")
        self.assertIn("recursive", failed.error)
        self.assertIn("max_entries", failed.error)
        self.assertNotIn("build.log", failed.error)

    async def test_ambiguous_or_unsupported_arguments_do_not_expand_the_read(self):
        for command in ('<tf-list_files id="1" path="sub" recursive="true"/>',
                        '<tf-list_files id="1" path="sub">{broken}</tf-list_files>',
                        '<tf-list_files id="1" path="sub" path="."/>',
                        '<tf-list_files id="1" path=invalid />',
                        '<tf-glob id="1" path="sub">{"path":".","pattern":"*"}</tf-glob>'):
            with self.subTest(command=command):
                a = await self.setup_agent([command], ["Stopped."])
                await a.run("Search.")
                self.assertNotIn("build.log", str(self.bodies[1]))
                self.assertFalse(any(r.status == 'success' for r in a.context.records))

    async def test_duplicate_destinations_do_not_choose_the_last_one(self):
        for command in ('<tf-write id="1" path="a" path="ok.txt">bad</tf-write>',
                        '<tf-copy id="1" path="build.log" dest="a" dest="ok.txt"/>'):
            with self.subTest(command=command):
                a = await self.setup_agent([command + "SHIPPED"], ["Stopped."])
                await a.run("Check destination.")
                self.assertFalse(self.out.exists())
                self.assertFalse((self.root / 'a').exists())
                self.assertEqual(a.last_answer, "Stopped.")

    async def test_prose_before_a_read_is_progress_but_after_it_is_not_yet_grounded(self):
        for i in range(2):
            for wire in ("openai", "anthropic"):
                with self.subTest(protocol=wire, split=i):
                    text = (f'<tf-write id="1" path="{wire}-{i}">x</tf-write>Saved. Checking.\n'
                            '<tf-read id="2" path="build.log" />FICTION'
                            '<tf-write id="3" path="ok.txt">bad</tf-write>')
                    a = await self.setup_agent(list(text) if i else [text], ['Result.'], protocol=wire)
                    await a.run("Save then inspect.")
                    self.assertFalse(self.out.exists())
                    self.assertEqual(a.last_answer, 'Result.')
                    self.assertEqual(self.answer(), 'Saved. Checking.\nResult.')
                    # The interrupted Anthropic block was never closed.
                    if wire == "openai":
                        self.assertIn('Saved. Checking.', json.dumps(self.bodies[1]))
                    self.assertNotIn('FICTION', json.dumps(self.bodies[1]))
                    visible = [e["turn"] for e in self.events if e["type"] == "text_delta"]
                    self.assertIn(1, visible)
                    self.assertIn(2, visible)

    async def test_even_a_fast_local_read_is_not_yet_an_observation(self):
        complete = asyncio.Event()
        def receive(event):
            if event["type"] == "tool_completed":
                complete.set()
        async def wait_for_read(index):
            if index == 0:
                await asyncio.wait_for(complete.wait(), 3)
        stream = Wire(['Checking.\n<tf-read id="1" path="build.log" />', 'FICTION'],
                      after_chunk=wait_for_read)
        a = await self.setup_agent(stream, ["Result."], on_event=receive)
        await a.run('Read the log.')
        self.assertIn('Checking.', self.answer())
        self.assertIn('Checking.', json.dumps(self.bodies[1]))
        self.assertNotIn('FICTION', json.dumps(self.bodies[1]))
        self.assertEqual(a.last_answer, 'Result.')

    async def test_speculative_tool_output_is_never_history_or_input_to_a_write(self):
        read = '<tf-read id="1" path="build.log" />'
        fake = '结果_1：编译失败 FICTION'
        bad = '<tf-write id="2" path="ok.txt">bad</tf-write>Done.'
        for wire in ("openai", "anthropic"):
            for chunks in [[read + fake + bad], [read, fake, bad], list(read + fake + bad)]:
                with self.subTest(wire=wire, chunks=len(chunks)):
                    a = await self.setup_agent(chunks, ["Real answer."], protocol=wire)
                    await a.run("Inspect the log.")
                    self.assertFalse(self.out.exists())
                    self.assertEqual(self.answer(), "Real answer.")
                    self.assertEqual(a.last_answer, "Real answer.")
                    self.assertEqual([r.id for r in a.context.records], ["1"])
                    self.assertEqual(len(self.bodies), 2)
                    self.assertIn("INFO: done", json.dumps(self.bodies[1]))
                    self.assertNotIn("FICTION", json.dumps(a.messages))
                    self.assertNotIn("FICTION", json.dumps(self.bodies[1]))

    async def test_keep_earlier_write_and_all_independent_queries_before_prose(self):
        history = ('<tf-write id="1" path="kept">written</tf-write>\n'
                   '<tf-read id="2" path="build.log" />\n<tf-read id="3" path="other" />')
        (self.root / 'other').write_bytes(b'SECOND_VALUE')
        variants = (lambda s: [s + 'FICTION'], lambda s: list(s + 'FICTION'),
                    lambda s: {"reasoning_content": s, "content": "FICTION"})
        for i, packets in enumerate(variants):
            with self.subTest(part=i):
                path = f'kept-{i}'
                first = packets(history.replace('kept', path))
                a = await self.setup_agent(first, ["Real answer."])
                await a.run("Save a note and check both inputs.")
                self.assertEqual([r.tool for r in a.context.records], ["write", "read", "read"])
                self.assertEqual((self.root / path).read_bytes(), b"written")
                self.assertEqual(len(self.bodies), 2)
                packet = json.dumps(self.bodies[1])
                self.assertNotIn("FICTION", packet)
                self.assertIn("SECOND_VALUE", packet)
                self.assertIn("INFO: done", packet)
                self.assertEqual(self.answer().strip(), "Real answer.")

    async def test_do_not_wait_for_the_provider_to_finish_fabricating_a_report(self):
        class Runaway(Stream):
            async def __aiter__(self):
                async for part in super().__aiter__():
                    yield part
                raise AssertionError("stream consumed after the observation boundary")

        first = Runaway(choice({"content": '<tf-read id="1" path="build.log" />'}),
                        choice({"content": "First line of an invented result"}))
        a = await self.setup_agent(first, ["Real answer."])
        await a.run("Read the log.")
        self.assertEqual(self.answer(), 'Real answer.')
        self.assertTrue(first.closed)

    async def test_query_after_a_status_update_keeps_the_update_and_whitespace_between_reads(self):
        for wire in ("openai", "anthropic"):
            with self.subTest(wire=wire):
                first = 'Checking.\n<tf-read id="1" path="build.log" />\n    <tf-read id="2" path="build.log" />\n'
                a = await self.setup_agent(list(first), ['Final.'], protocol=wire)
                await a.run('Check the log.')
                self.assertEqual([r.id for r in a.context.records], ['1', '2'])
                self.assertIn("Checking.", self.answer())
                self.assertEqual(a.last_answer, "Final.")

    async def test_an_unearned_protocol_sample_after_real_work_cannot_be_the_answer(self):
        for i, chunks in enumerate((["新文件正文"], list("  新文件正文\n"), ["追加内容"])):
            with self.subTest(i=i):
                command = f'<tf-write id="1" path="work-{i}">actual contents</tf-write>'
                a = await self.setup_agent([command, *chunks], ["Ready."])
                await a.run("Write a file and report the status.")
                self.assertEqual(self.answer(), "Ready.")
                self.assertEqual(a.last_answer, 'Ready.')
                history = [m for m in self.bodies[1]["messages"] if m["role"] != "system"]
                self.assertNotIn("".join(chunks).strip(), json.dumps(history, ensure_ascii=False))
                self.assertIn("example_echo", [e.get("kind") for e in self.events])
                self.assertEqual([r.id for r in a.context.records], ["1"])

    async def test_a_literal_from_the_user_or_a_file_is_not_a_protocol_echo(self):
        for i, (text, expected) in enumerate([
            ("新文件正文", "新文件正文"),
            ("other", "新文件正文已经准备完毕。"),
            ("other", "追加内容"),
        ]):
            with self.subTest(i=i):
                self.log.write_text(text, encoding="utf-8")
                a = await self.setup_agent(['<tf-read id="1" path="build.log" />'], list(expected))
                await a.run("Reply 追加内容" if i == 2 else "Read the file.")
                self.assertEqual(a.last_answer, expected)
                self.assertEqual(self.answer(), expected)

    async def test_repeated_ungrounded_example_stops_on_existing_no_progress_limit(self):
        a = await self.setup_agent(['<tf-read id="1" path="build.log" />'], ['新文件正文'], ['新文件正文'])
        await a.run('Read the log, then give the status.')
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIsNone(a.last_answer)
        self.assertEqual(len(self.bodies), 3)
        self.assertNotIn('新文件正文', self.answer())
