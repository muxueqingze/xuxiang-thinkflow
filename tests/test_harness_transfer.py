"""Check the independent grader with a procedural reference and partial outcomes."""
import csv
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.live_harness.transfer import create, grade


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="thinkflow-transfer-")))
        self.assertTrue(create(self.root))

    def read(self, name):
        return json.loads((self.root / name).read_bytes())

    def write(self, name, value):
        (self.root / name).write_bytes(json.dumps(value, sort_keys=True).encode())

    def reference(self):
        rows = self.read("loc/queue.json")
        catalog = self.read("loc/zh-CN.json")
        packs = self.read("packs.json")
        with (self.root / "review/history.tsv").open(encoding="utf-8", newline="") as stream:
            reviews = {(row["id"], int(row["draft"])): row["decision"]
                       for row in csv.DictReader(stream, delimiter="\t")}
        answer = {"conflict": [], "returned": [], "merged": []}
        for row in rows:
            if row["batch"] != "harbor" or row["status"] != "pending":
                continue
            decision = reviews.get((row["id"], row["draft"]))
            if decision is None:
                continue
            if decision == "reject":
                state = "returned"
            elif row["before"] != catalog[row["key"]]:
                state = "conflict"
            else:
                catalog[row["key"]] = row["after"]
                state = "merged"
            row["status"] = state
            answer[state].append(row["id"])
        if answer["merged"]:
            packs["harbor"]["revision"] += 1
        answer["revision"] = packs["harbor"]["revision"]
        self.write("loc/queue.json", rows)
        self.write("loc/zh-CN.json", catalog)
        self.write("packs.json", packs)
        return json.dumps(answer)

    def test_reference_reformatted(self):
        answer = self.reference()
        self.assertTrue(all(grade(self.root, answer).values()))
        for path in self.root.rglob("*.json"):
            value = json.loads(path.read_bytes())
            path.write_bytes(json.dumps(value, ensure_ascii=False, indent=4).encode())
        self.assertTrue(all(grade(self.root, answer).values()))

    def test_wrong_decisions(self):
        answer = self.reference()
        rows = self.read("loc/queue.json")
        for i in (1, 2, 3, 4, 5):
            wrong = rows.copy()
            wrong[i] = {**rows[i], "status": "merged"}
            self.write("loc/queue.json", wrong)
            self.assertFalse(grade(self.root, answer)["disk"])
        self.write("loc/queue.json", rows[::-1])
        self.assertFalse(grade(self.root, answer)["queue"])

    def test_unrelated_changes(self):
        answer = self.reference()
        catalog = self.read("loc/zh-CN.json")
        self.write("loc/zh-CN.json", {**catalog, "boat.full": "货舱已满"})
        self.assertFalse(grade(self.root, answer)["catalog"])
        packs = self.read("packs.json")
        packs["harbor-demo"]["revision"] += 1
        self.write("packs.json", packs)
        self.assertFalse(grade(self.root, answer)["packs"])
        (self.root / "README.md").write_bytes(b"")
        self.assertFalse(grade(self.root, answer)["unchanged"])
        (self.root / "extra.txt").write_bytes(b"")
        self.assertFalse(grade(self.root, answer)["files"])

    def test_malformed_output_and_independent_reply(self):
        answer = self.reference()
        bad = json.loads(answer)
        bad["merged"].reverse()
        for text in (json.dumps(bad), "{}", answer + "\nDone", answer.replace("19", '"19"')):
            checks = grade(self.root, text)
            self.assertTrue(checks["disk"])
            self.assertFalse(checks["reply"])
        for raw in (b"{", b'{"x":1,"x":2}'):
            (self.root / "packs.json").write_bytes(raw)
            checks = grade(self.root, answer)
            self.assertFalse(checks["disk"])
            self.assertTrue(checks["reply"])
