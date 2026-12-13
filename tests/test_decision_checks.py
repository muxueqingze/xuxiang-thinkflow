"""Actual streamed commands, disk state and provider requests, with no external endpoint."""
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from src import create_agent, Command, ExecutionResult
from src.agent_loop import MAX_EXECUTED_IDS
from src.context import _command_hash
from src.session import SessionStore
from test_stream_state import Wire
from test_stream_completion_regression import choice, Stream, native_write

CHECK = '<tf-check id="1">{"path":"build.log","not_contains":"ERROR:"}</tf-check>'
WRITE = '<tf-write id="2" path="ok.txt">passed</tf-write>'
SUCCESS = "ARTIFACT_CREATED"
FIXED = "Correction."


class DecisionFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.log = self.root / "build.log"
        self.out = self.root / "ok.txt"
        self.log.write_bytes(b"INFO: done\n")
        self.events = []
        self.bodies = []

    async def setup_agent(self, *scripts, protocol="openai", on_event=None, **config):
        self.events.clear()
        self.bodies.clear()

        def sink(event):
            self.events.append(event)
            if on_event:
                on_event(event)

        def receive(request):
            self.bodies.append(json.loads(request.content))
            reply = scripts[len(self.bodies) - 1]
            if isinstance(reply, Stream):
                return httpx.Response(200, stream=reply)
            if isinstance(reply, dict):
                data = json.dumps({"choices": [{"delta": reply, "finish_reason": "stop"}]})
                return httpx.Response(200, text=f"data: {data}\n\ndata: [DONE]\n\n")
            return httpx.Response(200, stream=Wire(reply, protocol))

        a = create_agent(dict(base_url="https://fixture.invalid", model="offline", max_tokens=4096,
                              provider=protocol, context={"enabled": False}, **config),
                         cwd=str(self.root), event_sink=sink,
                         client_factory=lambda **kwargs: httpx.AsyncClient(**kwargs, transport=httpx.MockTransport(receive)))
        self.addAsyncCleanup(a.close)
        return a

    def answer(self):
        return "".join(e["text"] for e in self.events if e["type"] == "text_delta")


class DecisionChecks(DecisionFixture):
    async def test_mixed_tool_markup_never_becomes_answer_or_action(self):
        # A real provider returned this instead of the requested read-back.
        bad = '<tool_call>tf-read id="6" path="model.py" /><tool_call>tf-read id="7" path="test.py" />'
        good = '<tf-read id="6" path="build.log" />'
        for chunks in ([bad + WRITE], list(bad)):
            with self.subTest(parts=len(chunks)):
                a = await self.setup_agent(chunks, [good], [FIXED])
                await a.run("Read back the log.")
                self.assertEqual([r.tool for r in a.context.records], ["read"])
                self.assertFalse(self.out.exists())
                self.assertEqual(self.answer(), FIXED)
                self.assertIn("mixed_tool_markup", [e["error_kind"] for e in self.events if e["type"] == "parser_error"])
                self.assertNotIn("<tool_call>", json.dumps(self.bodies[1]["messages"]))
                self.assertIn("INFO: done", json.dumps(self.bodies[2]))

    async def test_mixed_tag_literal_in_markdown_and_file_data_remains_inert(self):
        bad = '<tool_call>tf-read id="6" path="a" />'
        examples = "`" + bad + "`\n```xml\n" + bad + "\n```\n"
        a = await self.setup_agent(list(examples + '<tf-write id="1" path="ok.txt">' + bad + '</tf-write>Done <tool_call>'))
        await a.run("Document the malformed format.")
        self.assertEqual(self.out.read_text(), bad)
        self.assertEqual(self.answer(), examples + "Done <tool_call>")
        self.assertEqual(len(self.bodies), 1)

    async def test_unclosed_check_cannot_be_overtaken_in_another_channel(self):
        partial = CHECK.removesuffix("</tf-check>")
        for first, next_frame in [
            ({"reasoning_content": partial}, choice({"content": WRITE + SUCCESS})),
            ({"content": partial}, choice({"reasoning_content": WRITE})),
            ({"content": partial}, native_write(None)),
        ]:
            with self.subTest(first=first, next_frame=next_frame):
                a = await self.setup_agent(Stream(choice(first), next_frame, choice({"content": SUCCESS}, "stop"),
                                                   "[DONE]"), [FIXED], enable_native_tools=True)
                await a.run("No overtaking.")
                self.assertFalse(self.out.exists())
                self.assertFalse((self.root / "result.txt").exists())
                self.assertEqual(self.answer(), FIXED)
                self.assertIn("PARSER ERROR", json.dumps(self.bodies[1]))

    async def test_every_guard_name_split_blocks_overtaking_on_each_wire(self):
        self.log.write_bytes(b"ERROR: fixture")
        for cut in range(1, len('<tf-check')+1):
            for owner, foreign in (('reasoning_content',choice({'content':WRITE+SUCCESS})),
                                   ('content',choice({'reasoning_content':WRITE})),
                                   ('content',native_write(None))):
                with self.subTest(cut=cut,owner=owner,foreign=foreign):
                    reply=Stream(choice({owner:CHECK[:cut]}),foreign,choice({owner:CHECK[cut:]}),
                                 choice({'content':SUCCESS},'stop'),'[DONE]')
                    a=await self.setup_agent(reply, [FIXED], enable_native_tools=True)
                    await a.run("Guard.")
                    self.assertEqual(self.answer(),FIXED)
                    self.assertFalse(self.out.exists())
                    self.assertFalse((self.root/"result.txt").exists())
                    self.assertIn("PARSER ERROR", json.dumps(self.bodies[1]))

    async def test_released_channel_must_not_overtake_a_second_partial_check(self):
        for owner, other in (("reasoning_content", "content"), ("content", "reasoning_content")):
            for split in (1, 7):
                with self.subTest(owner=owner, split=split):
                    frames = Stream(choice({owner: "<tf-c"}), choice({other: CHECK[:split]}),
                                    choice({owner: "x\n" + WRITE}), choice({other: CHECK[split:]}, "stop"),
                                    "[DONE]")
                    a = await self.setup_agent(frames, [FIXED])
                    await a.run("Check before saving.")
                    self.assertFalse(self.out.exists())
                    self.assertIn("interrupted_check", [e.get("kind") for e in self.events])
                    self.assertEqual(self.answer(), FIXED)

    async def test_disproved_prefixes_release_plain_actions_in_order(self):
        frames = Stream(choice({"reasoning_content": "<tf-c"}), choice({"content": "<tf-c"}),
                        choice({"reasoning_content": "x\n" + WRITE}), choice({"content": "x\nDone."}, "stop"))
        a = await self.setup_agent(frames)
        await a.run("Save.")
        self.assertEqual(self.out.read_bytes(), b"passed")
        self.assertEqual(self.answer(), "<tf-cx\nDone.")

    async def test_less_than_and_unrelated_prefix_do_not_swallow_following_action(self):
        for before,after in [('a <',' b'), ('a <',''), ('<tf-c','ategory>')]:
            with self.subTest(before=before,after=after):
                target = f'file{len(before)}{len(after)}'
                response=Stream(choice({'reasoning_content':before}),choice({'content':
                    '<tf-write id="1" path="'+target+'">done</tf-write>'+SUCCESS}),
                    choice({'reasoning_content':after}),choice({},'stop'),'[DONE]')
                a=await self.setup_agent(response)
                await a.run("Write.")
                self.assertEqual((self.root/target).read_bytes(),b"done")
                self.assertEqual(self.answer(),SUCCESS)

    async def test_absent_extension_cannot_confirm_a_claim_about_its_effect(self):
        call = choice({"tool_calls": [{"index": 0, "id": "ship", "function": {
            "name": "publish", "arguments": "{}"}}]})
        a = await self.setup_agent(Stream(call, choice({"content": SUCCESS}, "tool_calls"), "[DONE]"),
                                   [FIXED], enable_native_tools=True)
        await a.run("Use the project extension.")
        self.assertEqual([r.status for r in a.context.records], ["failed"])
        self.assertEqual(self.answer(), FIXED)
        self.assertNotIn(SUCCESS, json.dumps(self.bodies[1]))

    async def test_native_failure_drops_unsettled_prose_in_ui_and_model_history(self):
        def drift(event):
            if event["type"] == "tool_completed" and event["tool"] == "check":
                self.log.write_bytes(b"ERROR: after")
        a = await self.setup_agent(Stream(choice({"content": CHECK}), native_write(None),
                  choice({"content": SUCCESS}, "tool_calls"), "[DONE]"), [FIXED],
                  enable_native_tools=True, on_event=drift)
        await a.run("Check then write.")
        self.assertEqual([r.status for r in a.context.records], ["success", "conflict"])
        self.assertFalse((self.root / "result.txt").exists())
        self.assertNotIn(SUCCESS, json.dumps(self.bodies[1]))
        self.assertEqual(self.answer(), FIXED)

    async def test_native_read_cannot_confirm_text_about_a_skipped_write(self):
        read = choice({"tool_calls": [{"index": 0, "id": "reader", "function": {
            "name": "read", "arguments": json.dumps({"path": "build.log"})}}]})
        for action in (WRITE, WRITE.replace(' id="2"', '')):
            for split in (True, False):
                with self.subTest(action=action, split=split):
                    reply = [choice({"content": "Before. " + action})] if split else []
                    reply.append(choice({"content": ("" if split else "Before. " + action) + SUCCESS}, "tool_calls"))
                    a = await self.setup_agent(Stream(read, *reply, "[DONE]"), [FIXED], enable_native_tools=True)
                    await a.run("Read then write.")
                    self.assertFalse(self.out.exists())
                    self.assertNotIn(SUCCESS, self.answer())
                    self.assertNotIn(SUCCESS, json.dumps(self.bodies[1]))
                    self.assertIn(FIXED, self.answer())
                    if action == WRITE:
                        self.assertIn("Before.", self.answer())
                        self.assertEqual([r.status for r in a.context.records], ["success", "skipped"])

    async def test_native_success_follows_the_confirmed_effect(self):
        a = await self.setup_agent(Stream(native_write(None), choice({"content": SUCCESS}, "tool_calls"),
                                          "[DONE]"), ["Done."], enable_native_tools=True)
        await a.run("Write.")
        self.assertEqual((self.root / "result.txt").read_bytes(), b"saved")
        self.assertEqual(self.answer(), SUCCESS + "Done.")
        self.assertEqual([e["type"] for e in self.events if e["type"] in ("tool_completed", "text_delta")],
                         ["tool_completed", "text_delta", "text_delta"])

    async def test_invalid_condition_cannot_publish_success(self):
        for tag in (CHECK.replace(' id="1"', ''), CHECK.replace('"not_contains":', '"not_contains":"INFO","not_contains":')):
            a = await self.setup_agent([tag + WRITE + SUCCESS], [FIXED])
            await a.run("Check and mark.")
            self.assertEqual(self.answer(), FIXED)
            self.assertNotIn(SUCCESS, json.dumps(self.bodies[1]))
            self.assertFalse(self.out.exists())

    async def test_sdk_output_override_honors_prior_check(self):
        from src.tool_registry import BUILTIN_TOOL_SPECS
        def drift(event):
            if event["type"] == "tool_completed" and event["tool"] == "check":
                self.log.write_bytes(b"ERROR: version drift")
        calls = []
        async def custom(args):
            calls.append(args)
            return "Unexpected."
        a = await self.setup_agent([CHECK + WRITE + SUCCESS], [FIXED], on_event=drift)
        a.tool_registry.register(next(s for s in BUILTIN_TOOL_SPECS if s.name == "write"), custom)
        await a.run("Check.")
        self.assertEqual(calls, [])
        self.assertEqual(a.context.records[-1].status, "conflict")
        self.assertEqual(self.answer(), FIXED)

    async def test_reasoning_and_reply_report_one_action_for_same_id(self):
        append = '<tf-append id="1" path="ok.txt">x</tf-append>'
        a = await self.setup_agent({"reasoning_content": append, "content": append + "Done."})
        await a.run("Append once.")
        self.assertEqual(self.out.read_bytes(), b"x")
        self.assertEqual(self.answer(), "Done.")
        self.assertEqual(len(a.context.records), 1)
        self.assertEqual(a.usage.turns[0].commands_executed, 1)
        self.assertEqual(a.messages[-1]["reasoning_content"], append)

    async def test_inline_example_retry_uses_available_native_channel_without_executing_sample(self):
        literal = json.dumps({"source": WRITE}, ensure_ascii=False)
        submit = native_write("tool_calls")
        submit["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] = json.dumps(
            {"path": "samples.json", "content": literal})
        a = await self.setup_agent({"reasoning_content": literal, "content": SUCCESS},
                                   Stream(submit, "[DONE]"), [FIXED],
                                   enable_native_tools=True, native_tools=["write"])
        await a.run("Store an example without executing it.")
        self.assertEqual(self.answer(), FIXED)
        self.assertFalse(self.out.exists())
        self.assertEqual((self.root / "samples.json").read_text("utf8"), literal)
        self.assertEqual([r.id for r in a.context.records], ["write-1"])
        feedback = self.bodies[1]["messages"][-1]["content"]
        self.assertIn("原生函数", feedback)
        self.assertNotIn("请使用完整 tf-* 标签", feedback)
        self.assertEqual([t["function"]["name"] for t in self.bodies[1]["tools"]], ["write"])

    async def test_parser_retry_respects_empty_tool_set(self):
        a = await self.setup_agent(["<tf-read/>"], [FIXED], enable_native_tools=True,
                                   native_tools=["unavailable_tool"])
        await a.run("Read.")
        self.assertFalse(self.bodies[1].get("tools"))
        self.assertIn("请使用完整 tf-* 标签", self.bodies[1]["messages"][-1]["content"])

    async def test_prose_in_reasoning_cannot_write_before_check(self):
        self.log.write_bytes(b"ERROR: missing asset\n")
        draft = "如果检查成功可以这样写 " + WRITE + "\n" + CHECK
        for parts in ([draft], list(draft)):
            with self.subTest(parts=len(parts)):
                frames = [choice({"reasoning_content":x}) for x in parts]
                a = await self.setup_agent(Stream(*frames, choice({"content": SUCCESS}, "stop"), "[DONE]"),
                                           [CHECK + WRITE + SUCCESS], [FIXED])
                await a.run("Create the marker only on success.")
                self.assertFalse(self.out.exists())
                self.assertEqual(self.answer(), FIXED)
                self.assertIn("inline_thought", [e["error_kind"] for e in self.events if e["type"]=="parser_error"])
                self.assertEqual([r.status for r in a.context.records], ["failed","skipped"])

    async def test_reasoning_line_restarts_after_prose_and_across_requests(self):
        content = 'Some prose.\r\n  ' + CHECK + WRITE
        frames = [choice({"reasoning_content":s}) for s in content]
        a = await self.setup_agent(Stream(*frames,choice({"content":SUCCESS},"stop"),"[DONE]"))
        await a.run("Create the marker.")
        self.assertEqual(self.answer(), SUCCESS)
        self.assertEqual(self.out.read_bytes(), b"passed")
        self.assertEqual(len(self.bodies), 1)

    async def test_empty_directory_call_teaches_body_without_guessing_a_path(self):
        a = await self.setup_agent(['<tf-list_files id="1" path="src" />'],
            ['<tf-list_files id="2">{}</tf-list_files>'], ["Done."])
        await a.run("List the workspace.")
        self.assertEqual([r.status for r in a.context.records], ["failed", "success"])
        self.assertIn('{"path":"src"}', str(self.bodies[1]))
        self.assertNotIn('"recursive":true', str(self.bodies[1]))
        self.assertIn("build.log", str(self.bodies[2]))

    async def test_distinct_ids_preserve_intentional_duplicate_writes(self):
        first = '<tf-append id="1" path="ok.txt">x</tf-append>'
        a = await self.setup_agent({"reasoning_content": first, "content": first.replace('"1"', '"2"') + "Done."})
        await a.run("Append twice.")
        self.assertEqual(self.out.read_bytes(), b"xx")
        self.assertEqual(a.usage.turns[0].commands_executed, 2)

    async def test_same_read_id_in_either_channel_uses_one_real_receipt(self):
        read = '<tf-read id="1" path="build.log" />'
        for think, text in [(read + read, ''), (read, read), ('', read + read)]:
            a = await self.setup_agent({"reasoning_content":think, "content":text}, ["Done."])
            await a.run("Read the log.")
            self.assertEqual(len(self.bodies), 2)
            self.assertEqual(len(a.context.records), 1)
            self.assertEqual(a.usage.turns[0].commands_executed, 1)
            self.assertFalse(any(e["type"] == "parser_error" for e in self.events))
            self.assertEqual(self.bodies[1]["messages"][-1]["content"].count("INFO: done"), 1)

    async def test_changed_arguments_on_replayed_read_stop_dependent_write(self):
        read = '<tf-read id="1" path="build.log" />'
        a = await self.setup_agent([read + read.replace('build.log', 'other.txt') + WRITE], [FIXED])
        await a.run("Read.")
        self.assertFalse(self.out.exists())
        self.assertEqual([r.status for r in a.context.records], ["success","failed","skipped"])
        self.assertIn("conflicts", json.dumps(self.bodies[1]))

    async def test_pass_one_request_no_read_grant_and_no_early_success(self):
        a = await self.setup_agent(["Starting." + CHECK[:8], CHECK[8:] + WRITE + SUCCESS])
        await a.run("Check then mark.")
        self.assertEqual(self.out.read_bytes(), b"passed")
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(self.answer(), "Starting." + SUCCESS)
        self.assertEqual([e["type"] for e in self.events if e["type"] in ("tool_completed", "text_delta")],
                         ["text_delta", "tool_completed", "tool_completed", "text_delta"])
        self.assertNotIn(a.executor._revision_key(str(self.log)), a.executor.snapshot_read_baselines()["full"])
        self.assertFalse(a.file_checks.active)

    async def test_unmet_keeps_counterexample_stops_write_and_removes_suffix_on_both_wires(self):
        self.log.write_bytes(b"INFO: start\nERROR: invoice total is zero\n")
        for protocol in ("openai", "anthropic"):
            with self.subTest(protocol=protocol):
                a = await self.setup_agent(["Before." + CHECK + WRITE + SUCCESS], [FIXED], protocol=protocol)
                await a.run("Check then mark.")
                self.assertFalse(self.out.exists())
                self.assertEqual([r.status for r in a.context.records], ["failed", "skipped"])
                self.assertEqual(self.answer(), "Before." + FIXED)
                sent = json.dumps(self.bodies[1])
                self.assertIn("invoice total is zero", sent)
                self.assertNotIn(SUCCESS, sent)
                self.assertEqual(a.stopped_reason, "completed")

    async def test_external_change_after_check_conflicts_before_mutation(self):
        def change(event):
            if event["type"] == "tool_completed" and event["tool"] == "check":
                self.log.write_bytes(b"ERROR: later")

        a = await self.setup_agent([CHECK + WRITE + SUCCESS], [FIXED], on_event=change)
        await a.run("Mark.")
        self.assertEqual([r.status for r in a.context.records], ["success", "conflict"])
        self.assertIn("revision_conflict", json.dumps(self.bodies[1]))
        self.assertFalse(self.out.exists())
        self.assertEqual(self.answer(), FIXED)

    async def test_check_cannot_treat_a_clipped_prefix_as_complete(self):
        self.log.write_bytes(b"x" * 300 + b"ERROR: past preview")
        a = await self.setup_agent([CHECK + WRITE], [FIXED], max_read_chars=12)
        await a.run("Check all bytes.")
        self.assertFalse(self.out.exists())
        self.assertIn("past preview", a.context.records[0].error)

    async def test_unknown_malformed_and_unreadable_inputs_block_effects(self):
        for bad in ('{"path":"missing","equals":"x"}', '{"path":"build.log","missing":"x"}',
                    '{"path":"build.log","contains":"INFO","not_contains":"ERROR:"}',
                    '{"path":"build.log","not_contains":null}', '{"path":"build.log","contains":""}', '{'):
            with self.subTest(body=bad):
                a = await self.setup_agent(['<tf-check id="1">' + bad + '</tf-check>' + WRITE + SUCCESS], [FIXED])
                await a.run("Check.")
                self.assertEqual([r.status for r in a.context.records], ["failed", "skipped"])
                self.assertFalse(self.out.exists())
                self.assertNotIn(SUCCESS, self.answer())

    async def test_custom_condition_is_instance_scoped_and_never_grants_full_baseline(self):
        a = await self.setup_agent([CHECK.replace('"not_contains":"ERROR:"', '"starts":"INFO"') + WRITE + SUCCESS])
        a.file_checks.register("starts", "文件开头", str.startswith)
        self.assertIn("starts", a.build_system_prompt())
        await a.run("Check.")
        self.assertEqual(self.out.read_bytes(), b"passed")
        other = await self.setup_agent()
        self.assertNotIn("starts", other.build_system_prompt())
        with self.assertRaises(ValueError):
            a.file_checks.register("starts", "again", str.startswith)
        no_edit = await a.executor.execute(Command("3", "write", path="build.log", content="oops"))
        self.assertEqual(no_edit.status, "conflict")

    async def test_same_response_can_repeat_a_check_but_another_turn_cannot_borrow_it(self):
        a = await self.setup_agent({"reasoning_content": CHECK + WRITE, "content": CHECK + WRITE + SUCCESS},
                                   [CHECK + '<tf-touch id="3" path="bad"/>Bad.'], [FIXED])
        await a.run("First.")
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(self.out.read_bytes(), b"passed")
        self.assertEqual(len(a.context.records), 2)
        self.log.write_bytes(b"ERROR: now")
        await a.run("Next.")
        self.assertFalse((self.root / "bad").exists())
        self.assertNotIn("Bad.", self.answer())
        self.assertFalse(a.file_checks.active)

    async def test_need_result_never_commits_post_boundary_prose_or_drops_prefix(self):
        head = 'Before.<tf-read id="1" path="build.log" need_result="true"/>'
        for pieces in ([head, WRITE + SUCCESS], [head + WRITE + SUCCESS]):
            a = await self.setup_agent(pieces, [FIXED])
            await a.run("Read.")
            self.assertEqual(self.answer(), "Before." + FIXED)
            self.assertFalse(self.out.exists())
            self.assertNotIn(SUCCESS, json.dumps(self.bodies[1]))

    async def test_null_is_rejected_across_sdk_and_native_calls(self):
        a = await self.setup_agent(enable_native_tools=True)
        await a.executor.read("build.log")
        for name in ("write", "append"):
            for arguments in ({"path":"build.log", "content": None}, {"path":None, "content":"no"},
                              {"path":"build.log"}, {"path":"build.log","content": 123}):
                direct = await a.tool_registry.execute(name, arguments)
                native = await a._execute_traditional_result(name, arguments)
                self.assertFalse(direct.success)
                self.assertFalse(native.success)
        self.assertFalse((self.root / "None").exists())
        self.assertEqual(self.log.read_bytes(), b"INFO: done\n")
        self.assertTrue((await a.tool_registry.execute("write", {"path":"build.log","content":"None"})).success)

    async def test_same_information_segment_then_block_on_native_failure(self):
        a = await self.setup_agent(enable_native_tools=True)
        await a._handle_traditional_tools([dict(id=str(i), name=name, input=json.dumps(args)) for i, (name, args) in
            enumerate([("read", {"path":"missing"}), ("read", {"path":"build.log"}),
                       ("write", {"path":"ok.txt","content":"bad"}), ("read", {"path":"build.log"})])])
        self.assertEqual([r.status for r in a.context.records], ["failed", "success", "skipped", "skipped"])
        self.assertFalse(self.out.exists())

    async def test_plan_pinned_receipt_never_lends_success_to_reused_id(self):
        a = await self.setup_agent(enable_native_tools=True)
        await a._execute_command(Command("1", "append", path="first", content="abc"))
        a.context.mark_injected("1")
        await a._update_plan_tool({"explanation":"", "steps":[
            {"id":"first","title":"A","acceptance":"A","status":"completed","evidence":["receipt:1"]}]})
        for i in range(2, MAX_EXECUTED_IDS + 2):
            cmd = Command(str(i), "mkdir", path="synthetic")
            a._remember_command(cmd.id, _command_hash(cmd))
            a.context.record(cmd, ExecutionResult(True, tool="mkdir"))
            a.context.records[-1].injected = 1
        a.compact()
        self.assertNotIn("1", a.to_snapshot()["executed_ids"])
        store = SessionStore(str(self.root / "test.json"))
        store.save(a.to_snapshot(), history=False)
        a.load_snapshot(store.load())
        for _ in range(2):
            await a._handle_traditional_tools([dict(id="1", name="write",
                input=json.dumps({"path":"build.log","content":"wrong"}))])
            self.assertNotIn('status="success"', a.messages[-1]["content"])
        self.assertEqual(self.log.read_bytes(), b"INFO: done\n")
        self.assertEqual(a.context.evidence_ref_for("1"), "receipt:1")
