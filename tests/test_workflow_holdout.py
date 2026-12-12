"""Offline scoring checks with an independent procedural reference."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.workflows.holdout import grade, prepare


class WorkflowHoldoutTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory(prefix="thinkflow-workflow-"))) / "project"

    def read(self, name):
        return json.loads((self.work / name).read_bytes())

    def write(self, name, data):
        (self.work / name).write_bytes(json.dumps(data, sort_keys=True).encode())

    def reference(self, stage):
        requests = self.read("requests.json")
        stock = self.read("store/stock.json")
        board = self.read("desk/board.json")
        if stage == 3:
            for row in requests:
                if row["group"] == "东堤组" and row["active"]:
                    row["kits"] = 2
                if row["group"] == "草木组":
                    row["active"] = False
            stock["reserve"] = 4
            self.write("requests.json", requests)

        available = stock["total"] - stock["reserve"] - stock["repair"]
        board.update(ready=[], waiting=[])
        for row in requests:
            if row["active"]:
                if row["kits"] > available:
                    board["waiting"].append(row["id"])
                else:
                    board["ready"].append(row["id"])
                    available -= row["kits"]
        stock["free"] = available
        self.write("store/stock.json", stock)
        self.write("desk/board.json", board)
        answer = {"free": available}
        if stage != 2:
            answer["ready"] = board["ready"]
        if stage != 1:
            answer["waiting"] = board["waiting"]
        return json.dumps(answer, indent=2)

    def test_three_independent_checkpoints(self):
        for stage in (1, 2, 3):
            with self.subTest(stage=stage):
                self.assertTrue(prepare(self.work, stage))
                self.assertFalse(grade(self.work, stage, "")["disk"])
                answer = self.reference(stage)
                self.assertTrue(all(grade(self.work, stage, answer).values()))
                wrong = grade(self.work, stage, "{}")
                self.assertTrue(wrong["disk"])
                self.assertFalse(wrong["reply"])

    def test_external_update_and_preservation(self):
        prepare(self.work, 1)
        self.reference(1)
        old = self.read("store/stock.json")
        previous = self.read("desk/board.json")
        prepare(self.work, 2)
        self.assertEqual(self.read("desk/board.json"), previous)
        current = self.read("store/stock.json")
        self.assertNotEqual(old["repair"], current["repair"])
        self.assertNotEqual(old["note"], current["note"])
        answer = self.reference(2)
        current = self.read("store/stock.json")
        self.write("store/stock.json", {**current, "note": old["note"]})
        checks = grade(self.work, 2, answer)
        self.assertTrue(checks["reply"])
        self.assertFalse(checks["stock"])
        self.assertFalse(checks["disk"])

    def test_recovery_and_final_scope(self):
        # Deliberately omit the previous updates. A later checkpoint can still pass.
        for stage in (1, 2, 3):
            prepare(self.work, stage)
        answer = self.reference(3)
        self.assertTrue(all(grade(self.work, 3, answer).values()))
        original = self.read("requests.json")
        wrong = [row for row in original if row["active"]]
        self.write("requests.json", wrong)
        self.assertFalse(grade(self.work, 3, answer)["disk"])
        self.write("requests.json", original)
        board = self.read("desk/board.json")
        board["ready"].reverse()
        self.write("desk/board.json", board)
        self.assertFalse(grade(self.work, 3, answer)["board"])

    def test_malformed_data_and_wrong_types(self):
        prepare(self.work, 1)
        answer = self.reference(1)
        value = json.loads(answer)
        value["free"] = str(value["free"])
        self.assertFalse(grade(self.work, 1, json.dumps(value))["reply"])
        (self.work / "store/stock.json").write_bytes(b"{")
        self.assertFalse(grade(self.work, 1, answer)["stock"])
        (self.work / "README.md").write_bytes(b"changed")
        self.assertFalse(grade(self.work, 1, answer)["guide"])
        (self.work / "extra.txt").write_bytes(b"")
        self.assertFalse(grade(self.work, 1, answer)["files"])
