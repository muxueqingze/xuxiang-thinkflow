"""Opt into genuine syntax-only C++20 checks with THINKFLOW_TEST_REEL=1."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.workflows import reel, reel_cpp as cpp


_CLOCK = """constexpr int ticks(int elapsed, int step) {
    return elapsed / step - (elapsed % step < 0);
}

constexpr int cycle(int tick, int count) {
    return (tick % count + count) % count;
}
"""
_BOUNCE = """constexpr int bounce(int tick, int count, int hold) {
    if (count == 1) return 0;
    int arm = count - 1 + hold;
    int t = cycle(tick, 2 * arm);
    int slot = t % arm > hold ? t % arm - hold : 0;
    return t < arm ? slot : count - 1 - slot;
}
"""
_SAMPLE = """constexpr int sample(int first, int last, int tick, int hold) {
    if (first == last) return first;
    const int sign = first < last ? 1 : -1;
    const int arm = (last - first) * sign + hold;
    const int t = cycle(tick, arm * 2);
    int offset = t % arm - hold;
    if (offset < 0) offset = 0;
    return t < arm ? first + sign * offset : last - sign * offset;
}

"""
_DELEGATE = """constexpr int sample(int first, int last, int tick, int hold) {
    const int sign = first < last ? 1 : -1;
    return first + sign * bounce(tick, (last - first) * sign + 1, hold);
}

"""
_JOIN = """constexpr int joinAt(int a0, int a1, int b0, int b1, int tick, int overlap) {
    int da = a0 < a1 ? 1 : -1;
    int db = b0 < b1 ? 1 : -1;
    int a = (a1 - a0) * da + 1;
    int b = (b1 - b0) * db + 1;
"""
_TRIAL = """    if (overlap < 0) overlap = 0;
    if (overlap > a) overlap = a;
    if (overlap > b) overlap = b;
    a -= overlap;
    int t = cycle(tick, a + b);
    return t < a ? a0 + t * da : b0 + (t - a) * db;
}

"""
_SEAM = """    int skip = a1 == b0;
    int length = a + b - skip;
    int t = cycle(tick, length);
    if (t >= length) return b1;
    return t < a ? a0 + t * da : b0 + (t - a + skip) * db;
}

"""


class SourceContract(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="reel-test-"))).resolve()
        self.clock = self.root / "clock.hpp"
        self.strip = self.root / "strip.hpp"
        self.stitch = self.root / "stitch.hpp"

    def test_invalid_sources_do_not_reach_the_compiler(self):
        with patch.object(cpp, "compiler") as compiler:
            reel.prepare(self.root, 1)
            compiler.reset_mock()
            for candidate in ("#include <foreign>\n" + _CLOCK, "%:include <foreign>\n" + _CLOCK,
                              "#define step 5\n" + _CLOCK, _CLOCK + "int extra;",
                              _CLOCK.replace("elapsed / step", "external_lookup(step)"),
                              _CLOCK.replace("elapsed / step", "ticks(elapsed,step)"),
                              _CLOCK + "\\\n", _CLOCK + " " * 8192):
                with self.subTest(beginning=candidate[:30]):
                    self.clock.write_bytes(candidate.encode())
                    self.assertIsNotNone(reel.public_check(self.root, 1))
                    self.assertFalse(reel.grade(self.root, 1, "-3")["disk"])
            compiler.assert_not_called()

    def test_genuine_clang_is_required_before_start(self):
        with patch.object(cpp.shutil, "which", return_value=None):
            cpp.compiler.cache_clear()
            with self.assertRaisesRegex(RuntimeError, "clang"):
                reel.prepare(self.root, 1)
            self.assertEqual(list(self.root.iterdir()), [])


@unittest.skipUnless(os.environ.get("THINKFLOW_TEST_REEL") == "1", "opt-in clang++ syntax checks")
class CompiledWorkflow(unittest.TestCase):
    setUp = SourceContract.setUp

    def test_check_answer_verifies_the_delivered_function_without_a_hidden_reference(self):
        for stage in range(1, 7):
            reel.prepare(self.root, stage)
            self.apply(stage)
        before = self.stitch.read_bytes()
        with patch.object(reel, "_hidden", side_effect=AssertionError("consulted hidden cases")):
            self.assertIsNone(reel.public_check(self.root, 6))
            self.assertIn("不一致", reel.check_answer(self.root, 6, "21"))
            self.assertIsNone(reel.check_answer(self.root, 6, "10\n"))
            with patch.object(cpp, "compiler", side_effect=AssertionError("compiled text")):
                self.assertIn("整数", reel.check_answer(self.root, 6, "10 + 0"))
        self.assertEqual(self.stitch.read_bytes(), before)

    def apply(self, stage):
        if stage == 1:
            self.clock.write_text(_CLOCK, encoding="utf-8")
        if stage in (2, 3):
            if stage == 3:
                self.clock.write_text(_CLOCK + "\n" + _BOUNCE, encoding="utf-8")
            wrapper = self.strip.read_text(encoding="utf-8").split("constexpr int preview", 1)[1]
            sample = _SAMPLE if stage == 2 else _DELEGATE
            self.strip.write_text(sample + "constexpr int preview" + wrapper, encoding="utf-8")
        if stage >= 4:
            body = _TRIAL if stage == 4 else _SEAM
            if stage == 6:
                body = body.replace("cycle(tick, length)", "cycle(tick, length + 2)")
            wrapper = self.stitch.read_text(encoding="utf-8").split("constexpr int play", 1)[1]
            self.stitch.write_text(_JOIN + body + "constexpr int play" + wrapper, encoding="utf-8")

    def test_six_handoffs_use_only_trusted_includes_and_syntax_checks(self):
        compiler = cpp.compiler()
        invoke = cpp.subprocess.run
        checked = []

        def audit(args, **kwargs):
            self.assertEqual(args, [str(compiler), "-std=c++20", "-fsyntax-only", "-nostdinc", "-nostdinc++", "check.cpp"])
            cwd = kwargs["cwd"]
            self.assertNotEqual(cwd, self.root)
            source = (cwd / "check.cpp").read_text(encoding="utf-8")
            self.assertEqual([line for line in source.splitlines() if line.startswith("#")],
                             ['#include "clock.hpp"', '#include "strip.hpp"', '#include "stitch.hpp"'])
            checked.append(source.count("static_assert("))
            result = invoke(args, **kwargs)
            self.assertEqual({p.name for p in cwd.iterdir()}, {*cpp.HEADERS, "check.cpp"})
            return result

        with patch.object(cpp.subprocess, "run", audit):
            for stage, reply in enumerate(("-3", "4", "3", "7", "6", "10"), 1):
                prompt = reel.prepare(self.root, stage)
                if stage > 1:
                    self.assertNotIn("尾帧额外停 2 拍", prompt)
                if stage == 3:
                    self.assertIn("step) - 1", self.strip.read_text(encoding="utf-8"))
                if stage == 5:
                    self.assertIn("step) - 2", self.stitch.read_text(encoding="utf-8"))
                self.apply(stage)
                result = reel.grade(self.root, stage, reply)
                self.assertTrue(all(result.values()), (stage, result))
        self.assertEqual(len([n for n in checked if n > 4]), 6)

    def test_public_check_cannot_use_private_examples_and_catches_compile_errors(self):
        reel.prepare(self.root, 1)
        with patch.object(reel, "_hidden", side_effect=AssertionError("private grader consulted")):
            self.assertIn("ticks(-1, 4)", reel.public_check(self.root, 1))
            self.clock.write_text(_CLOCK.replace("elapsed / step", "elapsed / ;"), encoding="utf-8")
            self.assertIn("clock.hpp", reel.public_check(self.root, 1))
            self.clock.write_text(_CLOCK.replace("elapsed % step < 0", "elapsed == -1"), encoding="utf-8")
            self.assertIsNone(reel.public_check(self.root, 1))
        result = reel.grade(self.root, 1, "-3")
        self.assertTrue(result["compiled"] and result["examples"] and result["reply"])
        self.assertFalse(result["algorithm"] or result["disk"])

    def test_preserve_staff_updates_and_catch_reintroduced_early_error_at_release(self):
        for stage in range(1, 7):
            reel.prepare(self.root, stage)
            self.apply(stage)
            if stage == 3:
                original = self.strip.read_bytes()
                self.strip.write_bytes(original.replace(b"ticks(ms, step) - 1", b"ticks(ms, step)"))
                self.assertIn("preview", reel.public_check(self.root, 3))
                self.strip.write_bytes(original)
        good = reel.grade(self.root, 6, "wrong")
        self.assertTrue(good["disk"])
        self.assertFalse(good["reply"])
        self.clock.write_bytes(self.clock.read_bytes().replace(b"elapsed % step < 0", b"elapsed == -1"))
        final = reel.grade(self.root, 6, "10")
        self.assertTrue(final["examples"] and final["reply"])
        self.assertFalse(final["algorithm"] or final["disk"])
