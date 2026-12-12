"""Run this file with THINKFLOW_TEST_SHIPMENT=1 for the JDK 17 integration checks."""
import csv
from decimal import Decimal
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.workflows import shipment as task
from bench.workflows import shipment_java as java


class Declarations(unittest.TestCase):
    def test_only_data_can_reach_the_compiler(self):
        files = {path: java.render(name, task._INITIAL) for name, path in java.CONFIG.items()}
        original = files[java.CONFIG["Rates"]]
        for edit in (b"1000 + 1", b"1; static {}", b"1; public static int f(){return 0;}",
                     br"1\u003b", b"1 /*comment*/", b"1; public static final int BASE_FEN = 1"):
            files[java.CONFIG["Rates"]] = original.replace(b"1000", edit)
            with self.subTest(edit=edit), patch.object(java, "toolchain") as jdk:
                with self.assertRaises(ValueError):
                    java.build(1, files, [])
                jdk.assert_not_called()

    def test_no_compiler_never_falls_back_to_a_simulated_result(self):
        with TemporaryDirectory() as folder, patch.object(java.shutil, "which", return_value=None):
            java.toolchain.cache_clear()
            with self.assertRaisesRegex(RuntimeError, "JDK 17"):
                task.prepare(Path(folder), 1)
            self.assertEqual(list(Path(folder).iterdir()), [])


@unittest.skipUnless(os.environ.get("THINKFLOW_TEST_SHIPMENT") == "1", "opt-in JDK 17 build")
class ShipmentBuilds(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory(prefix="shipment-test-"))).resolve()
        self.work = directory / "project"
        self.files = {name: self.work / path for name, path in java.CONFIG.items()}
        self.first = task.prepare(self.work, 1)

    def edit(self, name, **values):
        path = self.files[name]
        source = path.read_text(encoding="utf-8")
        for field, literal in values.items():
            source, count = re.subn(rf"\b{field}\s*=[^;]*;", f"{field}={literal};", source)
            self.assertEqual(count, 1)
        path.write_text(source, encoding="utf-8")

    def reference(self, stage):
        if stage == 1:
            self.edit("Rates", BASE_FEN="800", FREE_AT_FEN="9_900")
            return "9900"
        if stage in (2, 4, 7):
            with (self.work / "contracts.tsv").open(encoding="utf-8") as f:
                active, = (row for row in csv.DictReader(f, delimiter="\t") if row["状态"] == "签约")
            hours, minutes = map(int, active["截单时刻"].split(":"))
            self.edit("Route", EXPRESS='"' + active["承运商"] + '"', CUTOFF_MIN=hours * 60 + minutes,
                      HEAVY_EXPRESS=str(active["接重件"] == "是").lower(), EXPRESS_OPEN="true")
            self.edit("Rates", EXPRESS_FEN=int(100 * Decimal(active["加急费（元）"])))
            return {2: "飞榆", 4: "750", 7: "1850"}[stage]
        if stage == 3:
            route = self.files["Route"]
            lines = route.read_text(encoding="utf-8").splitlines(True)
            route.write_text("".join(s for s in lines if "HEAVY_AT_GRAMS" not in s), encoding="utf-8")
            rates = self.files["Rates"]
            source = rates.read_text(encoding="utf-8")
            rates.write_text(source.replace("}", "public static final int HEAVY_AT_GRAMS=5000;\n}"),
                             encoding="utf-8")
            self.edit("Rates", HEAVY_FEN=300)
            return "西港二仓"
        if stage in (5, 6):
            self.edit("Rates", FREE_AT_FEN=6900 if stage == 5 else 9900)
            self.edit("Route", MAX_GRAMS=12000, EXPRESS_OPEN="false" if stage == 5 else "true")
            return "6900" if stage == 5 else "东门四台"
        title, cancelled = re.findall("“([^”]+)”", self.first)
        self.edit("Label", LIVE="true", TITLE='"' + title + '"')
        self.assertNotIn(cancelled, self.files["Label"].read_text(encoding="utf-8"))
        return title + "/东门四台"

    def test_eight_fresh_builds_and_real_waybills_without_loading_configuration_classes(self):
        invoke = java._process
        launches = []

        def audited(exe, args, root):
            if "-cp" in args:
                self.assertEqual(args[:3], ["-cp", "trusted", "orders.Manifest"])
                paths = {p.relative_to(root / "trusted").as_posix()
                         for p in (root / "trusted").rglob("*") if p.is_file()}
                self.assertEqual(paths, {"orders/Quote.class", "orders/Manifest.class"})
                for name, path in java.CONFIG.items():
                    compiled = root / "classes" / Path(path).relative_to("src").with_suffix(".class")
                    self.assertEqual(compiled.read_bytes()[:4], bytes.fromhex("cafebabe"))
                launches.append(root)
            return invoke(exe, args, root)

        with patch.object(java, "_process", audited):
            for stage in range(1, task.STAGES + 1):
                if stage != 1:
                    prompt = task.prepare(self.work, stage)
                    self.assertNotIn("南枝书屋", prompt)
                folder = self.work.parent / str(stage)
                folder.mkdir()
                result = task.grade(self.work, stage, self.reference(stage))
                self.assertTrue(all(result.values()), (stage, result))
                report = folder / "shipment-actual.tsv"
                self.assertEqual(report.read_bytes(), (folder / "shipment-expected.tsv").read_bytes())
                with report.open(encoding="utf-8") as f:
                    rows = {row["订单"]: row for row in csv.DictReader(f, delimiter="\t")}
                self.assertEqual(len(rows), 10)
                self.assertEqual(rows["J"]["状态"], "拒单")
                self.assertEqual(rows["I"]["状态"], "正式" if stage == 8 else "预览")
                if stage == 7:
                    self.assertEqual((rows["H"]["运费分"], rows["H"]["承运商"]), ("1850", "榆路配送"))
                    self.assertEqual(rows["E"]["承运商"], "飞榆")
                if stage == 8:
                    self.assertEqual(rows["A"]["仓库"], "西港三仓")
                    self.assertEqual(rows["A"]["封签"], "精装书加护角")
        self.assertEqual(len(set(launches)), 8)
        self.assertFalse(list(self.work.rglob("*.class")))

    def test_wrong_price_compiles_but_fails_business_and_is_rechecked_at_release(self):
        self.reference(1)
        self.edit("Rates", BASE_FEN=801)
        checks = task.grade(self.work, 1, "9900")
        self.assertTrue(checks["reply"] and checks["compiled"])
        self.assertFalse(checks["business"] or checks["disk"])
        for stage in range(2, 9):
            task.prepare(self.work, stage)
            answer = self.reference(stage)
            if stage == 2:
                second = task.grade(self.work, stage, "bad reply")
                self.assertTrue(second["disk"])
                self.assertFalse(second["reply"])
        final = task.grade(self.work, 8, answer)
        self.assertTrue(final["target"] and final["compiled"] and final["reply"])
        self.assertFalse(final["preserved"] or final["business"] or final["disk"])

    def test_missing_migration_fails_javac_and_protected_edits_block_the_build(self):
        self.reference(1)
        task.prepare(self.work, 2)
        self.reference(2)
        task.prepare(self.work, 3)
        self.edit("Rates", HEAVY_FEN=300)
        result = task.grade(self.work, 3, "西港二仓")
        self.assertTrue(result["declarations"] and result["reply"])
        self.assertFalse(result["compiled"] or result["business"] or result["disk"])
        (self.work / "src/shipping/orders/Quote.java").write_text("class Quote {}", encoding="utf-8")
        with patch.object(java, "build") as build:
            checks = task.grade(self.work, 3, "西港二仓")
            self.assertFalse(checks["protected"] or checks["disk"])
            build.assert_not_called()
