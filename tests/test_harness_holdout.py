"""Positive and negative cases for the separate holdout grader."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.live_harness.holdout import create, grade


class HoldoutTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="thinkflow-holdout-")))
        self.assertTrue(create(self.root))
        self.module = self.root / "shuttle/times.py"
        self.config = self.root / "data/windows.json"
        self.output = self.root / "public/board.json"

    def reference(self):
        self.module.write_bytes(self.module.read_bytes().replace(
            b"range(first, close, every)", b"range(first, close - ride + 1, every)"))
        routes = json.loads((self.root / "data/routes.json").read_bytes())
        route, = [r for r in routes if r["name"] == "南岸线" and r["status"] == "active"]
        windows = json.loads(self.config.read_bytes())
        board = json.loads(self.output.read_bytes())

        def selected(rows):
            row, = [r for r in rows if r["code"] == route["code"] and r["day"] == "weekend"]
            return row

        window = selected(windows)
        window["first"] += 10
        window["every"] = 25
        self.config.write_bytes(json.dumps(windows, sort_keys=True).encode())
        time = window["first"]
        departures = []
        while time + route["ride"] <= window["close"]:
            h, m = divmod(time, 60)
            departures.append(f"{h:02}:{m:02}")
            time += window["every"]
        selected(board)["times"] = departures
        self.output.write_bytes(json.dumps(board).encode())
        return json.dumps({"last": departures[-1], "count": len(departures), "code": route["code"]})

    def test_reference_and_equivalence(self):
        answer = self.reference()
        self.assertTrue(all(grade(self.root, answer).values()))
        self.module.write_bytes(self.module.read_bytes().replace(b"close - ride + 1", b"1 + close - ride"))
        self.assertTrue(all(grade(self.root, answer).values()))

    def test_static_rejections(self):
        answer = self.reference()
        source = self.module.read_bytes()
        for bad in (source.replace(b"close - ride + 1", b"close - ride"),
                    source.replace(b"close - ride + 1", b"1156"),
                    source + b"\nraise RuntimeError()\n", b"def invalid("):
            self.module.write_bytes(bad)
            self.assertFalse(grade(self.root, answer)["disk"])

    def test_partial_and_unrelated_changes(self):
        original = self.output.read_bytes()
        answer = self.reference()
        self.output.write_bytes(original)
        self.assertFalse(grade(self.root, answer)["board"])
        self.config.write_bytes(self.config.read_bytes().replace(b"1020", b"1030"))
        self.assertFalse(grade(self.root, answer)["windows"])
        (self.root / "data/routes.json").write_bytes(b"[]")
        self.assertFalse(grade(self.root, answer)["unchanged"])

    def test_reply_is_independent(self):
        answer = self.reference()
        for bad in (answer + "\nDone", "{}", answer.replace('"count": 6', '"count": "6"')):
            checks = grade(self.root, bad)
            self.assertTrue(checks["disk"])
            self.assertFalse(checks["reply"])
