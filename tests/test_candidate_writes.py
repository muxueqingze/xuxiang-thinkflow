"""Complete candidate bytes are available before the first filesystem effect."""
import json
from unittest.mock import patch
from src import Command
from src.changes import ChangeStore, atomic_write_bytes
from tests.decision_fixture import DecisionFixture


def valid_json(path, data):
    if path.suffix == ".json":
        try:
            json.loads(data)
        except json.JSONDecodeError as error:
            return f"Invalid JSON on line {error.lineno}"


class CandidateWrites(DecisionFixture):
    async def test_partial_placeholder_edit_rejected_before_commit_then_corrected(self):
        target = self.root / "requests.json"
        target.write_bytes(b'{"kits":5,"active":true}')
        read = '<tf-read id="1" path="requests.json"/>'
        edit = '<tf-edit id="2" path="requests.json"><old>"kits":5</old><new>...kits2...</new></tf-edit>'
        fix = edit.replace('id="2"', 'id="4"').replace('...kits2...', '"kits":2')
        a = await self.setup_agent([read], [edit + '<tf-write id="3" path="ok.txt">bad</tf-write>DONE'],
                                  [fix + "Corrected."])
        store = ChangeStore(self.root / "history", self.root)
        a.executor.set_change_store(store)
        a.file_checks.register_write_validator(valid_json)
        seen = []
        a.file_checks.register_write_validator(lambda path, data: seen.append((path, data)))
        with patch("src.executor.atomic_write_bytes", wraps=atomic_write_bytes) as write:
            await a.run("Update kits.")
        self.assertEqual(write.call_count, 1)
        self.assertEqual(len(store.list_changes()), 1)
        self.assertEqual(seen, [(target, b'{"kits":2,"active":true}')])
        self.assertEqual(target.read_bytes(), seen[0][1])
        self.assertFalse(self.out.exists())
        self.assertIn("write_rejected", str(self.bodies[-1]))
        self.assertEqual(a.last_answer, "Corrected.")

    async def test_validator_covers_creations_copies_and_appends_without_granting_read(self):
        a = await self.setup_agent()
        a.file_checks.register_write_validator(valid_json)
        for number, name in enumerate(("write","append","copy","touch"),1):
            target = f"new/{name}.json"
            cmd = Command(str(number),name,path=target,content="...")
            if name == "copy":
                cmd.path,cmd.dest = "build.log",target
            result = await a.executor.execute(cmd)
            self.assertEqual(result.status, "failed")
            self.assertIn("write_rejected", result.error)
        self.assertFalse((self.root/"new").exists())
        self.assertEqual(await a.executor.changed_inputs(), [])
        other = await self.setup_agent()
        self.assertTrue((await other.executor.execute(Command("1","write",path="new/free.json",content="..."))).success)

    async def test_whole_file_match_and_existing_append_check_result_not_patch(self):
        target = self.root / "a.json"
        target.write_bytes(b"1")
        a = await self.setup_agent()
        a.file_checks.register_write_validator(valid_json)
        result = await a.executor.execute(Command("1","edit",path="a.json",old_text="1",new_text="...",match="file"))
        self.assertEqual(result.status, "failed")
        self.assertIn("write_rejected", result.error)
        await a.executor.read("a.json")
        self.assertTrue((await a.executor.execute(Command("2","append",path="a.json",content="2"))).success)
        self.assertFalse((await a.executor.execute(Command("3","append",path="a.json",content="{}"))).success)
        self.assertEqual(target.read_bytes(), b"12")
