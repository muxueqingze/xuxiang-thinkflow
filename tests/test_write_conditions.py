"""Task-bound write conditions on the normal wire and tool paths."""
import json

from src import Command, ToolSpec
from src.tool_registry import TOOL_KIND_OUTPUT
from test_decision_checks import CHECK, FIXED, SUCCESS, WRITE, DecisionFixture
from test_stream_completion_regression import Stream, choice, native_write


def required(path="ok.txt"):
    return {path: [{"path": "build.log", "not_contains": "ERROR:"}]}


class WriteConditions(DecisionFixture):
    def checks(self):
        return [e for e in self.events if e["type"] == "write_condition_checked"]

    async def test_write_first_is_rejected_and_speculative_success_never_escapes(self):
        self.log.write_bytes(b"ERROR: E041 missing file")
        for protocol, script in [
            ("openai", [WRITE + CHECK + SUCCESS]),
            ("openai", {"reasoning_content": WRITE, "content": SUCCESS}),
            ("anthropic", [WRITE + CHECK + SUCCESS]),
        ]:
            with self.subTest(protocol=protocol, script=script):
                a = await self.setup_agent(script, [FIXED], protocol=protocol)
                await a.run("Mark complete.", write_conditions=required("./sub/../ok.txt"))
                self.assertFalse(self.out.exists())
                self.assertFalse((self.root / "sub").exists())
                self.assertEqual(self.answer(), FIXED)
                self.assertNotIn(SUCCESS, json.dumps(self.bodies[-1]))
                self.assertIn("E041", json.dumps(self.bodies[-1]))
                self.assertEqual([e["status"] for e in self.checks()], ["failed"])
                completion = next(e for e in self.events if e["type"] == "tool_completed")
                self.assertEqual(completion["tool"], "write")
                self.assertEqual(completion["status"], "failed")
                self.assertFalse(completion["change_id"])

    async def test_success_is_one_generation_without_model_baseline_or_double_count(self):
        a = await self.setup_agent({"reasoning_content": WRITE, "content": WRITE + SUCCESS})
        a.file_checks.register("starts", "文件开头", str.startswith)
        rules = required()
        rules["./ok.txt"] = [{"path": "build.log", "starts": "INFO"}]
        await a.run("Mark.", write_conditions=rules)
        self.assertEqual(self.out.read_bytes(), b"passed")
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(self.answer(), SUCCESS)
        self.assertEqual([e["status"] for e in self.checks()], ["success", "success"])
        self.assertTrue(all(e["id"] == "2" and e["revision"] for e in self.checks()))
        self.assertNotIn("build.log", json.dumps(self.bodies))
        self.assertEqual(a.usage.turns[0].commands_executed, 1)
        self.assertEqual(len(a.context.records), 1)
        denied = await a.executor.execute(Command("9", "write", path="build.log", content="bad"))
        self.assertEqual(denied.status, "conflict")

    async def test_failure_cannot_be_bypassed_by_using_a_different_file_tool(self):
        self.log.write_bytes(b"ERROR: E042")
        for command in ('<tf-append id="1" path="ok.txt">x</tf-append>',
                        '<tf-copy id="1" path="build.log" dest="ok.txt" />',
                        '<tf-touch id="1" path="ok.txt" />',
                        '<tf-mkdir id="1" path="ok.txt" />',
                        '<tf-edit id="1" match="file" path="ok.txt"><old>old</old><new>new</new></tf-edit>'):
            with self.subTest(command=command):
                if 'tf-edit' in command:
                    self.out.write_bytes(b"old")
                a = await self.setup_agent([command + SUCCESS], [FIXED])
                await a.run("Mutate.", write_conditions=required())
                self.assertEqual(self.answer(), FIXED)
                self.assertEqual(self.checks()[0]["status"], "failed")
                if 'tf-edit' in command:
                    self.assertEqual(self.out.read_bytes(), b"old")
                else:
                    self.assertFalse(self.out.exists())

    async def test_native_and_extension_use_declared_destination(self):
        self.log.write_bytes(b"ERROR: E043")
        invoked = []
        async def save(arguments):
            invoked.append(arguments)
            return "saved"
        for name in ("write", "publish"):
            with self.subTest(tool=name):
                call = native_write(None)
                fn = call["choices"][0]["delta"]["tool_calls"][0]["function"]
                if name == "publish":
                    fn.update(name="publish", arguments=json.dumps({"output": "result.txt"}))
                a = await self.setup_agent(Stream(call, choice({"content": SUCCESS}, "tool_calls"), "[DONE]"),
                                           [FIXED], enable_native_tools=True)
                if name == "publish":
                    a.tool_registry.register(ToolSpec("publish", "save", {
                        "type": "object", "properties": {"output": {"type": "string"}}, "required": ["output"]},
                        kind=TOOL_KIND_OUTPUT, write_target="output"), save)
                await a.run("Mark.", write_conditions=required("result.txt"))
                self.assertFalse((self.root / "result.txt").exists())
                self.assertEqual(self.answer(), FIXED)
                self.assertEqual(self.checks()[0]["status"], "failed")
                self.assertNotIn(SUCCESS, json.dumps(self.bodies[-1]))
                self.assertEqual(invoked, [])

    async def test_write_roots_apply_on_both_wires_and_to_declared_targets(self):
        calls = []
        async def publish(args):
            calls.append(args)
            return "published"
        for name in ("text", "write", "publish"):
            call = native_write(None)
            fn = call["choices"][0]["delta"]["tool_calls"][0]["function"]
            if name == "publish":
                fn.update(name=name, arguments=json.dumps({"output": "result.txt"}))
            script = [WRITE + SUCCESS] if name == "text" else Stream(
                call, choice({"content": SUCCESS}, "tool_calls"), "[DONE]")
            with self.subTest(name=name):
                a = await self.setup_agent(script, [FIXED], enable_native_tools=True,
                                           security={"write_roots": ["allowed"]})
                a.tool_registry.register(ToolSpec("publish", "save", {"type": "object",
                    "properties": {"output": {"type": "string"}}}, write_target="output"), publish)
                await a.run("Publish.")
                self.assertEqual(self.answer(), FIXED)
                self.assertIn("write_roots", a.context.records[0].error)
                self.assertFalse(self.out.exists() or (self.root / "result.txt").exists())
                self.assertEqual(calls, [])

    async def test_changed_source_conflicts_even_if_predicate_still_true(self):
        def drift(e):
            if e["type"] == "write_condition_checked":
                self.log.write_bytes(b"INFO: different but passing")
        a = await self.setup_agent([WRITE + SUCCESS], [FIXED], on_event=drift)
        await a.run("Mark.", write_conditions=required())
        self.assertFalse(self.out.exists())
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(a.context.records[0].status, "conflict")

    async def test_directory_condition_covers_implicit_parents_and_existing_subtrees(self):
        self.log.write_bytes(b"ERROR: E045")
        for existing in (False, True):
            if existing:
                (self.root / "dist").mkdir()
            script = '<tf-touch id="1" path="dist2/allow"/>' + WRITE.replace('ok.txt','dist/sub/ok.txt')
            a = await self.setup_agent([script + SUCCESS], [FIXED])
            await a.run("Write.", write_conditions=required("dist"))
            self.assertEqual(self.answer(), FIXED)
            self.assertEqual((self.root / "dist").exists(), existing)
            self.assertFalse((self.root / "dist/sub").exists())
            self.assertTrue((self.root / "dist2/allow").exists())

    async def test_guarded_success_is_not_a_fresh_receipt_on_either_wire(self):
        for native, target in [(False, "ok.txt"), (True, "result.txt")]:
            def response():
                return (Stream(native_write("tool_calls"), "[DONE]") if native else [WRITE + SUCCESS])
            self.log.write_bytes(b"INFO")
            first = [response(), ["Done."]] if native else [response()]
            a = await self.setup_agent(*first, response(), [FIXED], enable_native_tools=native)
            await a.run("First.", write_conditions=required(target))
            self.assertTrue((self.root / target).exists())
            self.log.write_bytes(b"ERROR: later")
            (self.root / target).write_bytes(b"outdated")
            self.events.clear()
            await a.run("Second.", write_conditions=required(target))
            self.assertEqual(self.answer(), FIXED)
            self.assertIn("historical receipt", json.dumps(self.bodies[-1]))
            self.assertEqual((self.root / target).read_bytes(), b"outdated")
            self.assertEqual(a.context.records[-1].status, "conflict")

    async def test_write_target_implies_effect_for_native_batches_and_read_only(self):
        calls = []
        async def publish(args):
            calls.append(args)
            return "published"
        spec = ToolSpec("publish", "save", {"type": "object",
            "properties": {"output": {"type": "string"}}, "required": ["output"]}, write_target="output")
        for readonly in (False, True):
            self.log.write_bytes(b"INFO" if readonly else b"ERROR:")
            tools = [{"index": i, "id": str(i), "function": {"name": "publish",
                      "arguments": json.dumps({"output": f})}} for i, f in enumerate(["ok.txt", "else.txt"])]
            a = await self.setup_agent(Stream(choice({"tool_calls": tools}), choice({"content": SUCCESS},
                                       "tool_calls"), "[DONE]"), [FIXED], enable_native_tools=True,
                                       security={"profile": "read-only" if readonly else "balanced"})
            a.tool_registry.register(spec, publish)
            await a.run("Publish.", write_conditions=required())
            self.assertEqual(calls, [])
            self.assertEqual(self.answer(), FIXED)
            self.assertEqual([r.status for r in a.context.records], ["failed", "skipped"])
            self.assertEqual(len(self.checks()), 0 if readonly else 1)

    async def test_each_target_is_independent_and_an_explicit_check_still_applies(self):
        first = '<tf-write id="2" path="ok.txt">passed</tf-write>'
        second = '<tf-touch id="3" path="other"/>'
        def drift(e):
            if e["type"] == "tool_completed" and e["tool"] == "write":
                self.log.write_bytes(b"ERROR: later")
        a = await self.setup_agent([first + second + SUCCESS], on_event=drift)
        await a.run("Mark.", write_conditions=required())
        self.assertTrue((self.root / "other").exists())
        self.assertEqual(self.answer(), SUCCESS)
        self.log.write_bytes(b"INFO: valid")
        b = await self.setup_agent([CHECK + first.replace("ok.txt", "next") +
                                    second.replace("other", "last") + SUCCESS], [FIXED], on_event=drift)
        await b.run("Mark.", write_conditions=required("next"))
        self.assertTrue((self.root / "next").exists())
        self.assertFalse((self.root / "last").exists())
        self.assertEqual(self.answer(), FIXED)
        self.assertEqual(b.context.records[-1].status, "conflict")

    async def test_host_rules_survive_steering_but_not_next_task(self):
        self.log.write_bytes(b"ERROR: E044")
        rules = required()
        a = await self.setup_agent(["Ready."], [WRITE + SUCCESS], [FIXED], [WRITE.replace('"2"', '"3"') + SUCCESS])
        async def steer():
            a.steering_source = None
            rules["ok.txt"][0]["not_contains"] = "never"
            return [{"prompt": "Now mark."}]
        a.steering_source = steer
        await a.run("Start.", write_conditions=rules)
        self.assertFalse(self.out.exists())
        self.assertEqual(len(self.checks()), 1)
        await a.run("New task.")
        self.assertEqual(self.out.read_bytes(), b"passed")
        self.assertEqual(len(self.checks()), 1)

    async def test_invalid_input_fails_before_any_request(self):
        a = await self.setup_agent(["Ready."])
        for bad in ([], {"x": []}, {"x": [{}]}, {"x": [{"path": "a", "bad": "x"}]},
                    {"x": [{"path": "a", "contains": "a", "equals": "b"}]}, required("")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await a.run("Invalid.", write_conditions=bad)
        self.assertEqual(self.bodies, [])
        self.assertFalse(a.messages)
        await a.run("Valid.")
        self.assertEqual(self.answer(), "Ready.")

    async def test_missing_or_redacted_source_never_grants_permission(self):
        for name in ("missing", "build.log"):
            self.log.write_bytes(b"never-forward-this-test-token")
            a = await self.setup_agent([WRITE + SUCCESS], [FIXED])
            a.set_output_secrets(["never-forward-this-test-token"])
            await a.run("Mark.", write_conditions={"ok.txt": [{"path": name, "not_contains": "x"}]})
            self.assertFalse(self.out.exists())
            self.assertNotIn("never-forward-this-test-token", json.dumps(self.bodies + self.events))
            self.assertEqual(self.answer(), FIXED)
