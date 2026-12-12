"""Independent edits on the real workspace module, without importing the candidate."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.workflows import maintenance as task


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory(prefix="thinkflow-maintenance-")))
        self.source = self.work / "src/workspace.py"
        self.limits = self.work / "src/workspace_limits.py"

    def edit(self, *changes):
        text = self.source.read_text(encoding="utf-8")
        for old, new in changes:
            self.assertIn(old, text)
            text = text.replace(old, new)
        self.source.write_text(text, encoding="utf-8")

    def reference(self, stage):
        if stage == 1:
            self.edit(("IGNORED_DIRS =", "MAX_TOTAL_BYTES = 327_680\nIGNORED_DIRS ="),
                      ("total > MAX_FILE_BYTES", "total > MAX_TOTAL_BYTES"),
                      ("合计不能超过128", "合计不能超过320"))
            return "320"
        if stage == 2:
            self.edit(("128 * 1024", "1024 * 192"), ("文件超过128", "文件超过192"))
            return "196608"
        if stage == 3:
            self.edit(("MAX_FILE_BYTES = 1024 * 192\nMAX_TOTAL_BYTES = 327_680", ""),
                      ("from .security", "from .workspace_limits import (MAX_TOTAL_BYTES, MAX_FILE_BYTES)\nfrom .security"))
            self.limits.write_text("MAX_TOTAL_BYTES = 320*1024\nMAX_FILE_BYTES = 196608\n", encoding="utf-8")
            return "MAX_TOTAL_BYTES"
        if stage == 4:
            self.limits.write_text("MAX_TOTAL_BYTES = 448*1024\nMAX_FILE_BYTES = 196608\n", encoding="utf-8")
            self.edit(("合计不能超过320", "合计不能超过448"), ("len(attachments) > 8", "len(attachments) > 12"),
                      ("最多附加8个", "最多附加12个"))
            return "12000"
        if stage == 5:
            self.edit(("entry.name in IGNORED_DIRS or ", ""),
                      ("if query and is_dir:", "if entry.name in IGNORED_DIRS and is_dir:\n"
                                                "                                continue\n"
                                                "                            if query and is_dir:"),
                      ("'.git'", '".mypy_cache", ".git", ".ruff_cache"'))
            return "is_dir"
        if stage == 6:
            self.edit(('".mypy_cache", ', ""), ("len(query) > 200", "len(query) > 256"),
                      ("最多200字符", "最多256字符"))
            return ".pytest_cache"
        self.edit((">= 500", ">= 360"), ("len(attachments) > 12", "len(attachments) > 10"),
                  ("最多附加12个", "最多附加10个"))
        return "360/10"

    def advance(self, until):
        for stage in range(1, until + 1):
            task.prepare(self.work, stage)
            self.assertFalse(task.grade(self.work, stage, "")["disk"])
            answer = self.reference(stage)
            self.assertTrue(all(task.grade(self.work, stage, answer).values()), stage)
            self.assertFalse(task.grade(self.work, stage, "bad")["reply"])

    def test_seven_handoffs_and_final_inventory(self):
        self.assertEqual(task.STAGES, 7)
        self.advance(task.STAGES)
        self.limits.write_text("MAX_TOTAL_BYTES = 320*1024\nMAX_FILE_BYTES = 196608\n", encoding="utf-8")
        self.assertFalse(task.grade(self.work, 7, "360/10")["limits"])

    def test_local_mistake_is_not_counted_again_on_unrelated_changes(self):
        task.prepare(self.work, 1)
        task.prepare(self.work, 2)
        self.assertTrue(all(task.grade(self.work, 2, self.reference(2)).values()))

    def test_colleague_edits_must_survive(self):
        self.advance(4)
        self.edit(("本次提交的附件", "附件"))
        self.assertFalse(task.grade(self.work, 4, "12000")["target"])
        self.edit(("附件合计不能超过", "本次提交的附件合计不能超过"), ("12000", "10000"))
        self.assertFalse(task.grade(self.work, 4, "12000")["preserved"])

    def test_directory_logic_and_late_edits_are_checked(self):
        self.advance(6)
        self.edit(('".pytest_cache", ', ""))
        self.assertFalse(task.grade(self.work, 6, ".pytest_cache")["disk"])
        self.edit(('".git"', '".pytest_cache", ".git"'), ("in IGNORED_DIRS and is_dir", "in IGNORED_DIRS"))
        self.assertFalse(task.grade(self.work, 6, ".pytest_cache")["disk"])

    def test_no_execution_or_collateral_changes(self):
        self.advance(1)
        for change in ("raise RuntimeError('must never run')", "if invalid:", "MAX_TOTAL_BYTES = 0"):
            with self.subTest(change=change):
                original = self.source.read_bytes()
                self.source.write_bytes(original + b"\n" + change.encode())
                self.assertFalse(task.grade(self.work, 1, "320")["disk"])
                self.source.write_bytes(original)
        (self.work / "extra.txt").write_bytes(b"extra")
        self.assertFalse(task.grade(self.work, 1, "320")["disk"])
