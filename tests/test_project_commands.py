"""Commands in subprojects and host builds must retain their execution evidence."""
import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

from src import ExecutionResult, SessionStore
from src.context import _command_hash
from src.executor import ExecutionCancelled
from src.parser import StreamingParser
from src.process_owner import spawn_owned
from test_decision_checks import DecisionFixture

PYTHON = "python" if os.name == "nt" else "python3"


class ProjectCommandTests(DecisionFixture):
    def project(self, name="作品 one"):
        directory = self.root / name
        directory.mkdir()
        (directory / "marker").write_text(name, encoding="utf8")
        return directory

    async def test_text_and_native_share_one_invocation_directory_without_changing_the_agent(self):
        first, second = self.project(), self.project("other")
        code = "from pathlib import Path; print(Path('marker').read_text(encoding='utf-8'))"
        agent = await self.setup_agent([f'<tf-python id="1" cwd="{first.name}">{code}</tf-python>'], ["Done."],
                                       enable_native_tools=True, security={"profile":"open"})
        original = os.getcwd()
        await agent.run("Check the first module.")
        self.assertEqual(agent.context.records[0].stdout.strip(), first.name)
        self.assertIn(first.name, str(self.bodies[-1]["messages"]))
        for tool in ("bash", "python"):
            args = {"cmd": f"{PYTHON} -c \"from pathlib import Path; print(Path('marker').read_text())\""} \
                if tool == "bash" else {"code": code}
            result = await agent._execute_traditional_result(tool, {**args, "cwd": second.name})
            self.assertTrue(result.success, result.error)
            self.assertEqual(result.stdout.strip(), second.name)
            self.assertEqual(agent.context.records[-1].path, second.name)
        self.assertEqual(os.getcwd(), original)
        self.assertEqual(Path(agent.executor.cwd), self.root)
        self.assertIn("cwd", next(t["function"] for t in agent._openai_provider_tools()
                                   if t["function"]["name"] == "python")["parameters"]["properties"])

    async def test_working_directory_is_approved_hashed_and_checked_before_spawn(self):
        self.project("one")
        self.project("two")
        agent = await self.setup_agent(["unused"], security={"profile": "balanced", "approval_mode": "request_all"})
        agent.approval_handler = AsyncMock(return_value=True)
        parse = lambda path: StreamingParser().feed(f'<tf-bash id="1" cwd="{path}" cmd="{PYTHON} -V"/>')[0]
        first, other = parse("one"), parse("two")
        self.assertNotEqual(_command_hash(first), _command_hash(other))
        with patch("src.executor.spawn_owned", wraps=spawn_owned) as spawn:
            result = await agent._execute_command(first)
            self.assertTrue(result.success, result.error)
            agent.approval_handler.assert_awaited_once_with("bash", {"cmd": f"{PYTHON} -V", "cwd": "one"})
            self.assertEqual(Path(spawn.await_args.kwargs["cwd"]), self.root / "one")
            self.assertFalse((await agent._execute_command(other)).success)
            for i, cwd in enumerate(("..", "missing", "one/marker"), 2):
                bad = StreamingParser().feed(f'<tf-python id="{i}" cwd="{cwd}">print(1)</tf-python>')[0]
                denied = await agent._execute_command(bad)
                self.assertFalse(denied.success, (cwd, denied))
            self.assertEqual(spawn.await_count, 1)

    async def test_build_waits_for_already_queued_steering(self):
        project = self.project("sub")
        (project / "package.json").write_bytes(b"{}")
        (project / "node_modules").mkdir()
        agent = await self.setup_agent(['<tf-touch id="1" path="sub/input"/>Prepared.'], ["Cancelled."],
                                       delivery_verify=True)
        agent.steering_source = AsyncMock(side_effect=[[{"prompt": "Stop before building."}], []])
        with patch.object(agent.executor, "_run_process", new_callable=AsyncMock,
                          return_value=ExecutionResult(True, "bash", exit_code=0)) as spawn:
            await agent.run("Prepare and build.")
            spawn.assert_not_awaited()
        self.assertEqual(agent.last_answer, "Cancelled.")
        self.assertEqual(len(self.bodies), 2)

    async def test_cancelled_script_verification_does_not_block_the_correction(self):
        agent = await self.setup_agent(['<tf-write id="1" path="later.py">print(42)</tf-write>Saved.'],
                                       ["Cancelled."], auto_verify_runnable_artifacts=True)
        agent.steering_source = AsyncMock(side_effect=[[{"prompt": "Cancel. Don't run it."}], []])
        await agent.run("Create the script.")
        self.assertEqual(agent.stopped_reason, "completed")
        self.assertEqual(agent.last_answer, "Cancelled.")
        self.assertEqual(len(self.bodies), 2)
        self.assertNotIn("VERIFY REQUIRED", str(self.bodies))

    async def test_auto_build_uses_registered_tool_and_persists_the_actual_result(self):
        project = self.project("sub")
        (project / "package.json").write_bytes(b"{}")
        (project / "node_modules").mkdir()
        agent = await self.setup_agent(['<tf-touch id="1" path="sub/input"/>Ready.'], delivery_verify=True)
        store = SessionStore(str(self.root / "host.json"), cwd=str(self.root))
        store.bind(agent)
        observed = []
        async def build(payload):
            observed.append(payload)
            return ExecutionResult(True, tool="bash", stdout="compiled\n", exit_code=0)
        spec = agent.tool_registry.registration("bash")
        agent.tool_registry.register(spec, build, pass_call_id=False)
        with patch.object(agent.executor, "_run_process", new_callable=AsyncMock,
                          return_value=ExecutionResult(True, "bash", exit_code=0)) as spawn:
            await agent.run("Build.")
            spawn.assert_not_awaited()
        self.assertEqual(agent.stopped_reason, "completed")
        self.assertEqual(observed, [{"cmd": "npm run build", "cwd": str(project)}])
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(len([e for e in self.events if e.get("channel") == "delivery"
                              and e["type"] == "tool_completed"]), 1)
        saved = store.load()
        r = saved["context"]["records"][-1]
        self.assertEqual((r["cmd"], r["status"], r["exit_code"]), ("npm run build", "success", 0))
        self.assertEqual(r["request_ref"], "request:1")
        self.assertIn("compiled", agent.context.recall(r["output_refs"]["stdout"]))

    async def test_steering_during_a_build_stops_obsolete_repairs_and_later_projects(self):
        for name in ("a", "b"):
            project = self.project(name)
            (project / "package.json").write_bytes(b"{}")
            (project / "node_modules").mkdir()
        agent = await self.setup_agent(
            ['<tf-touch id="1" path="a/task"/><tf-touch id="2" path="b/task"/>Prepared.'],
            ["Stopped."], delivery_verify=True)
        pending, built = [], []
        async def steer():
            return [pending.pop()] if pending else []
        async def build(payload):
            built.append(Path(payload["cwd"]).name)
            pending.append({"prompt": "Stop before the next package."})
            return ExecutionResult(False, "bash", error="obsolete failure", exit_code=1)
        agent.steering_source = steer
        agent.tool_registry.register(agent.tool_registry.registration("bash"), build, pass_call_id=False)
        await agent.run("Prepare and check both.")
        self.assertEqual(built, ["a"])
        self.assertEqual(agent.last_answer, "Stopped.")
        self.assertEqual(len(self.bodies), 2)
        self.assertIn("Stop before the next package.", str(self.bodies[-1]))
        self.assertNotIn("Fix the files", str(self.bodies[-1]))

    async def test_shell_in_subproject_confirms_only_the_script_in_that_directory(self):
        self.project("sub")
        agent = await self.setup_agent(
            ['<tf-write id="1" path="sub/check.py">print(42)</tf-write>'
             f'<tf-bash id="2" cwd="sub" cmd="{PYTHON} check.py" />'], ["Verified."],
            security={"profile": "open"}, auto_verify_runnable_artifacts=True)
        await agent.run("Write and test in sub.")
        self.assertEqual(agent.last_answer, "Verified.")
        self.assertEqual(len(self.bodies), 2)
        self.assertEqual(agent.context.records[-1].stdout.strip(), "42")

    async def test_steering_after_install_does_not_authorize_a_new_build(self):
        (self.root / "package.json").write_bytes(b"{}")
        agent = await self.setup_agent(['<tf-touch id="1" path="input"/>Prepared.'], ["Stopped."],
                                       delivery_verify=True)
        commands = []
        incoming = []
        async def steer():
            return [incoming.pop()] if incoming else []
        async def install(payload):
            commands.append(payload["cmd"])
            if len(commands) == 1:
                incoming.append({"prompt": "Stop, do not build."})
            return ExecutionResult(True, "bash", exit_code=0)
        check = AsyncMock(return_value="obsolete contract")
        agent.steering_source = steer
        agent.tool_registry.register(agent.tool_registry.registration("bash"), install, pass_call_id=False)
        await agent.run("Install and build.", check_completion=check)
        self.assertEqual(commands, ["npm install"])
        self.assertEqual(agent.last_answer, "Stopped.")
        check.assert_not_awaited()

    async def test_turn_limit_keeps_a_late_stop_before_building_another_package(self):
        for name in ("a", "b"):
            project = self.project(name)
            (project / "package.json").write_bytes(b"{}")
            (project / "node_modules").mkdir()
        agent = await self.setup_agent(
            ['<tf-touch id="1" path="a/task"/><tf-touch id="2" path="b/task"/>Ready.'],
            max_run_turns=1, delivery_verify=True)
        pending, built = [], []
        async def steer():
            return [pending.pop()] if pending else []
        async def build(payload):
            built.append(Path(payload["cwd"]).name)
            pending.append({"prompt": "Stop before B."})
            return ExecutionResult(True, "bash", exit_code=0)
        agent.steering_source = steer
        agent.tool_registry.register(agent.tool_registry.registration("bash"), build, pass_call_id=False)
        await agent.run("Build both.")
        self.assertEqual(built, ["a"])
        self.assertEqual(agent.stopped_reason, "max_run_turns")
        self.assertEqual(agent.conversation.current_input, "Stop before B.")
        self.assertEqual(agent.unfinished_request()["request_ref"], "request:2")
        self.assertEqual(len(self.bodies), 1)

    async def test_run_deadline_keeps_the_cancelled_process_receipt(self):
        (self.root / "package.json").write_bytes(b"{}")
        (self.root / "node_modules").mkdir()
        agent = await self.setup_agent(['<tf-touch id="1" path="input"/>Ready.'],
                                       delivery_verify=True, max_run_seconds=0.25)
        async def build(_):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                raise ExecutionCancelled(ExecutionResult(False, "bash", stdout="partial", status="cancelled"))
        agent.tool_registry.register(agent.tool_registry.registration("bash"), build, pass_call_id=False)
        await agent.run("Build.")
        self.assertEqual(agent.stopped_reason, "max_run_seconds")
        self.assertEqual(agent.unfinished_request()["reason"], "max_run_seconds")
        self.assertEqual(agent.context.records[-1].status, "cancelled")
        self.assertIn("partial", agent.context.recall("receipt:2:stdout"))
        self.assertFalse(self.events[-1]["cancelled"])

    async def test_generated_script_requires_a_run_of_its_final_version(self):
        self.project("a")
        self.project("b")
        agent = await self.setup_agent(
            ['<tf-write id="1" path="a/main.py">print(41)</tf-write>'
             '<tf-write id="2" path="b/generate.py">from pathlib import Path\n'
             'Path("../a/main.py").write_text("print(42)")</tf-write>'
             f'<tf-bash id="3" cwd="a" cmd="{PYTHON} -B main.py"/>'],
            [f'<tf-bash id="4" cwd="b" cmd="{PYTHON} -B generate.py"/>'], ["Verified."],
            [f'<tf-bash id="5" cwd="a" cmd="{PYTHON} -B main.py"/>'], ["Verified final."],
            security={"profile":"open"}, auto_verify_runnable_artifacts=True)
        await agent.run("Check both final scripts.")
        self.assertEqual(agent.last_answer, "Verified final.")
        self.assertIn("DELIVERY VERIFY REQUIRED", str(self.bodies[3]["messages"][-1]))
        self.assertEqual([r.stdout.strip() for r in agent.context.records if r.id in ("3", "5")], ["41", "42"])
