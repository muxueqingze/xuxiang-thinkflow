"""Check the offline benchmark oracles against complete and partial solutions."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.live_harness.tasks import TASKS, grade, materialize
from bench.live_harness.cases import create, grade as grade_case, fixture


class LiveTaskTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory(prefix="thinkflow-live-task-")))

    def test_exact_tasks_detect_unwanted_changes_and_wrong_reply(self):
        for name in ("pass","fail","locate","bundle","search","approved","pending","rates"):
            work=self.work/name
            create(name,work)
            _, expected, reply, _ = fixture(name)
            for path,payload in expected.items():
                (work/path).parent.mkdir(parents=True,exist_ok=True)
                (work/path).write_bytes(payload)
            self.assertEqual(grade_case(name,work,reply),{"disk":True,"reply":True})
            self.assertFalse(grade_case(name,work,reply+" extra")["reply"])
            (work/"unexpected").write_bytes(b"x")
            self.assertFalse(grade_case(name,work,reply)["disk"])

    def test_inspection_uses_clipped_starts_and_independent_durations(self):
        self.assertEqual(materialize("inspect", self.work), TASKS["inspect"])
        timeline = self.work / "timeline"
        window = json.loads((timeline / "window.json").read_bytes())
        clips = []
        for track in ("audio", "video", "captions"):
            data = json.loads((timeline / f"{track}.json").read_bytes())
            for clip in data["clips"]:
                start = clip["start_ms"] + data["shift_ms"]
                end = min(start + clip["duration_ms"], window["to_ms"])
                visible = max(start, window["from_ms"])
                if clip["enabled"] and end > visible:
                    clips.append((visible, clip["id"], end - visible))
        result = {"total_ms": sum(c[2] for c in clips),
                  "clips": [[name, duration] for _, name, duration in sorted(clips)]}
        answer = json.dumps(result)
        self.assertTrue(all(grade("inspect", self.work, answer).values()))
        result["clips"].reverse()
        self.assertFalse(grade("inspect", self.work, json.dumps(result))["reply"])
        self.assertFalse(grade("inspect", self.work, answer + "\nDone")["reply"])
        (timeline / "audio.json").write_bytes(b"{}")
        self.assertFalse(grade("inspect", self.work, answer)["disk"])

    def apply_maintenance(self):
        self.assertEqual(materialize("maintain", self.work), TASKS["maintain"])
        module = self.work / "cache/keys.py"
        module.write_text(module.read_text(encoding="utf-8").replace(
            "return (project, clip)", "return project, locale.strip().lower(), clip"), encoding="utf-8")
        path = self.work / "cache/policies.json"
        data = json.loads(path.read_bytes())
        data["preview"]["key_rev"] += 1
        data["preview"]["ttl_s"] //= 2
        path.write_bytes(json.dumps(data, sort_keys=True).encode())
        path = self.work / "examples/keys.json"
        examples = json.loads(path.read_bytes())
        for case in examples:
            if case["profile"] == "preview":
                case["expected"] = [case["project"], case["locale"].strip().lower(), case["clip"]]
        path.write_bytes(json.dumps(examples).encode())
        return '{"updated_samples": 2, "key_rev": 5, "ttl_s": 450}'

    def test_maintenance_allows_formatting_but_rejects_unrelated_edits(self):
        answer = self.apply_maintenance()
        self.assertTrue(all(grade("maintain", self.work, answer).values()))
        self.assertFalse(grade("maintain", self.work, "{}")["reply"])
        (self.work / "archive/cache/keys.py").write_bytes(b"changed")
        self.assertFalse(grade("maintain", self.work, answer)["unchanged"])
        (self.work / "extra.py").write_bytes(b"")
        self.assertFalse(grade("maintain", self.work, answer)["files"])

    def test_module_is_checked_statically_including_untouched_functions(self):
        answer = self.apply_maintenance()
        path = self.work / "cache/keys.py"
        correct = path.read_bytes()
        for incorrect in (correct.replace(b".strip()", b""), correct.replace(b'"export"', b'"wrong"'),
                          b"def incomplete(", b"raise RuntimeError()\n" + correct):
            path.write_bytes(incorrect)
            verdict = grade("maintain", self.work, answer)
            self.assertFalse(verdict["key"])
            self.assertFalse(verdict["disk"])

    def test_maintenance_rejects_partial_examples_and_global_policy_changes(self):
        answer = self.apply_maintenance()
        policy = self.work / "cache/policies.json"
        policy.write_bytes(policy.read_bytes().replace(b"900", b"450"))
        samples = self.work / "examples/keys.json"
        samples.write_bytes(samples.read_bytes().replace(b"en-us", b"EN-US"))
        verdict = grade("maintain", self.work, answer)
        self.assertTrue(verdict["reply"])
        self.assertFalse(verdict["policies"])
        self.assertFalse(verdict["examples"])
        self.assertFalse(verdict["disk"])
