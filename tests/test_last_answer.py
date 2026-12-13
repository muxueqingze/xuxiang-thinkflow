"""The SDK answer is the confirmed visible stream, never raw provider fields."""
from tests.decision_fixture import DecisionFixture, CHECK, WRITE, SUCCESS, FIXED
from tests.stream_fixtures import Stream, choice


class AnswerTests(DecisionFixture):
    async def test_silent_deepseek_host_stops_on_an_empty_retry_or_an_earlier_budget(self):
        for limit, count in ((0, 1), (2, 2), (None, 2)):
            with self.subTest(limit=limit):
                a = await self.setup_agent({}, {}, {}, {}, max_auto_continues=limit, max_run_turns=4)
                a.config.provider.model = "deepseek-flash"
                a.config.require_final_response = False
                await a.run("Inspect.")
                self.assertEqual(a.stopped_reason, "incomplete_response")
                self.assertIsNone(a.last_answer)
                self.assertEqual(len(self.bodies), count)
                self.assertFalse(a.native_write_fallback)

    async def test_task_answer_starts_after_its_last_action(self):
        a = await self.setup_agent(['Checking.\n'+WRITE+'Confirmed.'])
        await a.run("Save and confirm.")
        self.assertEqual(self.answer(), "Checking.\nConfirmed.")
        self.assertEqual(a.last_answer, "Confirmed.")

    async def test_empty_provider_response_after_progress_does_not_repeat_the_write(self):
        # GLM returned a stop frame with reasoning only after writing the next file.
        second = '<tf-write id="3" path="next.txt">next</tf-write>'
        blank = {"reasoning_content": "checking"}
        a = await self.setup_agent([WRITE], blank, [second], blank, ["done"], max_auto_continues=None)
        await a.run("Write both files and confirm.")
        self.assertEqual((a.stopped_reason, a.last_answer), ("completed", "done"))
        self.assertEqual([r.id for r in a.context.records], ["2", "3"])
        self.assertEqual(self.out.read_bytes(), b"passed")
        self.assertEqual((self.root / "next.txt").read_bytes(), b"next")
        self.assertEqual([e["kind"] for e in self.events if e["type"] == "provider_protocol_error"],
                         ["empty_assistant_response"] * 2)

    async def test_empty_recovery_stops_on_second_blank_or_earlier_budget(self):
        for limit, count in ((0, 1), (1, 2), (None, 3)):
            with self.subTest(limit=limit):
                action = WRITE.replace("ok.txt", f"limit-{limit}.txt")
                a = await self.setup_agent([action], {}, {}, max_auto_continues=limit)
                await a.run("Write once and confirm.")
                self.assertEqual(a.stopped_reason, "incomplete_response")
                self.assertEqual(len(self.bodies), count)
                self.assertEqual(len(a.context.records), 1)
                self.assertIsNone(a.last_answer)
                end = next(event for event in self.events if event["type"] == "run_finished")
                self.assertEqual(end["auto_continues"], count - 1)
                if limit is not None:
                    self.assertIn("max_auto_continues", a.last_error)

    async def test_independent_requirements_recheck_disk_after_correcting_reply(self):
        a = await self.setup_agent(["DONE"], [WRITE + "extra"], ["DONE"])
        seen = []
        def disk():
            seen.append(self.out.exists())
            if not seen[-1]:
                return "Write the missing file."
        def reply():
            if a.last_answer != "DONE":
                return "Correct only the answer."
        await a.run("Do it.", check_completion=[disk, reply])
        self.assertEqual(seen, [False, True, True])
        self.assertEqual(a.last_answer, "DONE")
        self.assertEqual(len(a.context.records), 1)

    async def test_failed_requirement_cannot_keep_looping_or_pass_a_regression(self):
        a = await self.setup_agent(["First."], [WRITE + "extra"],
                                   ['<tf-write id="3" path="ok.txt">changed</tf-write>DONE'])
        def disk():
            if not self.out.exists() or self.out.read_bytes()!=b"passed":
                return "Need the correct file."
        await a.run("Do it.", check_completion=(disk, lambda: None if a.last_answer=="DONE" else "Wrong reply."))
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual(a.last_error, "Need the correct file.")
        self.assertIsNone(a.last_answer)
        self.assertEqual(len(self.bodies), 3)

    async def test_final_only_after_progress_and_length_continuation(self):
        a = await self.setup_agent(['Looking.<tf-read id="1" path="build.log"/>'],
                                   Stream(choice({"content":"One  \n"}, "length"), "[DONE]"),
                                   {"reasoning_content":"private", "content":" second\n"})
        await a.run("Read.")
        self.assertEqual(a.last_answer, "One  \n second\n")
        self.assertEqual(self.answer(), "Looking." + a.last_answer)

    async def test_retry_validates_last_answer_without_repeating_effect(self):
        a = await self.setup_agent([WRITE + "unexpected"], ["DONE"])
        attempts = []
        def validate():
            attempts.append(a.last_answer)
            if a.last_answer != 'DONE':
                return 'Use the requested single word.'
        await a.run("Mark.", check_completion=validate)
        self.assertEqual(attempts, ["unexpected", "DONE"])
        self.assertEqual(a.last_answer, "DONE")
        self.assertEqual(len(a.context.records), 1)

    async def test_failed_validation_clears_old_answer(self):
        a = await self.setup_agent(["first"], ["invalid"], ["still wrong"])
        await a.run("First.")
        self.assertEqual(a.last_answer, "first")
        await a.run("Second.", check_completion=lambda: "Wrong format")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIsNone(a.last_answer)

    async def test_failed_guard_does_not_return_unconfirmed_text(self):
        self.log.write_bytes(b"ERROR: denied")
        for protocol in ("openai","anthropic"):
            a = await self.setup_agent([CHECK + WRITE + SUCCESS], [FIXED], protocol=protocol)
            await a.run("Mark.")
            self.assertEqual(a.last_answer, FIXED)
            self.assertFalse(self.out.exists())

    async def test_answer_clears_on_invalid_task_and_session_replacement(self):
        a = await self.setup_agent(["one"], ["two"], ["three"])
        await a.run("First.")
        with self.assertRaises(ValueError):
            await a.run("Bad.", write_conditions={"bad":[]})
        self.assertIsNone(a.last_answer)
        await a.run("Second.")
        self.assertEqual(a.last_answer, "two")
        a.load_snapshot({})
        self.assertIsNone(a.last_answer)
        await a.run("Third.")
        self.assertEqual(a.last_answer, "three")
        a.reset_session()
        self.assertIsNone(a.last_answer)
