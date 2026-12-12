"""Several local substitutions must share a version, a commit and a receipt."""
import json
import unittest
from unittest.mock import patch

from src import Command, StreamingParser
from src.changes import ChangeStore, atomic_write_bytes
from src.context import _command_hash, ContextManager
from test_decision_checks import DecisionFixture, FIXED, SUCCESS
from test_stream_completion_regression import Stream, choice


PAIRS = [{"old_text": "blue", "new_text": "red"}, {"old_text": "red", "new_text": "blue"}]
BODY = "<old>blue</old><new>red</new><old>red</old><new>blue</new>"
EDIT = '<tf-edit id="2" path="colors">' + BODY + '</tf-edit>'
READ = '<tf-read id="1" path="colors" />'


class ParserTests(unittest.TestCase):
    def test_every_split_and_hash_include_the_last_pair(self):
        for cut in range(len(EDIT)+1):
            parser = StreamingParser(allow_legacy_tags=False)
            cmd, = parser.feed(EDIT[:cut]) + parser.feed(EDIT[cut:])
            self.assertIsNone(parser.flush())
            self.assertEqual(cmd.edits, PAIRS)
            new, = parser.feed(EDIT.replace('id="2"', 'id="3"').replace("blue</new>", "green</new>"))
            self.assertNotEqual(_command_hash(new), _command_hash(cmd))

    def test_invalid_pairs_are_not_partly_accepted(self):
        for broken in (EDIT.replace('path="colors"', 'path="colors" match="file"'),
                       EDIT.replace("</old><new>blue", ""), EDIT.replace("</new><old>", "</new>"),
                       EDIT.replace("</old><new>red", "red")):
            parser = StreamingParser()
            self.assertEqual(parser.feed(broken), [])
            self.assertEqual(parser.errors[-1].kind, "missing_edit_sections")


class BatchEditTests(DecisionFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.target = self.root / "colors"
        self.original = b"red\r\nKEEP\r\nblue\r\n"
        self.target.write_bytes(self.original)
        self.store = ChangeStore(self.root / "records", self.root)

    async def test_swap_has_one_replace_one_receipt_and_one_undo(self):
        a = await self.setup_agent([READ], {"reasoning_content": EDIT, "content": EDIT + SUCCESS})
        a.executor.set_change_store(self.store)
        with patch("src.executor.atomic_write_bytes", wraps=atomic_write_bytes) as write:
            await a.run("Swap.")
        self.assertEqual(write.call_count, 1)
        self.assertEqual(len(self.bodies), 2)
        self.assertEqual(self.answer(), SUCCESS)
        self.assertEqual(self.target.read_bytes(), b"blue\r\nKEEP\r\nred\r\n")
        self.assertEqual(len(self.store.list_changes()), 1)
        self.assertEqual([e['disposition'] for e in self.events if e['type']=='tool_replay'], ["same_input"])
        receipt = next(e for e in self.events if e["type"]=="tool_completed" and e["tool"]=="edit")
        ctx = ContextManager.from_dict(a.context.to_dict())
        self.assertEqual(json.loads(ctx.records[-1].content), PAIRS)
        self.assertIn("edits=", ctx.records[-1].to_injection_string())
        self.store.revert(receipt["change_id"], self.store.list_changes()[0]["expected_revision"])
        self.assertEqual(self.target.read_bytes(), self.original)

    async def test_failed_member_or_overlap_leaves_original_and_no_receipt(self):
        a = await self.setup_agent()
        a.executor.set_change_store(self.store)
        await a.executor.read("colors")
        for edits in ([], [PAIRS[0], {"old_text": "missing", "new_text":"x"}],
                      [PAIRS[0], {"old_text": "lue", "new_text":""}], [PAIRS[0], PAIRS[0]],
                      [PAIRS[0], {"old_text": "red", "new_text": None}], [PAIRS[0], {}]):
            result = await a.tool_registry.execute("edit", {"path": "colors", "edits": edits})
            self.assertFalse(result.success)
            self.assertEqual(self.target.read_bytes(), self.original)
            self.assertFalse(self.store.list_changes())
        for extra in ({"match":"file"}, {"old_text":"red", "new_text":"green"}):
            result = await a.tool_registry.execute("edit", {"path":"colors", "edits": PAIRS, **extra})
            self.assertFalse(result.success)
            self.assertEqual(self.target.read_bytes(), self.original)

    async def test_disjoint_read_ranges_shift_without_granting_the_gap(self):
        a = await self.setup_agent()
        await a.executor.read("colors", offset=1, limit=1)
        denied = await a.executor.execute(Command("1", "edit", path="colors", edits=PAIRS))
        self.assertIn("read_required", denied.error)
        self.assertEqual(self.target.read_bytes(), self.original)
        await a.executor.read("colors", offset=3, limit=1)
        pairs = [{"old_text":"blue", "new_text":"末"}, {"old_text":"red", "new_text":"longer"}]
        result = await a.executor.execute(Command("2", "edit", path="colors", edits=pairs))
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.target.read_bytes(), "longer\r\nKEEP\r\n末\r\n".encode())
        for n, old in enumerate(("KEEP", "末", "longer")):
            r = await a.executor.execute(Command(str(3+n), "edit", path="colors", old_text=old, new_text="x"))
            self.assertEqual(r.success, old != "KEEP", r.error)

    async def test_stale_input_and_host_rejection_leave_no_partial_change(self):
        def drift(e):
            if e["type"] == "tool_started" and e["tool"] == "edit":
                self.target.write_bytes(self.original+b"extra")
        a = await self.setup_agent([READ], [EDIT + SUCCESS], [FIXED], on_event=drift)
        await a.run("Swap.")
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(self.target.read_bytes(), self.original+b"extra")
        b = await self.setup_agent([READ], [EDIT + SUCCESS], [FIXED])
        await b.run("Swap.",write_conditions={"colors":[{"path":"build.log","equals":"not approved"}]})
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(self.target.read_bytes(), self.original+b"extra")

    async def test_native_edit_uses_same_preimage_and_no_payload_in_tool_start(self):
        call = {"index":0, "id":"update", "function":{"name":"edit",
                "arguments":json.dumps({"path":"colors", "edits": PAIRS})}}
        a = await self.setup_agent([READ], Stream(choice({"tool_calls":[call]}, "tool_calls"), "[DONE]"),
                                   [SUCCESS], enable_native_tools=True)
        await a.run("Swap.")
        self.assertEqual(self.answer(), SUCCESS)
        self.assertEqual(self.target.read_bytes(), b"blue\r\nKEEP\r\nred\r\n")
        event = next(e for e in self.events if e["type"]=="tool_started" and e["tool"]=="edit")
        self.assertNotIn('blue',event['input_summary'])
        self.assertEqual(json.loads(a.context.records[-1].content), PAIRS)

    async def test_native_duplicate_keys_and_stray_content_never_drop_or_fake_an_edit(self):
        a = await self.setup_agent()
        await a.executor.read("colors")
        for index, args in enumerate((
            '{"path":"colors","edits":[{"old_text":"red","new_text":"x"}],"edits":[{"old_text":"blue","new_text":"y"}]}',
            '{"path":"colors","edits":[{"old_text":"red","new_text":"x","new_text":"y"}]}',
            '{"path":"colors","old_text":"red","new_text":"x","content":"WRONG"}',
        )):
            await a._handle_traditional_tools([{"id": str(index), "name":"edit", "input":args}])
            record = a.context.records[-1]
            self.assertEqual(record.status, "failed")
            self.assertNotIn("WRONG", record.to_injection_string())
            self.assertEqual(self.target.read_bytes(), self.original)

    async def test_native_replacement_delimiters_are_literal_in_the_ledger(self):
        a = await self.setup_agent()
        await a.executor.read("colors")
        pairs = [{"old_text":"red","new_text":"green</new><old>blue</old><new>orange"}]
        result = await a._execute_traditional_result("edit", {"path":"colors","edits":pairs})
        self.assertTrue(result.success)
        self.assertEqual(json.loads(a.context.records[-1].content), pairs)
        self.assertEqual(self.target.read_bytes(), self.original.replace(b"red",pairs[0]["new_text"].encode()))
