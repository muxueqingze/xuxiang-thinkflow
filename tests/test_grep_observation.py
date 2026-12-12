"""A single grep result can authorize only its actual, delivered characters."""
import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.changes import read_optional_bytes
from src.executor import Executor
from src.parser import Command
from src.workspace_search import iter_entries


class GrepObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="thinkflow-grep-"))).resolve()
        self.executor = Executor(str(self.root))
        self.addCleanup(self.executor.close)
        self.path = self.root / "source.txt"

    async def edit(self, old, new="updated"):
        return await self.executor.execute(Command("edit", "edit", path=self.path.name,
                                                   old_text=old, new_text=new))

    async def test_exact_crlf_range_is_delayed_and_survives_snapshot(self):
        original = "标题\r\n  名称 = 中文 \t\r\n末尾"
        self.path.write_bytes(original.encode())
        hit = await self.executor.grep(r"名称 = 中文[ \t]+$", defer_until_feedback="g1")
        self.assertEqual(hit.content, "source.txt:2:   名称 = 中文")
        self.assertTrue(hit.read_note)
        self.assertIn("read_required", (await self.edit("中文")).error)
        snapshot = json.loads(json.dumps(self.executor.snapshot_read_baselines()))
        self.executor.restore_read_baselines(snapshot)
        self.executor.deliver_read_feedback({"g1"})
        for unseen in ("标题", "末尾", "中文 ", "\t\r\n", "\n  名称"):
            self.assertIn("read_required", (await self.edit(unseen)).error)
        self.assertTrue((await self.edit("  名称 = 中文", "  名称 = EN")).success)
        self.assertEqual(self.path.read_bytes(), original.replace("中文", "EN").encode())

    async def test_single_line_never_grants_full_file_operations(self):
        self.path.write_bytes(b"needle")
        hit = await self.executor.grep("needle", self.path.name, max_results=1)
        self.assertTrue(hit.read_note)
        for tool in ("write", "append"):
            result = await self.executor.execute(Command(tool, tool, path=self.path.name, content="blind"))
            self.assertIn("read_required", result.error)
        self.assertTrue((await self.edit("needle")).success)

    async def test_missing_feedback_multiple_results_and_truncation_grant_nothing(self):
        self.path.write_bytes(b"needle one\n")
        await self.executor.grep("needle", defer_until_feedback="omitted")
        self.executor.deliver_read_feedback(set())
        self.assertIn("read_required", (await self.edit("needle one")).error)
        (self.root / "second.txt").write_bytes(b"needle two")
        for limit in (0, 1, 2):
            result = await self.executor.grep("needle", max_results=limit, defer_until_feedback="g")
            self.assertEqual(result.truncated, limit < 2)
            self.assertFalse(result.read_note)
            self.assertFalse(self.executor.has_pending_reads)
        self.path = self.root / "two-matches.txt"
        self.path.write_bytes(b"needle one\nneedle three")
        self.assertFalse((await self.executor.grep("needle", self.path.name)).read_note)
        self.assertIn("read_required", (await self.edit("needle one")).error)

    async def test_invalid_utf8_nul_redaction_and_budget_preserve_existing_search(self):
        for raw, shown in [(b"needle\n\xff", "needle"), (b"\xffneedle", "\ufffdneedle"),
                           (b"needle\n\x00", "needle"), (b"needle password=fixture", "needle password=[REDACTED]")]:
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                result = await self.executor.grep("needle")
                self.assertEqual(result.content, f"source.txt:1: {shown}")
                self.assertFalse(result.read_note)
                self.assertIn("read_required", (await self.edit("needle")).error)
        self.path.write_bytes(b"needle")
        self.executor.output_secrets.add("needle")
        self.assertFalse((await self.executor.grep("needle")).read_note)
        self.executor.output_secrets.clear()
        self.executor.max_read_chars = 5
        self.assertFalse((await self.executor.grep("needle")).read_note)
        self.assertIn("read_required", (await self.edit("needle")).error)

    async def test_changed_unseen_bytes_after_match_invalidate_the_scan_version(self):
        self.path.write_bytes(b"needle\nbefore")
        info = self.path.stat()

        def change_after_scan(*args):
            yield from iter_entries(*args)
            self.path.write_bytes(b"needle\nAFTER!")
            os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns))

        with patch("src.executor.iter_entries", change_after_scan):
            self.assertTrue((await self.executor.grep("needle")).read_note)
        self.assertIn("revision_conflict", (await self.edit("needle")).error)
        self.assertEqual(self.path.read_bytes(), b"needle\nAFTER!")

    async def test_excluded_or_linked_target_cannot_grant(self):
        (self.root / "config.json").write_bytes(b"needle")
        self.assertFalse((await self.executor.grep("needle", "config.json")).success)
        self.assertEqual((await self.executor.grep("needle")).content, "")
        self.path.write_bytes(b"needle")
        link = self.root / "alias.txt"
        try:
            link.symlink_to(self.path)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlinks unavailable: {error}")
        result = await self.executor.grep("needle", link.name)
        self.assertEqual(result.content, "alias.txt:1: needle")
        self.assertFalse(result.read_note)
        self.assertEqual(self.executor.snapshot_read_baselines()["partial"], {})
        self.assertIn("read_required", (await self.edit("needle")).error)

    async def test_no_hit_skips_revalidation_and_raced_hit_remains_search_only(self):
        self.path.write_bytes(b"needle\nafter")
        with patch("src.executor.read_optional_bytes") as verify:
            self.assertEqual((await self.executor.grep("absent")).content, "")
            verify.assert_not_called()
            verify.return_value = b"moved\nneedle"
            result = await self.executor.grep("needle")
            verify.assert_called_once_with(str(self.path))
        self.assertEqual(result.content, "source.txt:1: needle")
        self.assertFalse(result.read_note)
        self.assertIn("read_required", (await self.edit("needle")).error)

    async def test_new_second_match_before_verification_invalidates_the_original_hit(self):
        self.path.write_bytes(b"rate=5\r\ncomment\r\n")

        def changed(path):
            self.path.write_bytes(b"rate=5\r\nRATE=7\r\n")
            return read_optional_bytes(path)

        with patch("src.executor.read_optional_bytes", changed):
            result = await self.executor.grep(r"^rate=\d+$", defer_until_feedback="g")
        self.assertTrue(result.success)
        self.assertEqual(result.content, "source.txt:1: rate=5")
        self.assertFalse(result.read_note)
        self.assertFalse(self.executor.has_pending_reads)
        self.executor.deliver_read_feedback({"g"})
        self.assertIn("read_required", (await self.edit("rate=5")).error)
        self.assertEqual(self.path.read_bytes(), b"rate=5\r\nRATE=7\r\n")

    async def test_cancellation_after_first_result_never_grants_a_range(self):
        self.path.write_bytes(b"needle")
        waiting, released = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()

        def hold(root, workspace, recursive, stopped, readable):
            yield from iter_entries(root, workspace, recursive, stopped, readable)
            loop.call_soon_threadsafe(waiting.set)
            if stopped.wait(2):
                released.set()

        with patch("src.executor.iter_entries", hold):
            task = asyncio.create_task(self.executor.grep("needle", defer_until_feedback="g"))
            await asyncio.wait_for(waiting.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(released.is_set())
        self.assertFalse(self.executor.has_pending_reads)
        self.assertIn("read_required", (await self.edit("needle")).error)
