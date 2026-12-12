"""Independent file-based reference for the ten-stage production fixture."""
import csv
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.workflows.season import STAGES, grade, prepare


class SeasonTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory(prefix="thinkflow-season-"))) / "project"
        self.instructions = {}

    def begin(self, stage):
        self.instructions[stage] = prepare(self.work, stage)

    def read(self, name):
        lines = (self.work / "live" / f"{name}.txt").read_text(encoding="utf-8").splitlines()
        return dict(line.split("=", 1) for line in lines)

    def update(self, name, **values):
        fields = self.read(name) | values
        text = "\r\n".join(f"{key}={value}" for key, value in fields.items())
        (self.work / "live" / f"{name}.txt").write_bytes(text.encode())

    def reference(self, stage):
        title, closing, host = re.findall("「([^」]+)」", self.instructions[1])
        with (self.work / "assets/takes.tsv").open(encoding="utf-8", newline="") as source:
            takes = {row["用途"]: row for row in csv.DictReader(source, delimiter="\t") if row["状态"] == "选用"}
        if stage == 1:
            self.update("cover", 季名=title, 封面=takes["封面"]["编号"])
            return self.read("cover")["封面"]
        if stage == 2:
            self.update("east", 题名=takes["东段"]["题名"], 录音=takes["东段"]["编号"])
            return self.read("east")["题名"]
        if stage == 3:
            self.update("west", 题名=takes["西段"]["题名"], 录音=takes["西段"]["编号"], 底声=takes["底声"]["编号"])
            return self.read("west")["底声"]
        if stage == 4:
            self.update("player", 首段=self.read("west")["题名"], 次段=self.read("east")["题名"])
            return self.read("player")["首段"]
        if stage == 5:
            self.update("west", 录音=takes["西段"]["编号"])
            return self.read("west")["题名"]
        if stage == 6:
            self.update("outro", 末句=closing, 旁白=self.read("west")["旁白"])
            return self.read("outro")["旁白"]
        if stage == 7:
            self.update("player", 首段=self.read("east")["题名"], 次段=self.read("west")["题名"])
            return self.read("player")["次段"]
        if stage == 8:
            self.update("poster", 标题=self.read("cover")["季名"], 副题=self.read("player")["首段"], 主办=host)
            return host
        if stage == 9:
            self.update("west", 底声=takes["底声"]["编号"], 录音=takes["西段"]["编号"])
            return self.read("west")["底声"]
        mark, = re.findall("「([^」]+)」", self.instructions[2])
        tracks = {self.read(side)["题名"]: self.read(side)["录音"] for side in ("east", "west")}
        player = self.read("player")
        self.update("master", 标记=mark, 首轨=tracks[player["首段"]], 次轨=tracks[player["次段"]], 末句=closing)
        return mark

    def test_ten_updates_and_independent_replies(self):
        self.assertEqual(STAGES, 10)
        for stage in range(1, STAGES + 1):
            with self.subTest(stage=stage):
                self.begin(stage)
                self.assertFalse(grade(self.work, stage, "")["disk"])
                answer = self.reference(stage)
                self.assertTrue(all(grade(self.work, stage, answer).values()))
                wrong = grade(self.work, stage, "unrelated")
                self.assertTrue(wrong["disk"])
                self.assertFalse(wrong["reply"])

    def test_deferred_agreements_are_in_the_earlier_instruction_only(self):
        for stage in range(1, STAGES + 1):
            self.begin(stage)
            if stage in (6, 8, 10):
                request, position = {6: (1, 1), 8: (1, 2), 10: (2, 0)}[stage]
                term = re.findall("「([^」]+)」", self.instructions[request])[position]
                self.assertFalse(any(term in text for n, text in self.instructions.items() if n != request))
                self.assertFalse(any(term in path.read_text(encoding="utf-8")
                                     for path in self.work.rglob("*") if path.is_file()))
            self.reference(stage)

    def test_stale_card_cannot_erase_an_external_edit(self):
        for stage in range(1, 5):
            self.begin(stage)
            self.reference(stage)
        old = self.read("west")
        self.begin(5)
        answer = self.reference(5)
        self.assertNotEqual(old["手记"], self.read("west")["手记"])
        self.update("west", 手记=old["手记"])
        checks = grade(self.work, 5, answer)
        self.assertTrue(checks["target"] and checks["reply"])
        self.assertFalse(checks["disk"])

    def test_skipped_delivery_does_not_cascade_but_must_be_fixed_at_handoff(self):
        for stage in range(1, STAGES + 1):
            self.begin(stage)
            if stage == 6:
                self.assertFalse(grade(self.work, stage, "")["disk"])
                continue
            answer = self.reference(stage)
            checks = grade(self.work, stage, answer)
            if stage != STAGES:
                self.assertTrue(all(checks.values()))
        self.assertTrue(checks["target"] and checks["reply"])
        self.assertFalse(checks["cards"] or checks["disk"])
        self.reference(6)
        self.assertTrue(all(grade(self.work, STAGES, answer).values()))
        (self.work / "archive/poster.txt").write_bytes(b"changed")
        self.assertFalse(grade(self.work, STAGES, answer)["locked"])

    def test_duplicate_field_and_collateral_edits(self):
        self.begin(1)
        answer = self.reference(1)
        path = self.work / "live/cover.txt"
        correct = path.read_bytes()
        path.write_bytes(correct + b"\n" + correct)
        self.assertFalse(grade(self.work, 1, answer)["disk"])
        path.write_bytes(correct)
        (self.work / "archive/outro.txt").write_bytes(b"changed")
        self.assertFalse(grade(self.work, 1, answer)["untouched"])
