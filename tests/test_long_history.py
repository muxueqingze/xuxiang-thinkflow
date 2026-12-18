"""Delivery after the user, evidence, and working files have left the recent window."""
import asyncio
import io
import json
import unittest
from unittest.mock import patch

from rich.console import Console

from src import Command, ExecutionResult, renderer
from src.context import ContextManager
from src.session import SessionStore
from src.cli import handle_slash_command
from src.compaction import CompactionConfig, compact_messages
from src.conversation import ConversationContext
from src.executor import RECENT_FILE_LIMIT
from tests.decision_fixture import DecisionFixture


class LongHistoryTests(unittest.TestCase):
    def test_receipt_index_searches_raw_source_and_dest_and_does_not_grow_while_paging(self):
        ctx = ContextManager()
        ctx.current_request = "request:1"
        source = r"art\source.txt"
        destination = r"output\share.txt"
        ctx.record(Command("1", "copy", path=source, dest=destination), ExecutionResult(True, "copy"))
        ref = "request:1:receipts"
        for literal in (source, destination):
            self.assertIn("receipt:1 copy success", ctx.recall(ref, query=literal))
        for i in range(12):
            page = ctx.recall(ref, offset=24*i, limit=24)
            ctx.record(Command(str(i+2), "recall", ref=ref), ExecutionResult(True, "recall",content=page))
            if "[More:" not in page:
                break
        self.assertLess(i, 4)
        self.assertGreater(len(ctx.records), 1)
        self.assertNotIn("recall success", ctx.recall(ref))
        self.assertIn("Retained", ctx.recall(ref))

    def test_summary_keeps_answer_owner_after_switching_tasks(self):
        history = ConversationContext()
        messages = []
        cfg = CompactionConfig(keep_recent_messages=2, max_summary_chars=640)
        for i in range(4):
            q = f"Check {i}"
            history.record_request(len(messages), q,q)
            messages.extend([dict(role="user",content=q),dict(role="assistant",content="Done")])
            messages, _ = compact_messages(messages,cfg,force=True,history=history)
        summaries = "\n".join(history.summary_blocks or [history.summary])
        for n in (1,2,3):
            self.assertIn(f"request:{n} role=assistant | content=Done",summaries)

    def test_literal_search_retains_offsets_order_and_only_user_text(self):
        history = ConversationContext()
        early = "𠮷\r\n" * 700 + 'Line A.*B first\n'
        history.record_request(0, early, early + 'PRIVATE FROZEN INPUT', attachment_paths=["a.txt"])
        history.record_request(1, "AxB", "AxB")
        history.record_request(2, 'A.*B revised', 'A.*B revised')
        history.record_request(3, 'search A.*B again', 'search A.*B again')
        text = history.recall("requests", query="A.*B")
        self.assertLess(text.index("request:3"), text.index("request:1"))
        self.assertNotIn("request:2", text)
        self.assertNotIn("request:4", text)
        self.assertIn("request:1:input", text)
        self.assertIn("first", text)
        self.assertNotIn("PRIVATE", text)
        offset = int(text.split('request:1 offset=', 1)[1].split(' ',1)[0])
        self.assertIn('A.*B first', history.recall("request:1", offset, 320))
        self.assertIn('No matching', history.recall('requests', query='PRIVATE'))
        self.assertIn('No matching', history.recall('requests', query='not present'))
        for args in [dict(query=''),dict(offset=True),dict(limit=0),dict(offset=30000),dict(limit=200001)]:
            with self.assertRaises(ValueError):
                history.recall("requests", **args)

    def test_paged_catalog_is_bounded_and_matches_single_pass(self):
        history = ConversationContext()
        for i in range(600):
            history.record_request(i, f"story [{i}]", f"story [{i}]")
        reference = history.recall('requests', query="story", limit=100000).split('\n',1)[1]
        collected = []
        for offset in range(0,len(reference),701):
            page = history.recall("requests", query="story", limit=701, offset=offset)
            part = page.split('\n',1)[1].split('\n[More:',1)[0]
            self.assertLessEqual(len(part), 701)
            collected.append(part)
        self.assertEqual(''.join(collected), reference)

    def test_short_followup_keeps_the_previous_checklist_and_omits_attachments(self):
        original = "Check the release."
        correction = "Repair only these entries.\n" + " ".join(f"item-{n:04}" for n in range(250))
        frozen = correction + "\n" + "PRIVATE_ATTACHMENT" * 1000
        current = "Continue the repairs."
        history = ConversationContext()
        messages = []
        for text, body in ((original, original), (correction, frozen), (current, current)):
            history.record_request(len(messages), text, body)
            messages.extend([{"role": "user", "content": body}, {"role": "assistant", "content": "OK"}])
        config = CompactionConfig(keep_recent_messages=1)
        for _ in range(2):
            messages.extend([{"role": "user", "content": "recent tool output"} for i in range(4)])
            messages, stats = compact_messages(messages, config, history=history, force=True)
            self.assertTrue(stats.changed)
            self.assertIn(original, history.summary)
            self.assertIn("request:2:input", history.summary)
            self.assertIn(correction, history.summary)
            self.assertNotIn("PRIVATE_ATTACHMENT", history.summary)
            self.assertNotIn(current, history.summary)
            self.assertIn("recent tool output", history.summary)
            self.assertLessEqual(len(history.summary), config.max_summary_chars)
            history = ConversationContext.from_dict(json.loads(json.dumps(history.to_dict())))

    def test_expanding_a_previous_request_cannot_evict_older_corrections(self):
        history = ConversationContext()
        messages = []
        for n in range(8):
            request = f"Keep rule {n}." if n != 6 else "A" * 1100
            history.record_request(len(messages), request, request)
            messages.extend([{"role": "user", "content": request}, {"role": "assistant", "content": "Done."}])
        config = CompactionConfig(keep_recent_messages=1, max_summary_chars=1200, max_item_chars=100)
        compact_messages(messages, config, history=history, force=True)
        for n in range(6):
            self.assertIn(f"Keep rule {n}.", history.summary)
        self.assertIn("[clipped]", history.summary)
        self.assertIn("A" * 1100, history.recall("request:7"))
        self.assertLessEqual(len(history.summary), 1200)

    def test_many_compactions_keep_opening_revision_and_no_past_attachment(self):
        history = ConversationContext()
        messages = []
        config = CompactionConfig(max_summary_chars=1200, max_item_chars=140, keep_recent_messages=2)
        for i in range(200):
            original = 'Opening brief' if not i else f"Work on task {i}."
            frozen = original + ("\nPAST_ATTACHMENT_ONLY" if not i else "")
            history.record_request(len(messages),original,frozen)
            messages.extend([dict(role="user",content=frozen),dict(role="assistant",content="done "+str(i))])
            messages, _ = compact_messages(messages, config, history=history, force=True)
            self.assertLessEqual(len(history.summary),1200)
            history = ConversationContext.from_dict(json.loads(json.dumps(history.to_dict())))
        summaries = "\n".join(history.summary_blocks or [history.summary])
        self.assertIn("Opening brief", summaries)
        self.assertIn("request:1:input", summaries)
        self.assertIn("Work on task 198.", summaries)
        self.assertNotIn("Work on task 199.", summaries)
        self.assertNotIn("PAST_ATTACHMENT_ONLY", summaries)
        self.assertIn("PAST_ATTACHMENT_ONLY", history.recall("request:1:input"))
        self.assertIn("request:73 ",history.recall("requests",query="task 72."))


class LongHistoryWireTests(DecisionFixture):
    async def test_legacy_expanded_excerpt_is_removed_on_load_and_recompression(self):
        a = await self.setup_agent()
        a.conversation.record_request(0, "Original", "Original\nHIDDEN_FILE", attachment_paths=["doc"])
        entry = "request:1 | frozen input: request:1:input | 1. role=user | content=Original HIDDEN_FILE"
        a.conversation.summary_entries = [entry]
        a.conversation.summary = "[THINKFLOW COMPACTED CONTEXT]\n" + entry
        a.conversation.compacted_messages = 1
        a.conversation.request_positions.clear()
        a.messages.append(dict(role="user",content=a.conversation.summary))
        a.conversation.record_request(1,"New task","New task")
        a.messages.append(dict(role="user",content="New task"))
        b = await self.setup_agent(["OK."])
        b.load_snapshot(a.to_snapshot())
        self.assertNotIn("HIDDEN_FILE",json.dumps(b.messages))
        self.assertIn("request:1:input",b.messages[0]["content"])
        self.assertIn("HIDDEN_FILE",b.conversation.recall("request:1:input"))
        b.config.compaction.keep_recent_messages = 1
        b.compact(force=True)
        await b.run("Next.")
        self.assertNotIn("HIDDEN_FILE",json.dumps(self.bodies))
        with self.assertRaises(ValueError):
            await b._recall_tool({"ref":"request:999:receipts"})

    async def test_interrupted_turn_keeps_confirmed_append_without_replaying_it(self):
        store = SessionStore(str(self.root/'run.json'), cwd=str(self.root))
        command = '<tf-append id="1" path="ok.txt">A</tf-append>'
        a = await self.setup_agent([command+"Done."])
        checkpoints = []
        store.bind(a)
        def capture(event):
            if event["type"] == "tool_completed":
                checkpoints.append(SessionStore(str(store.path)).load())
        a.events.observers.append(capture)
        await a.run("Start the log.")
        self.assertIsNone(a.unfinished_request())
        self.assertNotIn("unfinished",store.load())
        b = await self.setup_agent(['<tf-append id="2" path="ok.txt">B</tf-append>Done.'])
        b.load_snapshot(checkpoints[0])
        self.assertEqual(b.unfinished_request()["reason"],"interrupted")
        self.assertEqual(b.unfinished_request()["recent_writes"],["receipt:1"])
        b.compact(force=True)
        await b.run("Complete the log.")
        wire=json.dumps(self.bodies[0])
        self.assertIn("[PREVIOUS TASK]",wire)
        self.assertIn("request:1:receipts",wire)
        self.assertEqual(self.out.read_bytes(),b"AB")
        self.assertIsNone(b.unfinished_request())
        self.assertNotIn("unfinished",b.to_snapshot())

    async def test_incomplete_acceptance_retains_latest_gap_but_no_callback(self):
        a = await self.setup_agent(["one"],["two"])
        a.set_output_secrets(["dummy-key"])
        await a.run("Ship.", check_completion=lambda: "missing index.txt dummy-key")
        snapshot = a.to_snapshot()
        self.assertNotIn('dummy-key',json.dumps(snapshot))
        self.assertEqual(snapshot["unfinished"]["reason"],"incomplete_response")
        a.reset_session()
        self.assertIsNone(a.unfinished_request())
        b = await self.setup_agent(["Cancelled."])
        b.load_snapshot(snapshot)
        self.assertIn("missing index.txt",b.unfinished_request()["missing"])
        await b.run("Cancel and stop.")
        self.assertEqual(len(self.bodies),1)
        self.assertIn("[PREVIOUS TASK]",json.dumps(self.bodies[0]))
        self.assertEqual(b.last_answer, "Cancelled.")

    async def test_unsent_host_check_stays_local_across_reload(self):
        a = await self.setup_agent(["First."], max_run_turns=1)
        await a.run("Start.", check_completion=lambda: "UNSENT_HOST_CONDITION")
        b = await self.setup_agent(["Next."])
        b.load_snapshot(a.to_snapshot())
        self.assertEqual(b.unfinished_request()["missing"], "UNSENT_HOST_CONDITION")
        await b.run("Unrelated task.")
        self.assertNotIn("UNSENT_HOST_CONDITION",json.dumps(self.bodies[0]))
        self.assertEqual(b.last_answer,"Next.")

    async def test_cancel_before_dispatch_does_not_replay_host_feedback(self):
        snapshots = []
        def interrupted(event):
            if event["type"] == "turn_started" and event["turn"] == 2:
                snapshots.append(a.to_snapshot())
                raise asyncio.CancelledError()
        a = await self.setup_agent(["First."],on_event=interrupted)
        with self.assertRaises(asyncio.CancelledError):
            await a.run("Start.",check_completion=lambda: "UNSENT_HOST_CONDITION")
        self.assertEqual(len(self.bodies),1)
        self.assertEqual(a.stopped_reason,"cancelled")
        b = await self.setup_agent(["Cancelled."])
        b.last_error = "old problem"
        b.stopped_reason = "completed"
        b.load_snapshot(snapshots[0])
        self.assertEqual(b.stopped_reason,"interrupted")
        self.assertEqual(b.last_error,"")
        self.assertEqual(b.unfinished_request()["missing"],"UNSENT_HOST_CONDITION")
        await b.run("Cancel the earlier task.")
        self.assertNotIn("UNSENT_HOST_CONDITION",json.dumps(self.bodies))
        a.load_snapshot(b.to_snapshot())
        self.assertEqual(a.stopped_reason,"")

    async def test_requests_and_tool_index_on_both_providers_after_restart(self):
        for wire in ("openai", "anthropic"):
            with self.subTest(wire=wire):
                a=await self.setup_agent(['<tf-read id="1" path="build.log"/>'],["Read it."],protocol=wire)
                await a.run("Keep north wing.")
                b=await self.setup_agent(['<tf-recall id="2" ref="requests" query="north wing" />'
                                          '<tf-recall id="3" ref="request:1:receipts" query="build.log" />'],
                                         ["Found."],protocol=wire)
                b.load_snapshot(a.to_snapshot())
                b.compact(force=True)
                await b.run("Find the previous task.")
                self.assertEqual(len(self.bodies), 2)
                records = b.context.receipts_for_request("request:2")
                self.assertEqual([r.status for r in records], ["success","success"])
                self.assertIn("request:1 offset=0", records[0].stdout)
                self.assertIn("read success", records[1].stdout)
                self.assertIn("receipt:1:stdout", records[1].stdout)
                self.assertNotIn("INFO: done", records[1].stdout)
                self.assertIn("request:1 offset=0",json.dumps(self.bodies[-1]))
                native = await b._execute_traditional_result('recall', {'ref':'requests','query':'north wing'},tool_id='native-history')
                self.assertTrue(native.success)
                self.assertIn('Keep north wing.', native.content)
                console = Console(file=io.StringIO(), width=180)
                with patch.object(renderer, "console", console):
                    handle_slash_command("/cmds requests --find north wing",b)
                self.assertIn("Keep north wing.",console.file.getvalue())

    async def test_plan_keeps_an_observed_file_in_view_after_many_unrelated_reads(self):
        a = await self.setup_agent(["Noted."])
        await a.run("Use the log.")
        await a.executor.read("build.log")
        a.task_plan['context'] = {'files':[{'path':'build.log','note':'input'},
                                           {'path':'unread.txt','note':'unknown'}]}
        for n in range(RECENT_FILE_LIMIT+4):
            (self.root/str(n)).write_bytes(b"later")
            await a.executor.read(str(n))
        self.log.write_bytes(b"Changed outside.")
        (self.root/'unread.txt').write_bytes(b"Not granted.")
        b=await self.setup_agent(["OK."])
        b.load_snapshot(a.to_snapshot())
        self.assertEqual(await b.executor.changed_inputs(), [])
        await b.run("Continue.")
        changes = [e['changes'] for e in self.events if e['type']=='workspace_changed']
        self.assertEqual(changes, [[{'path':'build.log','status':'changed'}]])
        self.assertNotIn("Changed outside.",json.dumps(self.bodies[0]))
        self.assertNotIn("Not granted.",json.dumps(self.bodies[0]))
        self.assertNotEqual((await b.executor.execute(Command("37","write",path="unread.txt",content="x"))).status,"success")
