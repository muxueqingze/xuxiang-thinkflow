"""Independent positive and negative checks for the transfer exercise."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.workflows.transfer import grade, prepare


class TransferWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory(prefix="tf-workflow-transfer-")))
        self.defaults = self.work / "settings/defaults.json"
        self.personal = self.work / "settings/personal.json"
        self.help = self.work / "ui/shortcuts.json"

    def reference(self, stage):
        defaults = json.loads(self.defaults.read_bytes())
        personal = json.loads(self.personal.read_bytes())
        page = json.loads(self.help.read_bytes())
        if stage == 1:
            defaults["keys"]["grid"] = "Ctrl+H"
        elif stage == 2:
            defaults["keys"]["palette"] = "Ctrl+Shift+P"
        else:
            for command in ("grid", "palette"):
                del personal["keys"][command]
        merged = defaults["keys"] | personal["keys"]
        page["keys"] = {key: value for key, value in merged.items() if value != "off"}
        changed, value = (self.personal, personal) if stage == 3 else (self.defaults, defaults)
        changed.write_bytes(json.dumps(value, sort_keys=True).encode())
        self.help.write_bytes(json.dumps(page, sort_keys=True).encode())
        return merged[{1: "preview", 2: "grid", 3: "palette"}[stage]]

    def test_each_stage_requires_work_and_an_independent_reply(self):
        for stage in (1, 2, 3):
            self.assertTrue(prepare(self.work, stage))
            self.assertFalse(grade(self.work, stage, "")["disk"])
            answer = self.reference(stage)
            self.assertTrue(all(grade(self.work, stage, answer).values()))
            wrong = grade(self.work, stage, "unrelated")
            self.assertTrue(wrong["disk"])
            self.assertFalse(wrong["reply"])

    def test_external_changes_must_survive(self):
        prepare(self.work, 1)
        self.reference(1)
        prior = self.help.read_bytes()
        defaults = self.defaults.read_bytes()
        prepare(self.work, 2)
        self.assertEqual(self.defaults.read_bytes(), defaults)
        self.assertNotEqual(self.help.read_bytes(), prior)
        answer = self.reference(2)
        stale = json.loads(prior)
        stale["keys"] = json.loads(self.help.read_bytes())["keys"]
        self.help.write_bytes(json.dumps(stale).encode())
        self.assertFalse(grade(self.work, 2, answer)["disk"])

    def test_final_stage_rejects_partial_and_unrelated_changes(self):
        for stage in (1, 2):
            prepare(self.work, stage)
            self.reference(stage)
        prepare(self.work, 3)
        prior = self.personal.read_bytes()
        answer = self.reference(3)
        complete = self.personal.read_bytes()
        self.personal.write_bytes(prior)
        self.assertFalse(grade(self.work, 3, answer)["disk"])
        self.personal.write_bytes(complete.replace(b"F8", b"F9"))
        self.assertFalse(grade(self.work, 3, answer)["personal"])
        self.personal.write_bytes(complete)
        (self.work / "unexpected.txt").write_bytes(b"")
        self.assertFalse(grade(self.work, 3, answer)["files"])

    def test_invalid_files_are_not_accepted(self):
        prepare(self.work, 1)
        answer = self.reference(1)
        self.defaults.write_bytes(b"{")
        self.assertFalse(grade(self.work, 1, answer)["defaults"])
        (self.work / "README.md").write_bytes(b"changed")
        self.assertFalse(grade(self.work, 1, answer)["guide"])
