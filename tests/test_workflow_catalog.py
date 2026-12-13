"""Independent edits and fixed final expectations, no network."""
from pathlib import Path
import tempfile
import unittest

from bench.workflows import catalog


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
