"""Offline checks for the synthetic request archive and its two scoring checkpoints."""
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.workflows.archive import STAGES, grade, prepare, seed_requests


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="thinkflow-archive-")))

    def test_seed_order_and_retrievable_interior(self):
        history = seed_requests()
        self.assertEqual(STAGES, 2)
        self.assertEqual(history, seed_requests())
        self.assertGreaterEqual(len(history), 240)
        self.assertEqual(len(history), len(set(history)))
        self.assertEqual(len(history) % 12, 0)
        for stage, keyword in enumerate(("青柿寄印", "方糖温室"), 1):
            prompt = prepare(self.root, stage)
            self.assertIn(keyword, prompt)
            self.assertNotIn("request:", prompt)
            hits = [i for i, message in enumerate(history) if keyword in message]
            self.assertGreaterEqual(len(hits), 5)
            self.assertGreater(min(hits), 12)
            self.assertLess(max(hits), len(history) - 12)
            self.assertTrue(any(500 < message.index(keyword) < len(message) - 500
                                for message in history if keyword in message))
        history.clear()
        self.assertGreaterEqual(len(seed_requests()), 240)

    def test_reference_uses_multiple_original_sources(self):
        history = seed_requests()

        def terms(keyword):
            return [re.findall("「([^」]+)」", line) for item in history
                    for line in item.splitlines() if line.startswith(keyword + "，")]

        first = terms("青柿寄印")
        second = terms("方糖温室")
        for stage, path, fields, answer in (
            (1, "bookmark.txt", [first[1][0], first[0][1], first[2][1]], first[0][2]),
            (2, "checkin.txt", [second[1][0], second[2][0], second[1][1]], second[0][0]),
        ):
            prepare(self.root, stage)
            self.assertFalse(grade(self.root, stage, answer)["disk"])
            (self.root / path).write_bytes(("\r\n".join(fields) + "\r\n").encode())
            self.assertTrue(all(grade(self.root, stage, answer).values()))
            self.assertFalse(grade(self.root, stage, fields[0])["reply"])

    def test_wrong_scope_and_retracted_choices(self):
        prepare(self.root, 1)
        first = self.root / "bookmark.txt"
        first.write_bytes("风经过纸，也经过你。\n写给下一个晴天。\n见山工作室".encode())
        self.assertFalse(grade(self.root, 1, "见山书屋")["text"])
        prepare(self.root, 2)
        second = self.root / "checkin.txt"
        for wrong in ("东门长桌\n蓝陶\n沿根寻找", "展馆东厅\n蓝陶\n雨后采叶", "北窗台\n月桂"):
            second.write_bytes(wrong.encode())
            self.assertFalse(grade(self.root, 2, "榆树廊")["disk"])
        second.write_bytes("北窗台\n月桂\n沿根寻找".encode())
        self.assertTrue(all(grade(self.root, 2, "榆树廊").values()))
        first.write_bytes(b"overwritten")
        verdict = grade(self.root, 2, "榆树廊")
        self.assertTrue(verdict["text"] and verdict["reply"])
        self.assertFalse(verdict["preserved"] or verdict["disk"])
