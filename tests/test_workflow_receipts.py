"""The two hidden values must require the retired receipt links after a real restart."""
import json
from unittest.mock import patch

from bench.workflows import receipts
from src.session import SessionStore
from tests.decision_fixture import DecisionFixture


class WorkflowReceipts(DecisionFixture):
    async def test_hidden_origins_survive_process_boundary_and_keep_grader_independent(self):
        a = await self.setup_agent(["unused"])
        inputs = receipts.seed_requests()
        for text in inputs:
            a.conversation.record_request(len(a.messages), text, text)
            a.messages.extend([{"role":"user", "content":text}, {"role":"assistant", "content":"已记录。"}])
        with patch.object(a.executor, "execute", side_effect=AssertionError("Executed a synthetic operation")):
            receipts.seed_operations(a)
        self.assertEqual(a.context.archived_records, 1088)
        self.assertEqual(len(a.context.records), 4096)
        store = SessionStore(str(self.root / "session.json"), cwd=str(self.root))
        store.save(a.to_snapshot(), history=False)
        b = await self.setup_agent(["unused"])
        b.load_snapshot(store.load())
        project = self.root / "empty"
        project.mkdir()
        for stage, (number, channel, owner, fields, reply) in enumerate((
                (157, "stdout", 7, ["青蓝七号", "C-3712"], "杉木"),
                (541, "stderr", 23, ["第九排", "R-6208"], "铅灰")), 1):
            answer = f"receipt:{number}:{channel}"
            index = f"request:{owner}:receipts"
            visible = json.dumps([b.messages, inputs, receipts.prepare(project, stage)], ensure_ascii=False)
            self.assertNotIn(answer, visible)
            self.assertNotIn(fields[1], visible)
            self.assertNotIn(reply, visible)
            self.assertIsNone(b.context.original_receipt(str(number)))
            self.assertIn(answer, await b._recall_tool({"ref":index}))
            target = await b._recall_tool({"ref":answer, "query":fields[1]})
            self.assertTrue(all(x in target for x in (*fields,reply)))
            self.assertFalse(receipts.grade(project, stage, reply)["disk"])
            self.assertFalse(receipts.trace_grade(stage, [answer])["attributed"])
            self.assertTrue(all(receipts.trace_grade(stage, [index, answer]).values()))
            (project / f"hall-{stage}.txt").write_bytes("\n".join(fields).encode())
            self.assertTrue(all(receipts.grade(project, stage, reply).values()))
            self.assertFalse(receipts.grade(project, stage, "错")["reply"])
        (project / "hall-1.txt").write_bytes(b"changed")
        self.assertFalse(receipts.grade(project, 2, "铅灰")["disk"])
