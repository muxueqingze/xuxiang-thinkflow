"""The SDK answer is the confirmed visible stream, never raw provider fields."""
from test_decision_checks import DecisionFixture, CHECK, WRITE, SUCCESS, FIXED
from test_stream_completion_regression import Stream, choice


class AnswerTests(DecisionFixture):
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
