"""Desktop inspection reads a bounded slice from this session's output index."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import Command, ExecutionResult
from src.desktop_service import DesktopService


class ReceiptViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_original_search_reaches_beyond_desktop_window_without_exposing_attachments(self):
        history = self.service.agent.conversation
        for i in range(140):
            text = "studio 𠮷 " + str(i)
            history.record_request(i,text,text + " PRIVATE",attachment_paths=["doc"])
        self.context.current_request = "request:1"
        self.context.record(Command("9","read",path="file"),ExecutionResult(True,content="result"))
        first = await self.show("requests",query="studio")
        self.assertEqual(len(first["hits"]),12)
        self.assertTrue(first["more"])
        self.assertIsNone(first["prev"])
        second = await self.show("requests",query="studio",offset=first["next"])
        self.assertEqual(second["prev"], 0)
        self.assertEqual(second["hits"][0]["ref"], "request:128")
        self.assertEqual(first["hits"][0]["ref"],"request:140")
        tail = await self.show("requests",query="studio",offset=132)
        self.assertFalse(tail["more"])
        self.assertIsNone(tail["next"])
        self.assertEqual(tail["hits"][-1]["ref"],"request:1")
        self.assertEqual((await self.show("requests",query="PRIVATE"))["hits"],[])
        request = await self.show("request:1",query="𠮷")
        self.assertEqual(request["page"]["text"],"studio 𠮷 0")
        self.assertEqual(request["page"]["match"],7)
        self.assertEqual(request["related"][0]["ref"],"receipt:1")
        self.assertEqual((await self.show("receipt:1"))["request_ref"],"request:1")
        with self.assertRaises(ValueError):
            await self.show("request:1:input")
        with self.assertRaises(ValueError):
            await self.show("requests",offset=-1)

    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"THINKFLOW_HOME": str(root / "home")}))
        work = root / "project"
        work.mkdir()
        self.service = DesktopService()
        self.addAsyncCleanup(self.service.close)
        await self.service.dispatch("initialize", {"data_dir":str(root / "app")})
        await self.service.dispatch("open_workspace", {"cwd":str(work)})
        self.session = self.service.session_id
        self.context = self.service.agent.context

    async def show(self, reference, **params):
        return await self.service.dispatch("receipt_view", dict(session_id=self.session, reference=reference, **params))

    async def test_literal_search_and_unicode_page_offsets(self):
        body = "𠮷漢\r\n" * 16383 + "case [A] 一\r\ncase [A] 二"
        self.context.record(Command("one", "read", path="doc"), ExecutionResult(True, content=body))
        first = await self.show("#one")
        self.assertEqual(first["page"]["text"], body[:8000])
        self.assertEqual(first["outputs"], [{"name":"stdout","chars":len(body)}])
        self.assertIsNone(first["page"]["prev"])
        second = (await self.show("receipt:1",offset=first["page"]["next"]))["page"]
        self.assertEqual(second["text"], body[8000:16000])
        self.assertEqual(second["prev"], 0)
        result = await self.show("receipt:1:stdout",query="case [A]")
        page = result["page"]
        self.assertEqual(page["match"], body.index("case [A]"))
        self.assertEqual(page["text"], body[page["start"]:])
        second = await self.show("one",query="case [A]",offset=page["match"]+8)
        self.assertEqual(second["page"]["match"], body.rindex("case [A]"))
        empty = (await self.show("one",query="case .*"))["page"]
        self.assertEqual((empty["text"], empty["match"]), ("",-1))
        self.assertEqual((empty["prev"], empty["next"]), (0, None))
        for params in (dict(offset=True),dict(offset=len(body)+1),dict(query="a"*2049),dict(output="unknown")):
            with self.assertRaises(ValueError):
                await self.show("one",**params)

    async def test_ambiguous_id_and_compacted_archive(self):
        error = "读取失败 " * 3000 + "原因在此"
        self.context.record(Command("7","bash"),ExecutionResult(False,stderr="err",error=error))
        self.context.record(Command("7","bash"),ExecutionResult(True,stdout="success"))
        with self.assertRaisesRegex(ValueError,"receipt:1.*receipt:2"):
            await self.show("7")
        self.assertEqual((await self.show("receipt:1"))["selected"],"error")
        self.assertEqual((await self.show("receipt:1:stderr"))["page"]["text"], "err")
        self.assertNotIn("原因在此",self.service.state()["ledger"][0]["error"])
        self.context.records[0].injected = 1
        self.context.compact_history(keep_records=1)
        found = await self.show("receipt:1",output="error",query="原因在此")
        self.assertEqual(found["page"]["match"],error.index("原因在此"))
        self.assertEqual((await self.show("receipt:2"))["page"]["text"], "success")

    async def test_plan_links_stay_valid_beyond_window_and_export(self):
        self.context.current_request = "request:1"
        self.context.record(Command("one","read",path="a"),ExecutionResult(True,content="prior"))
        self.service.agent.task_plan["steps"] = [dict(evidence=["one"])]
        for i in range(500):
            self.context.record(Command(str(i+2),"write",path="a"),ExecutionResult(True))
        state = self.service.state()
        self.assertEqual((len(state["ledger"]),state["usage"]["commands"]), (500,501))
        self.assertEqual(state["ledger"][0]["evidence_ref"], "receipt:2")
        self.assertEqual((await self.show(state["plan_receipts"]["one"]))["page"]["text"], "prior")
        self.assertIsNone((await self.show("receipt:2"))["page"])
        self.assertIn("receipt:1 · request:1 · #one",(await self.service.dispatch("export_session"))["markdown"])
        self.service.agent.task_plan["steps"] = []

    async def test_no_raw_storage_keys_paths_or_cross_session(self):
        self.context.record(Command("a","read"),ExecutionResult(True,content="local output"))
        for ref in ("../settings",next(iter(self.context.output_index.values())), "receipt:5:stdout"):
            with self.assertRaises(ValueError):
                await self.show(ref)
        await self.service.dispatch("new_session")
        with self.assertRaisesRegex(ValueError,"会话"):
            await self.show("receipt:1")
