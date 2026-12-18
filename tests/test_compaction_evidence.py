import hashlib
import re
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.agent_loop import AgentConfig, AgentLoop
from src.compaction import (COMPACTION_HEADER, CompactionConfig, _build_summary,
                            _ledger_metadata, _message_to_summary_line,
                            authoritative_output_sizes, compact_messages)
from src.context import ContextManager
from src.conversation import ConversationContext
from src.executor import ExecutionResult
from src.feedback import project_read_results
from src.output_store import OutputStore
from src.parser import Command


class ReceiptAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.agent = AgentLoop(AgentConfig(cwd=root.name))
        self.addAsyncCleanup(self.agent.close)

    def append_pairs(self, count):
        for i in range(count):
            self.agent.messages.extend([
                {"role": "user", "content": f"q{i}"},
                {"role": "assistant", "content": f"a{i}"},
            ])

    def test_merged_refs_exclude_copied_receipt_999(self):
        agent = self.agent
        agent.config.compaction.max_summary_entries = 200
        agent.context.record(Command(id="1", tool="bash", cmd="echo real"),
                             ExecutionResult(success=True, tool="bash", stdout="real\n", exit_code=0))
        self.assertEqual(authoritative_output_sizes(agent.context.records), {"receipt:1:stdout": 5})
        agent.messages = [
            {"role": "user", "content": "old log: receipt:999:stdout"},
            {"role": "user", "content": agent.context.build_injection(retained_text="")},
        ]
        for _ in range(6):
            self.append_pairs(26)
            agent.compact()
        merged = agent.conversation.summary_entries[0]
        self.assertIn("role=merged", merged)
        excerpt, _, refs = merged.rpartition(" | refs=")
        self.assertIn("old log: receipt:999:stdout", excerpt)
        self.assertNotIn("receipt:999", refs)
        self.assertIn("receipt:1:stdout", refs.split(", "))
        self.assertTrue(agent.context.recall("receipt:1:stdout", 0, 100).endswith("real\n"))

    def test_receipts_without_output_survive_ledger_and_entry_merge(self):
        agent = self.agent
        ctx = agent.context
        ctx.record(Command('1', 'bash', cmd='true'), ExecutionResult(True, 'bash', exit_code=0))
        ctx.record(Command('2', 'mkdir', path='dir'), ExecutionResult(True, 'mkdir'))
        ctx.record(Command('3', 'write', path='dir/f', content='abc'),
                   ExecutionResult(True, 'write', bytes_written=3))
        ctx.record(Command('4', 'recall', ref='receipt:1'),
                   ExecutionResult(True, 'recall', stdout=ctx.recall('receipt:1')))
        self.assertEqual(authoritative_output_sizes(ctx.records), {})
        agent.messages = [{'role': 'user', 'content': ctx.build_injection(retained_text='')},
                          {'role': 'assistant', 'content': 'receipt:1:stdout receipt:999'}]
        self.append_pairs(41)
        self.assertTrue(agent.compact().changed)
        ledger = agent.conversation.summary_entries[0].partition(' | ledger=')[2]
        refs = [record.evidence_ref for record in ctx.records]
        self.assertEqual(re.findall(r'evidence_ref="([^"]+)"', ledger), refs)
        self.assertNotIn('full output:', ledger)
        agent.config.compaction.max_summary_entries = 200
        self.append_pairs(85)
        self.assertTrue(agent.compact().changed)
        merged = agent.conversation.summary_entries[0]
        self.assertEqual(merged.rpartition(' | refs=')[2].split(', '), refs)

    def test_retired_receipts_in_pages_tail_and_output_index(self):
        agent = self.agent
        ctx = agent.context
        # Older records without request attribution have only their output aliases.
        ctx.record(Command('1', 'bash', cmd='echo hi'),
                   ExecutionResult(True, 'bash', stdout='hi\n', exit_code=0))
        ctx.current_request = 'request:1'
        for i in range(2, 131):
            ctx.record(Command(str(i), 'mkdir', path=str(i)), ExecutionResult(True, 'mkdir'))
        for record in ctx.records:
            record.injected = 1
        ctx.compact_history(keep_records=0)
        self.assertFalse(ctx.records)
        for n in (1, 2, 130):
            self.assertIn(f'receipt:{n}', ctx.recall(f'receipt:{n}'))
        ledger = ('[THINKFLOW COMMAND LEDGER]\n'
                  '<bash id="1" evidence_ref="receipt:1" status="success" />\n'
                  '<mkdir id="2" evidence_ref="receipt:2" status="success" />\n'
                  '<mkdir id="130" evidence_ref="receipt:130" status="success" />\n'
                  '<mkdir id="131" evidence_ref="receipt:131" status="success" />\n'
                  '[END COMMAND LEDGER]')
        agent.messages = [{'role': 'user', 'content': ledger}]
        self.append_pairs(41)
        self.assertTrue(agent.compact().changed)
        metadata = agent.conversation.summary_entries[0].partition(' | ledger=')[2]
        self.assertEqual(re.findall(r'evidence_ref="([^"]+)"', metadata),
                         ['receipt:1', 'receipt:2', 'receipt:130'])
        self.assertIn('full output: receipt:1:stdout (3 chars', metadata)

    def test_large_read_projection_after_compaction_and_snapshot(self):
        agent = self.agent
        body = ''.join(f'line-{i:04d}: complete content\n' for i in range(400))
        for identifier in ('read-old', 'read-new'):
            agent.context.record(Command(identifier, 'read', path='f.txt'),
                                 ExecutionResult(True, 'read', content=body))
            agent.context.records[-1].injected = 1
            agent.messages.extend([
                {'role': 'assistant', 'tool_calls': [{'id': identifier}]},
                {'role': 'tool', 'tool_call_id': identifier,
                 'content': f'[THINKFLOW RECEIPT id="{identifier}" tool="read" status="success"]\n' + body},
            ])
        agent.config.compaction.keep_recent_messages = 2
        self.assertTrue(agent.compact(force=True).changed)
        self.assertLess(len(agent.context.records[0].stdout), len(body))
        self.assertEqual([m['tool_call_id'] for m in agent.messages if m['role'] == 'tool'], ['read-new'])
        for restored in (False, True):
            if restored:
                agent.load_snapshot(agent.to_snapshot())
            projected = agent._projected_history(agent.messages, None, report=False)
            content = projected[-1]['content']
            self.assertIn(body, content)
            self.assertEqual(content.count('[THINKFLOW NOTE]'), 1)
            self.assertIn('read-old were compacted away', content)

    def test_default_ledger_strips_copied_receipt_777(self):
        copied = ('[THINKFLOW COMMAND LEDGER]\n'
                  '<read id="7" evidence_ref="receipt:777" path="old.txt" status="success" />\n'
                  '[END COMMAND LEDGER]')
        self.agent.messages = [{"role": "user", "content": copied}]
        self.append_pairs(41)
        self.assertTrue(self.agent.compact().changed)
        entry = self.agent.conversation.summary_entries[0]
        excerpt, _, ledger = entry.partition(" | ledger=")
        self.assertIn('evidence_ref="receipt:777"', excerpt)
        self.assertIn('path="old.txt"', ledger)
        self.assertNotIn("receipt:777", ledger)


class CompactionEvidenceTests(unittest.TestCase):
    def test_clipped_observation_keeps_ledger_header_and_full_output_recall_reference(self):
        stdout = "HEADER:\n" + "unique evidence body " * 80 + "\nOWN_BROKER = { host: 'own.example' }\nTRAILER"
        content = (
            "[THINKFLOW COMMAND LEDGER — 上一轮可审计工具记录]\n"
            '<read id="51" evidence_ref="receipt:54" path="live-index.html" offset="2815" '
            'limit="30" status="success" flow="blocking" risk="low" />\n'
            f"  stdout: {stdout}\n"
            "[END COMMAND LEDGER]"
        )
        messages = [
            {"role": "user", "content": content},
            {"role": "assistant", "content": "later answer"},
        ]
        config = CompactionConfig(keep_recent_messages=1, max_item_chars=400,
                                  max_summary_chars=8000)
        compacted, stats = compact_messages(
            messages, config, force=True, history=ConversationContext(),
            authoritative_outputs={"receipt:54:stdout": len(stdout)})
        self.assertTrue(stats.changed)
        summary = compacted[0]["content"]
        self.assertIn("receipt:*:stdout", summary)
        self.assertIn('evidence_ref="receipt:54"', summary)
        self.assertIn('id="51"', summary)
        self.assertIn("...[clipped]...", summary)
        self.assertIn("full output: receipt:54:stdout (", summary)
        self.assertIn("use recall before concluding", summary)
        self.assertIn("full output: receipt:54:stdout (", summary)
        self.assertNotIn("full output: receipt:54 (", summary)


    def test_ledger_metadata_uses_real_output_store_refs_and_filters_noise(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = ContextManager(output_store=OutputStore(td))
            ctx.record(Command(id="1", tool="bash", cmd="echo hello"),
                       ExecutionResult(success=True, tool="bash", stdout="hello world", exit_code=0))
            ctx.record(Command(id="2", tool="bash", cmd="true"),
                       ExecutionResult(success=True, tool="bash", stdout="", exit_code=0))
            body600 = "hello\n" * 100
            ctx.record(Command(id="3", tool="read", path="f.txt"),
                       ExecutionResult(success=True, tool="read", content=body600))
            ctx.record(Command(id="4", tool="read", path="empty.txt"),
                       ExecutionResult(success=True, tool="read", content=""))
            ctx.record(Command(id="5", tool="recall", ref="receipt:1:stdout"),
                       ExecutionResult(success=True, tool="recall", stdout="recalled body"))
            ctx.record(Command(id="6", tool="bash", cmd="echo hi > out.txt"),
                       ExecutionResult(success=True, tool="bash", stdout="hi\n", exit_code=0))
            ctx.record(Command(id="7", tool="bash", cmd="printf abc"),
                       ExecutionResult(success=True, tool="bash", stdout="abc\n", exit_code=0))
            injection = ctx.build_injection(retained_text="")
            tags, outputs = _ledger_metadata(injection, authoritative_output_sizes(ctx.records))
            refs = dict(outputs)
            self.assertEqual(set(refs), {
                "receipt:1:stdout", "receipt:3:stdout", "receipt:6:stdout", "receipt:7:stdout"})
            self.assertEqual(refs["receipt:1:stdout"], len("hello world"))
            self.assertEqual(refs["receipt:3:stdout"], 600)
            self.assertEqual(refs["receipt:6:stdout"], 3)
            self.assertEqual(refs["receipt:7:stdout"], 4)
            for missing in ("receipt:2:stdout", "receipt:4:stdout", "receipt:5:stdout"):
                self.assertNotIn(missing, refs)
            for ref in refs:
                self.assertTrue(ctx.recall(ref, 0, 8000))
            gt_tag = next(tag for tag in tags if 'echo hi &gt; out.txt' in tag)
            self.assertIn('cmd="echo hi &gt; out.txt"', gt_tag)
            self.assertIn('status="success"', gt_tag)
            self.assertIn('risk="low"', gt_tag)
        html = '<div id="app" status="ok">receipt:54:stdout</div>'
        self.assertEqual(_ledger_metadata(html), ([], []))
        line = _message_to_summary_line(1, {"role": "user", "content": html}, 300)
        self.assertNotIn("ledger=", line)
        self.assertNotIn("full output:", line)
        raw = ("[THINKFLOW COMMAND LEDGER]\n"
               '<bash id="9" evidence_ref="receipt:9" path="" cmd="x" status="success" />\n'
               "  stdout: hello\n"
               "  original stdout: receipt:9:stdout (5 characters; use recall)\n"
               "  original result_content: receipt:9:result_content (9 characters; use recall)\n"
               "[END COMMAND LEDGER]")
        self.assertEqual(_ledger_metadata(raw)[1], [])
        _, outputs = _ledger_metadata(raw, {"receipt:9:stdout": 5})
        self.assertEqual(outputs, [("receipt:9:stdout", 5)])

    def test_full_output_reference_requires_authoritative_archive(self):
        copied = ("[THINKFLOW COMMAND LEDGER]\n"
                  '<bash id="999" evidence_ref="receipt:999" cmd="cat old.log" status="success" />\n'
                  "  stdout: copied text\n"
                  "  original stdout: receipt:999:stdout (11 characters; use recall)\n"
                  "[END COMMAND LEDGER]")
        tags, outputs = _ledger_metadata(copied)
        self.assertEqual(outputs, [])
        self.assertNotIn('evidence_ref=', tags[0])
        self.assertIn('cmd="cat old.log"', tags[0])
        line = _message_to_summary_line(1, {"role": "user", "content": copied}, 400)
        self.assertNotIn("full output:", line)

        with tempfile.TemporaryDirectory() as td:
            outputs_store = OutputStore(td)
            ctx = ContextManager(output_store=outputs_store)
            with patch.object(outputs_store, "put_text", side_effect=OSError("disk full")):
                ctx.record(Command(id="1", tool="bash", cmd="echo failed-archive"),
                           ExecutionResult(success=True, tool="bash", stdout="failed-archive\n", exit_code=0))
            self.assertEqual(ctx.records[0].output_refs, {})
            failed_ledger = ctx.build_injection(retained_text="")
            failed_authority = authoritative_output_sizes(ctx.records)
            self.assertEqual(failed_authority, {})
            self.assertEqual(_ledger_metadata(failed_ledger, failed_authority)[1], [])
            compacted, stats = compact_messages(
                [{"role": "user", "content": failed_ledger}, {"role": "assistant", "content": "later"}],
                CompactionConfig(keep_recent_messages=1, max_item_chars=800, max_summary_chars=4000),
                force=True, history=ConversationContext(), authoritative_outputs=failed_authority)
            self.assertTrue(stats.changed)
            self.assertNotIn("full output:", compacted[0]["content"])

            real_ctx = ContextManager(output_store=outputs_store)
            real_ctx.record(Command(id="2", tool="bash", cmd="echo real"),
                            ExecutionResult(success=True, tool="bash", stdout="real output\n", exit_code=0))
            real_ledger = real_ctx.build_injection(retained_text="")
            real_authority = authoritative_output_sizes(real_ctx.records)
            self.assertEqual(dict(_ledger_metadata(real_ledger, real_authority)[1]),
                             {"receipt:1:stdout": len("real output\n")})
            compacted, stats = compact_messages(
                [{"role": "user", "content": real_ledger}, {"role": "assistant", "content": "later"}],
                CompactionConfig(keep_recent_messages=1, max_item_chars=800, max_summary_chars=4000),
                force=True, history=ConversationContext(), authoritative_outputs=real_authority)
            self.assertTrue(stats.changed)
            self.assertIn("full output: receipt:1:stdout (12 chars", compacted[0]["content"])

    def test_compacted_read_summary_reference_recalls_original_character_for_character(self):
        with tempfile.TemporaryDirectory() as td:
            body = "LINE0\n" + ("evidence body line\n" * 500)
            ctx = ContextManager(output_store=OutputStore(td))
            ctx.record(Command(id="51", tool="read", path="f.txt"),
                       ExecutionResult(success=True, tool="read", content=body))
            ledger = ctx.build_injection(retained_text="")
            authority = authoritative_output_sizes(ctx.records)
            _, outputs = _ledger_metadata(ledger, authority)
            self.assertEqual(outputs, [("receipt:1:stdout", len(body))])
            compacted, stats = compact_messages(
                [{"role": "user", "content": ledger}, {"role": "assistant", "content": "later"}],
                CompactionConfig(keep_recent_messages=1, max_item_chars=300, max_summary_chars=8000),
                force=True, history=ConversationContext(), authoritative_outputs=authority)
            self.assertTrue(stats.changed)
            summary = compacted[0]["content"]
            match = re.search(r"full output: (receipt:\d+:\w+) \((\d+) chars", summary)
            self.assertIsNotNone(match)
            ref, claimed = match.group(1), int(match.group(2))
            self.assertEqual(claimed, len(body))
            chunks = []
            offset = 0
            while True:
                got = ctx.recall(ref, offset, 8000)
                _, _, rest = got.partition("\n")
                chunks.append(rest.split("\n[More")[0])
                if "\n[More" in got:
                    offset = int(re.search(r"offset=(\d+)", got).group(1))
                else:
                    break
            self.assertEqual("".join(chunks), body)

    def test_read_compaction_note_requires_matching_payload_hash_and_is_idempotent(self):
        header = '[THINKFLOW RECEIPT id="{identifier}" tool="read" status="success"]\n'

        def read_message(identifier, payload):
            return {'role': 'tool', 'tool_call_id': identifier,
                    'content': header.format(identifier=identifier) + payload}

        def digest(text):
            return hashlib.sha1(text.encode('utf-8')).hexdigest()

        payload_a = 'AAAA' * 100
        payload_b = 'BBBB' * 100
        # read-A is missing; read-B has the same length but different content -> no NOTE.
        complete_b = {'read-A': (len(payload_a), digest(payload_a)),
                      'read-B': (len(payload_b), digest(payload_b))}
        projected_b = project_read_results([read_message('read-B', payload_b)], complete_b)
        self.assertNotIn('[THINKFLOW NOTE]', projected_b[0]['content'])
        # read-C matches missing read-A byte for byte -> one NOTE naming read-A.
        complete_c = {'read-A': (len(payload_a), digest(payload_a)),
                      'read-C': (len(payload_a), digest(payload_a))}
        projected_c = project_read_results([read_message('read-C', payload_a)], complete_c)
        text = projected_c[0]['content']
        self.assertEqual(text.count('[THINKFLOW NOTE]'), 1)
        self.assertIn('read-A', text)
        self.assertNotIn('read-C were compacted away', text)
        self.assertIn('the full content is retained here.', text)
        # Re-projecting already annotated content does not append a second NOTE.
        again = project_read_results(projected_c, complete_c)
        self.assertEqual(again[0]['content'].count('[THINKFLOW NOTE]'), 1)
        self.assertEqual(again[0]['content'], text)

    def test_read_compaction_note_length_fallback_for_legacy_int_sizes(self):
        header = '[THINKFLOW RECEIPT id="{identifier}" tool="read" status="success"]\n'
        payload = 'AAAA' * 100
        message = {'role': 'tool', 'tool_call_id': 'read-C',
                   'content': header.format(identifier='read-C') + payload}
        projected = project_read_results(
            [message], {'read-A': len(payload), 'read-C': len(payload)})
        text = projected[0]['content']
        self.assertEqual(text.count('[THINKFLOW NOTE]'), 1)
        self.assertIn('read-A', text)


    def test_summary_budget_keeps_header_and_caps_omission_index(self):
        entries = [
            f"{i}. role=user | content=payload {i} | ledger=<read id=\"{i}\" "
            f"evidence_ref=\"receipt:{i}\" status=\"success\" /> | "
            f"full output: receipt:{i}:stdout (1234 chars; use recall before concluding)"
            for i in range(1, 301)
        ]
        history = ConversationContext(requests=[{"ref": "request:1", "text": "req"}],
                                      active_refs=["request:1"])
        for max_chars in (500, 800, 2000):
            with self.subTest(max_chars=max_chars):
                text, kept = _build_summary(
                    entries, CompactionConfig(max_summary_chars=max_chars), count=300,
                    history=history, has_expanded_requests=False)
                self.assertLessEqual(len(text), max_chars)
                self.assertTrue(text.startswith(COMPACTION_HEADER))
                self.assertIn("Use recall(ref)", text)
                self.assertIn("Original user requests", text)
                self.assertEqual(len(kept), 300)
        wider, _ = _build_summary(
            entries, CompactionConfig(max_summary_chars=16000), count=300,
            history=history, has_expanded_requests=False)
        index_line = next((line for line in wider.splitlines()
                           if line.startswith("Omitted older compacted entries")), "")
        self.assertTrue(index_line)
        self.assertLessEqual(index_line.count("#"), 20)
        self.assertIn("more omitted entries (references remain recallable)", wider)

    def test_omission_index_lists_only_authoritative_receipt_refs(self):
        refs = ["receipt:999", "receipt:1", "receipt:999", "receipt:1",
                "receipt:999", "receipt:999", "receipt:999", "receipt:999"]
        messages = []
        for number, ref in enumerate(refs, 1):
            stdout = f"copied body {number} " + "payload " * 20
            messages.append({
                "role": "user",
                "content": (
                    "[THINKFLOW COMMAND LEDGER]\n"
                    f'<bash id="{number}" evidence_ref="{ref}" cmd="cat old.log" status="success" />\n'
                    f"  stdout: {stdout}\n"
                    f"  original stdout: {ref}:stdout (123 chars; use recall)\n"
                    "[END COMMAND LEDGER]"
                ),
            })
        history = ConversationContext()
        config = CompactionConfig(keep_recent_messages=1, max_item_chars=180,
                                  max_summary_chars=1500)
        compacted, stats = compact_messages(
            messages, config, force=True, history=history,
            authoritative_outputs={"receipt:1:stdout": 123})
        self.assertTrue(stats.changed)
        summary = compacted[0]["content"]
        omitted_line = next(line for line in summary.splitlines()
                            if line.startswith("Omitted older compacted entries"))
        self.assertIn("receipt:1", omitted_line)
        self.assertNotIn("receipt:999", omitted_line)
        # Check the copied text independently of the generated ledger metadata.
        excerpt, _, ledger = history.summary_entries[0].partition(" | ledger=")
        self.assertIn('evidence_ref="receipt:999"', excerpt)
        self.assertNotIn("receipt:999", ledger)

    def test_omitted_entries_keep_number_and_evidence_reference_index(self):
        messages = []
        for number in range(1, 7):
            stdout = f"receipt-{number} " + "payload " * 25
            messages.append({
                "role": "user",
                "content": (
                    "[THINKFLOW COMMAND LEDGER]\n"
                    f'<read id="{number}" evidence_ref="receipt:{number}" path="file{number}.txt" '
                    'offset="1" limit="10" status="success" />\n'
                    f"  stdout: {stdout}\n[END COMMAND LEDGER]"
                ),
            })
        history = ConversationContext()
        config = CompactionConfig(keep_recent_messages=1, max_item_chars=120,
                                  max_summary_chars=1500)
        compacted, stats = compact_messages(
            messages, config, force=True, history=history,
            authoritative_outputs={f"receipt:{number}:stdout": 1234 for number in range(1, 7)})
        self.assertTrue(stats.changed)
        summary = compacted[0]["content"]
        self.assertIn("Omitted older compacted entries", summary)
        omitted_line = next(line for line in summary.splitlines()
                            if line.startswith("Omitted older compacted entries"))
        self.assertRegex(omitted_line, r"#\d+ \(receipt:\d+")
        self.assertEqual(len(history.summary_entries), stats.compacted_messages)
        self.assertEqual(stats.compacted_messages, 5)
        joined = "\n".join(history.summary_entries)
        for number in range(1, 6):
            self.assertIn(f"{number}. role=user", joined)
        self.assertIn("recall", summary)


if __name__ == "__main__":
    unittest.main()
