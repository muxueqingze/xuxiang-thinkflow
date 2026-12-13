"""File-tool roots apply to real targets, including Windows junctions."""
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.executor import Executor
from src.parser import Command
from src.security import SecurityPolicy


class WriteRootTests(unittest.IsolatedAsyncioTestCase):
    async def test_readable_inputs_and_narrower_write_destinations(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work = root / "project"
        work.mkdir()
        (work / "input").write_bytes(b"old")
        policy = SecurityPolicy.from_config({"security": {"write_roots": [
            "tmp/../输出", str(work / "ok.txt"), "../elsewhere"]}}, str(work))
        executor = Executor(str(work), security=policy)
        self.addCleanup(executor.close)
        self.assertTrue((await executor.read("input")).success)
        for command in (
            Command("1", "copy", path="input", dest="输出/nested/a.txt"),
            Command("2", "write", path="./ok.txt", content="ok"),
        ):
            result = await executor.execute(command)
            self.assertTrue(result.success, result.error)
        self.assertEqual((work / "输出/nested/a.txt").read_bytes(), b"old")
        for command in (
            Command("3", "write", path="ok.txt.bak", content="blocked"),
            Command("4", "touch", path="input"),
            Command("5", "append", path="输出/../input", content="bad"),
            Command("6", "mkdir", path="输出2"),
            Command("7", "copy", path="ok.txt", dest="input"),
            Command("8", "edit", path="input", old_text="old", new_text="bad", match="file"),
            Command("9", "write", path="../elsewhere", content="bad"),
        ):
            with self.subTest(command=command):
                result = await executor.execute(command)
                self.assertFalse(result.success, result)
                self.assertIn("允许范围", result.error)
        self.assertEqual((work / "input").read_bytes(), b"old")
        self.assertFalse((root / "elsewhere").exists())

    async def test_empty_list_prevents_writes_and_profile_changes_keep_the_limit(self):
        with tempfile.TemporaryDirectory() as cwd:
            policy = SecurityPolicy.from_config({"security": {"write_roots": []}}, cwd)
            executor = Executor(cwd, security=policy.with_profile("open", cwd))
            self.addCleanup(executor.close)
            result = await executor.execute(Command("1", "touch", path="out"))
            self.assertIn("write_roots", result.error)
            self.assertFalse(Path(cwd, "out").exists())

    def test_invalid_write_roots_fail_at_configuration_time(self):
        for value in ("dir", ["  "], [1], {}, True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "security.write_roots"):
                SecurityPolicy.from_config({"security": {"write_roots": value}}, ".")


class LinkedPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_link_cannot_escape_file_tool_root(self):
        with tempfile.TemporaryDirectory(prefix="thinkflow-paths-") as temp:
            root = Path(temp)
            workspace, outside = root / "workspace", root / "outside"
            workspace.mkdir()
            outside.mkdir()
            (outside / "original.txt").write_text("private", encoding="utf-8")
            (workspace / "inside.txt").write_text("inside", encoding="utf-8")
            link = workspace / "link"
            if os.name == "nt":
                result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            else:
                link.symlink_to(outside, target_is_directory=True)
            try:
                executor = Executor(cwd=str(workspace))
                commands = [
                    Command(id="1", tool="write", path="link/new.txt", content="forbidden"),
                    Command(id="2", tool="read", path="link/original.txt"),
                    Command(id="3", tool="copy", path="link/original.txt", dest="copied.txt"),
                    Command(id="4", tool="copy", path="inside.txt", dest="link/copied.txt"),
                ]
                for command in commands:
                    result = await executor.execute(command)
                    self.assertFalse(result.success, command)
                    self.assertIn("允许范围", result.error)
                self.assertFalse((outside / "new.txt").exists())
                self.assertFalse((outside / "copied.txt").exists())
                self.assertFalse((workspace / "copied.txt").exists())
                self.assertEqual((outside / "original.txt").read_text(encoding="utf-8"), "private")
            finally:
                # Remove this test-owned link only; never recurse into its target.
                os.rmdir(link) if os.name == "nt" else link.unlink()


if __name__ == "__main__":
    unittest.main()
