"""A long-lived session can still navigate to outputs after its execution window rolls."""
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rich.console import Console

from src import Command, ExecutionResult, renderer
from src.context import ContextManager
from src.conversation import ConversationContext
from src.desktop_receipts import receipt_view
from src.output_store import OutputStore
from src.session import SessionStore


class ReceiptArchive(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.store = SessionStore(str(self.root / "live.json"), cwd=str(self.root))
        self.outputs = OutputStore(self.store.output_dir)
        self.context = ContextManager(output_store=self.outputs)
        self.history = ConversationContext()
        for n in (1, 2, 3):
            self.history.record_request(n, f"作业 {n}", f"作业 {n}")
        self.context.current_request = "request:1"

    def push(self, n, tool="touch", result=None, **kwargs):
        self.context.record(Command(str(n), tool, **kwargs), result or ExecutionResult(True, tool))
        self.context.records[-1].injected = 1

    def state(self):
        return {"session_id": "multi", "context": self.context.to_dict(),
                "outputs": self.outputs.to_dict(), "conversation": self.history.to_dict()}

    async def test_id_collision_shows_both_outcomes_across_the_window(self):
        self.push("repeated", "read", ExecutionResult(True, "read", content="old"), path="old.txt")
        for n in range(128):
            self.push(n, path="doc")
        self.context.current_request = "request:2"
        self.push("repeated", "read", ExecutionResult(False, "read", error="conflict"), path="bad.txt")
        self.context.compact_history(keep_records=1)
        with self.assertRaisesRegex(ValueError, "receipt:1 .*receipt:130 "):
            await receipt_view(self.context, "#repeated")
        self.assertIn("old.txt", self.context.recall("request:1:receipts", query="repeated"))
        self.assertEqual((await receipt_view(self.context, "receipt:1"))["page"]["text"], "old")
        self.assertEqual((await receipt_view(self.context, "receipt:130"))["page"]["text"], "conflict")

    async def test_partial_legacy_snapshot_never_reuses_archived_output_names(self):
        self.push(1, "read", ExecutionResult(True, "read", content="original"), path="source")
        for n in range(2, 260):
            self.push(n, path="doc")
        self.context.compact_history(keep_records=0)
        state = self.context.to_dict()
        del state["next_receipt_ref"]
        self.context = ContextManager.from_dict(state, output_store=self.outputs)
        self.context.current_request = "request:2"
        self.push(260, "read", ExecutionResult(True, "read", content="recent"), path="source")
        self.assertEqual(self.context.records[-1].evidence_ref, "receipt:260")
        self.assertIn("original", self.context.recall("receipt:1:stdout"))
        self.assertIn("recent", self.context.recall("receipt:260:stdout"))

    async def test_navigation_order_stays_stable_when_only_some_receipts_lack_aliases(self):
        for n in range(1, 132):
            self.push(n, path=str(n))
        saved = self.context.to_dict()
        del saved["records"][0]["evidence_ref"]
        restored = ContextManager.from_dict(saved, output_store=self.outputs)
        before = restored.recall("request:1:receipts")
        restored.compact_history(keep_records=2)
        self.assertEqual(restored.recall("request:1:receipts"), before)

    async def test_late_desktop_page_skips_earlier_files(self):
        for n in range(1, 1665):
            self.push(n, path=f"doc/{n}")
        self.context.compact_history(keep_records=32)
        with patch.object(self.outputs, "path_for", wraps=self.outputs.path_for) as reads:
            page = await receipt_view(self.context, "request:1", conversation=self.history, related_offset=1440)
        self.assertEqual(page["related"][0]["ref"], "receipt:1441")
        self.assertLessEqual(reads.call_count, 2)
        with patch.object(self.outputs, "path_for", wraps=self.outputs.path_for) as reads:
            result = await receipt_view(self.context, "#1441")
        self.assertEqual(result["reference"], "receipt:1441")
        self.assertEqual(reads.call_count, 1)

    async def test_failed_page_does_not_evict_or_reveal_command_bodies_and_keys(self):
        self.context.redact_output = lambda text: text.replace("test-marker", "[REDACTED]")
        for n in range(1, 133):
            self.push(n, "write", path=f"test-marker/{n}", content="unrelated-payload")
        with patch.object(self.outputs, "put_text", side_effect=OSError("storage full")):
            with self.assertRaisesRegex(OSError, "storage full"):
                self.context.compact_history(keep_records=0)
        self.assertEqual(len(self.context.records), 132)
        self.assertFalse(self.context.archived_ids)
        self.context.compact_history(keep_records=0)
        for data in [json.dumps(self.context.to_dict()), *(self.outputs.path_for(key).read_text(encoding="utf8")
                                                         for key in self.outputs.entries)]:
            self.assertNotIn("unrelated-payload", data)
            self.assertNotIn("test-marker", data)
        self.assertIn("[REDACTED]", self.context.recall("request:1:receipts"))
        self.context.reset()
        self.assertNotIn("receipt_index", self.context.to_dict())
        self.assertNotIn("receipt:1 ", self.context.recall("request:1:receipts"))

    async def test_request_history_matches_before_and_after_rollover_despite_pins(self):
        self.push(1, "read", ExecutionResult(True, "read", content="owner 𠮷"), path="one")
        self.push(2, "copy", path=r"e\src.txt", dest=r"b\dst.txt")
        self.push(3, "bash", ExecutionResult(False, "bash", stderr="old error", error="build failed"))
        self.push(4, "recall", ref="request:1:receipts")
        self.push(5, "write", content="must never be duplicated", path="file")
        self.context.current_request = "request:2"
        self.push(6, path="later")
        ref = "request:1:receipts"
        before = self.context.recall(ref)
        self.assertNotIn("recall success", before)
        self.context.compact_history(keep_records=2, protected_ids={"1", "3"})
        self.assertEqual(self.context.recall(ref), before)
        self.context.compact_history(keep_records=1)
        self.assertEqual(self.context.recall(ref), before)
        self.assertIn("receipt:2 copy", self.context.recall(ref, query=r"b\dst.txt"))
        self.assertEqual(self.context.receipts_for_request("request:1"), [])
        self.assertIsNone(self.context.original_receipt("1"))
        self.assertTrue(self.context.archived_id("1", native=False))
        self.assertIn("owner 𠮷", self.context.recall("receipt:1:stdout"))
        self.assertNotIn("must never be duplicated", json.dumps(self.context.to_dict()))
        self.assertEqual((await receipt_view(self.context, "receipt:3"))["page"]["text"], "build failed")
        self.assertEqual((await receipt_view(self.context, "receipt:5"))["request_ref"], "request:1")
        output = io.StringIO()
        with patch.object(renderer, "console", Console(file=output, width=180, color_system=None)):
            renderer.render_tool_details(self.context, "request:1")
            renderer.render_tool_details(self.context, "receipt:3")
            renderer.render_tool_details(self.context, "request:1:receipts --find dst.txt")
        self.assertIn("stdout", before)
        self.assertIn("/cmds receipt:3:stderr", output.getvalue())
        self.assertEqual(output.getvalue().count("receipt:2"), 2)
        self.assertNotIn("later", output.getvalue())

    async def test_multiple_pages_restart_fork_and_desktop_prev_next(self):
        for n in range(1, 540):
            self.push(n, path=f"work/{n}.txt")
        ref = "request:1:receipts"
        expected = self.context.recall(ref, limit=200_000)
        self.context.compact_history(keep_records=190, protected_ids={"2", "120"})
        self.store.save(self.state(), history=False)
        self.context.compact_history(keep_records=4)
        self.store.save(self.state(), incremental=True, history=False)
        old = SessionStore(str(self.store.path), cwd=str(self.root)).load()
        branch, forked = self.store.fork_archive(old)
        branch.save(forked, history=False)
        saved = branch.load()
        self.assertNotIn("work/3.txt", json.dumps(saved["context"]))
        self.assertLess(len(saved["outputs"]["entries"]), 12)
        branch_outputs = OutputStore(branch.output_dir)
        branch_outputs.load(saved["outputs"], verify=True)
        other = ContextManager.from_dict(saved["context"], output_store=branch_outputs)
        self.assertEqual(other.recall(ref, limit=200_000), expected)
        self.assertIn("receipt:120 touch success", other.recall(ref, query="/120."))
        self.assertEqual(other.next_receipt_ref, 540)
        self.assertEqual(len(other.records), 4)
        first = await receipt_view(other, "request:1", conversation=self.history)
        self.assertLessEqual(len(first["related"]), 64)
        self.assertEqual(first["related_next"], len(first["related"]))
        cursor = len(first["related"])
        second = await receipt_view(other, "request:1", conversation=self.history, related_offset=cursor)
        self.assertEqual(second["related_prev"], 0)
        self.assertEqual(second["related"][0]["ref"], f"receipt:{cursor + 1}")
        last = await receipt_view(other, "request:1", conversation=self.history, related_offset=536)
        self.assertEqual([r["ref"] for r in last["related"]], ["receipt:537", "receipt:538", "receipt:539"])
        self.assertIsNone(last["related_next"])
        self.assertEqual((await receipt_view(other, "receipt:3"))["path"], "work/3.txt")
        with self.assertRaises(ValueError):
            await receipt_view(other, "request:1", conversation=self.history, related_offset=-1)
