"""Provider-visible file calls remain distinct from assistant text and cannot execute on replay."""
import json
from src import Command, ExecutionResult
from src.context import ContextManager
from src.feedback import project_file_actions
from test_decision_checks import DecisionFixture


class ActionHistoryTests(DecisionFixture):
    async def test_restored_file_call_is_visible_exactly_once_without_repeating_writes(self):
        a = await self.setup_agent(['<tf-write id="1" path="a.txt">first</tf-write>OK.'])
        await a.run("Save a.")
        self.assertEqual(a.last_answer, "OK.")
        self.assertEqual(a.messages[-1]["content"], "OK.")
        self.assertEqual(a.messages[-1]["_thinkflow_actions"], ["receipt:1"])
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
