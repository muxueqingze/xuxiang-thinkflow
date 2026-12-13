"""Grade an independent multi-client release and version conflicts without a model."""
import json
from pathlib import Path
import tempfile
import unittest

from bench.workflows import rollout


class RolloutWorkflowTests(unittest.TestCase):
    def test_publication_and_distinct_manifests(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def edit(name, **changes):
            path = work / name
            data = json.loads(path.read_bytes())
            path.write_bytes(json.dumps({**data, **changes}, sort_keys=True).encode())

        def change(client, count):
            for file in ('settings.json', 'example.json'):
                edit(f"clients/{client}/{file}", retries=count)

        for stage, answer in enumerate(("4", "Jo", "7", "Kai/Jo", "amber-7"), 1):
            rollout.prepare(work, stage)
            counts = {"desktop": 7 if stage >= 3 else 4, "mobile": 6 if stage >= 2 else 4}
            if stage == 1:
                change("desktop", 4)
                change("mobile", 4)
            if stage == 2:
                change("mobile", 6)
            if stage == 3:
                change("desktop", 7)
            if stage <= 3:
                edit("preview/manifest.json", clients=counts)
            if stage == 5:
                edit("public/manifest.json", clients=counts, tag=answer)
            checks = rollout.grade(work, stage, answer)
            self.assertTrue(all(checks.values()), checks)
            self.assertFalse(rollout.grade(work, stage, answer + "!")["reply"])
        edit("public/manifest.json", owner="Jin")
        self.assertFalse(rollout.grade(work, 5, "amber-7")["disk"])

    def test_extra_keys_early_publication_and_non_integer_counts_are_failures(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        rollout.prepare(work, 1)
        publication = work / "public/manifest.json"
        publication.write_bytes(publication.read_bytes().replace(b"grey-1", b"amber-7"))
        mobile = work / "clients/mobile/settings.json"
        for value in (b'{"retries":4,"timeout":15,"debug":false}', b'{"retries":4.0,"timeout":15}',
                      b'{"retries":3,"retries":4,"timeout":15}'):
            mobile.write_bytes(value)
            checks = rollout.grade(work, 1, "4")
            self.assertTrue(checks["reply"])
            self.assertFalse(checks["clients/mobile/settings.json"])
            self.assertFalse(checks["public/manifest.json"])
