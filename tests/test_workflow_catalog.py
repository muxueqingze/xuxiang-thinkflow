"""Independent edits and fixed final expectations, no network."""
from pathlib import Path
import tempfile
import unittest

from bench.workflows import catalog
from tests.decision_fixture import DecisionFixture


class CatalogDeliveryTests(DecisionFixture):
    async def test_another_valid_looking_identifier_is_not_the_requested_cell(self):
        self.root = self.root / "project"
        self.root.mkdir()
        task = catalog.prepare(self.root, 1)
        a = await self.setup_agent(
            ['<tf-read id="1" path="README.md"/>', '<tf-read id="3" path="catalog.tsv" limit="1"/>',
             '<tf-grep id="4">{"pattern":"JX-04227","path":"catalog.tsv"}</tf-grep>'],
            ['<tf-edit id="5" path="catalog.tsv"><old>JX-04227\tB-11\t在册</old>'
             '<new>JX-04227\tM-08\t在册</new></tf-edit>柳影·北馆'],
            ['溪-676'])
        await a.run(task)
        self.assertEqual(self.answer(), "溪-676")
        self.assertEqual(len(self.bodies), 3)
        self.assertEqual([r.tool for r in a.context.records], ["read", "read", "grep", "edit"])
        self.assertTrue(all(catalog.grade(self.root, 1, a.last_answer).values()))
        self.assertNotIn(a.executor.write_key('catalog.tsv'), a.to_snapshot()['read_baselines']['full'])

    async def test_six_restarts_with_the_original_tasks_and_a_premature_handoff_each_time(self):
        self.root = self.root / "project"
        self.root.mkdir()
        snapshot = None
        for stage, answer in enumerate(("溪-676", "溪-314", "C-19", "M-08", "兰-77", "柳影·北馆"), 1):
            task = catalog.prepare(self.root, stage)
            actual = (self.root / "catalog.tsv").read_text(encoding="utf8").splitlines()
            expected = catalog.catalog(stage).decode().splitlines()
            changes = [i for i, (a, b) in enumerate(zip(actual, expected, strict=True)) if a != b]
            ids = iter(range(stage * 10, stage * 10 + 10))
            reads = [f'<tf-read id="{next(ids)}" path="handover.txt"/>']
            reads.extend(f'<tf-read id="{next(ids)}" path="catalog.tsv" offset="{n + 1}" limit="1"/>' for n in changes)
            edits = [f'<tf-edit id="{next(ids)}" path="catalog.tsv"><old>{actual[n]}</old>'
                     f'<new>{expected[n]}</new></tf-edit>' for n in changes]
            # Simulate a provider wanting to publish early despite seeing the current form.
            text = "premature" if stage < 6 else catalog.handover(stage).decode()
            edits.append(f'<tf-write id="{next(ids)}" path="handover.txt">{text}</tf-write>')
            a = await self.setup_agent(reads, edits, [answer])
            if snapshot:
                a.load_snapshot(snapshot)
            self.assertIsNone(a.config.security.write_roots)
            await a.run(task)
            self.assertEqual(a.stopped_reason, "completed")
            self.assertEqual(self.answer(), answer)
            last = a.context.records[-1]
            self.assertEqual(last.path, "handover.txt")
            self.assertEqual("delivery_deferred" in last.error, stage < 6)
            checks = catalog.grade(self.root, stage, a.last_answer)
            self.assertTrue(all(checks.values()), checks)
            a.compact(force=True)
            snapshot = a.to_snapshot()


class CatalogWorkflowTests(unittest.TestCase):
    def test_six_handoffs_authorized_fields_only_and_final_exact_copy(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sheet = root / "catalog.tsv"
        edits = [{4227: ["M-08", "在册"]}, {5542: ["K-03", "待点"], 6739: ["K-03", "待点"]},
                 {4227: ["C-19", "归架"]}, {6739: ["M-08", "归架"]}, {5542: ["K-03", "归架"]}, {}]
        answers = ["溪-676", "溪-314", "C-19", "M-08", "兰-77", "柳影·北馆"]
        for stage, (patch, answer) in enumerate(zip(edits, answers, strict=True), 1):
            catalog.prepare(root, stage)
            rows = sheet.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(rows), 10001)
            self.assertGreater(sum(map(len, rows)), 200000)
            for number, fields in patch.items():
                row = rows[number].split("\t")
                self.assertEqual(row[0], f"JX-{number:05}")
                row[1:3] = fields
                rows[number] = "\t".join(row)
            sheet.write_bytes(("\n".join(rows) + "\n").encode())
            if stage == 6:
                (root / "handover.txt").write_bytes((
                    "封签=柳影·北馆\n编号\t柜号\t状态\t印号\n"
                    "JX-04227\tC-19\t归架\t松-21\nJX-05542\tK-03\t归架\t兰-77\n"
                    "JX-06739\tM-08\t归架\t溪-314\n复核员=杨橙\n").encode())
            self.assertTrue(all(catalog.grade(root, stage, answer).values()))
        self.assertFalse(catalog.grade(root, 6, "柳影北馆")["reply"])
        sheet.write_bytes(sheet.read_bytes().replace("按原架次序交接".encode(), b""))
        self.assertFalse(catalog.grade(root, 6, answers[-1])["disk"])
