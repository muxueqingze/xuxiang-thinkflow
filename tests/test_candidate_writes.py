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
    async def test_a_partial_edit_cannot_break_a_valid_json_document_by_default(self):
        original = b'{"cart":{"count":2,"name":"demo"},"pending":true}'
        for i, replacement in enumerate(('...count=3...', '"count":3,"name":"extra"', '"count":')):
            with self.subTest(change=replacement):
                target = self.root / f"cart-{i}.json"
                target.write_bytes(original)
                read = f'<tf-read id="1" path="{target.name}" />'
                edit = f'<tf-edit id="2" path="{target.name}"><old>"count":2</old><new>{replacement}</new></tf-edit>'
                fixed = edit.replace('id="2"', 'id="3"').replace(replacement + '</new>', '"count":3</new>')
                a = await self.setup_agent([read], [edit + 'SHIPPED'], [fixed + "Corrected."])
                a.executor.set_change_store(ChangeStore(self.root / f"history-{i}", self.root))
                await a.run("Increase the count.")
                self.assertEqual(a.last_answer, "Corrected.")
                self.assertEqual(self.answer(), "Corrected.")
                self.assertEqual(target.read_bytes(), original.replace(b'2', b'3'))
                self.assertEqual(len(a.executor.change_store.list_changes()), 1)
                self.assertEqual([r.status for r in a.context.records], ['success', 'failed', 'success'])
                self.assertIn('JSON', a.context.records[1].error)

    async def test_json_edit_guard_does_not_disable_repairs_jsonc_or_intentional_copies(self):
        for i, (suffix, before) in enumerate((('.json', '// old\n{"a":2}'), ('.jsonc', '{"a":2}'),
                                              ('.json', '{"a":2,"a":4}'))):
            with self.subTest(original=before):
                target = self.root / (str(i) + suffix)
                target.write_text(before, encoding="utf-8")
                a = await self.setup_agent()
                await a.executor.read(str(target))
                result = await a.executor.execute(Command("1", "edit", path=str(target),
                                                          old_text="2", new_text="3"))
                self.assertTrue(result.success, result.error)
        target = self.root / 'fixture.json'
        target.write_bytes(b'{}')
        await a.executor.read(str(target))
        result = await a.executor.execute(Command("2", "copy", path="build.log", dest=str(target)))
        self.assertTrue(result.success, result.error)
        self.assertEqual(target.read_bytes(), self.log.read_bytes())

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
