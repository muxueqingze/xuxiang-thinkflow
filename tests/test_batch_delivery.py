"""A declaration of corresponding outputs is checked against real file receipts."""
import json
import os
from unittest import skipUnless
from unittest.mock import patch

from tests.decision_fixture import DecisionFixture
from tests.stream_fixtures import Wire, steering


TASK = "为 source/ 的每个文件在 product/ 生成同名文件。最后只答总数。"


def pair(index, name):
    return (f'<tf-read id="{index}" path="source/{name}.txt" />',
            f'<tf-write id="{index+1}" path="product/{name}.txt">{name}</tf-write>')


class BatchDeliveryTests(DecisionFixture):
    async def test_only_an_explicit_numeric_count_is_compared_with_the_confirmed_set(self):
        items = [pair(2*i+1, n) for i, n in enumerate(("first", "second", "third", "fourth"))]
        for index, reply in enumerate(("Verified.", "3", "4 份")):
            with self.subTest(reply=reply):
                folder = f"output{index}/"
                writes = [w.replace("product/", folder) for _, w in items]
                agent = await self.setup_agent([r for r, _ in items], [*writes, reply], ["4"])
                await agent.run(TASK.replace("product/", folder) + "全部通过后只回复文件数的阿拉伯数字。")
                self.assertEqual(agent.last_answer, "4")
                self.assertEqual(self.answer(), "4")
                self.assertEqual(len(agent.context.records), 8)
                self.assertTrue(all(r.status == "success" for r in agent.context.records))

    async def test_a_helper_outside_an_explicit_final_folder_is_reported_without_deleting_it(self):
        (self.root / 'GUIDE.md').write_text("最终只交付 product 下的同名文件。", encoding="utf-8")
        copies = ''.join(f'<tf-copy id="{i}" path="source/{name}.txt" dest="product/{name}.txt"/>'
                         for i, name in enumerate(("first", "second", "third", "fourth"), 2))
        script = '<tf-write id="1" path="_convert.py">print(1)</tf-write>'
        agent = await self.setup_agent([script + copies + "All done."], ["Still done."])
        await agent.run("按 GUIDE.md 处理。" + TASK)
        self.assertIn("_convert.py", agent.last_error)
        self.assertNotEqual(agent.stopped_reason, "completed")
        self.assertEqual((self.root / "_convert.py").read_bytes(), b"print(1)")
        self.assertIsNone(agent.last_answer)

    async def test_temporary_helper_removed_before_the_end_is_not_requested_again(self):
        (self.root / 'GUIDE.md').write_text("Only deliver files in product/.", encoding="utf-8")

        def retire(e):
            if e['type'] == 'tool_completed' and e['id'] == "1":
                (self.root / "_helper.py").rename(self.root / "product" / "fourth.txt")

        (self.root / "product").mkdir()
        copies = ''.join(f'<tf-copy id="{i}" path="source/{name}.txt" dest="product/{name}.txt"/>'
                         for i, name in enumerate(("first", "second", "third"), 2))
        a = await self.setup_agent(['<tf-write id="1" path="_helper.py">fourth</tf-write>' + copies + "4"],
                                   on_event=retire, max_auto_continues=0)
        await a.run("Follow GUIDE.md. " + TASK)
        self.assertEqual(a.last_answer, "4")
        self.assertFalse((self.root / "_helper.py").exists())

    async def test_an_extra_file_and_a_subsequent_peer_edit_are_independent_gaps(self):
        main = self.root / "product" / "first.txt"
        def peer(event):
            if event['type'] == 'workspace_changed' and event['changes'][0]['status'] == 'extra':
                (self.root / "notes.txt").rename(main.parent / "notes.txt")
                main.write_bytes(b"revised")
        copies = ''.join(f'<tf-copy id="{i}" path="source/{name}.txt" dest="product/{name}.txt"/>'
                         for i, name in enumerate(("first", "second", "third", "fourth"), 2))
        agent = await self.setup_agent(['<tf-write id="1" path="notes.txt">notes</tf-write>' + copies + "Draft."],
                                       ["Moved."], ['<tf-read id="6" path="product/first.txt"/>'], ["Reviewed."],
                                       on_event=peer)
        await agent.run(TASK + "最终只交付 product/。")
        self.assertEqual(agent.last_answer, "Reviewed.")
        self.assertEqual(main.read_bytes(), b"revised")
        self.assertEqual([e['changes'][0]['status'] for e in self.events if e['type'] == 'workspace_changed'],
                         ["extra", "changed"])

    async def test_default_budget_allows_more_than_eight_verified_batch_advances(self):
        use = ["first", "second", "third", "fourth"] + [f"more-{n}" for n in range(8)]
        for name in use[4:]:
            (self.root / "source" / (name + ".txt")).write_bytes(name.encode())
        packets = [pair(i * 2 + 1, name) for i, name in enumerate(use)]
        commands = [[r for r, _ in packets]] + [[w + ("12" if i == 11 else "Next.")] for i, (_, w) in enumerate(packets)]
        a = await self.setup_agent(*commands)
        await a.run(TASK)
        self.assertEqual(a.last_answer, "12")
        self.assertEqual(self.events[-1]["auto_continues"], 11)
        self.assertEqual(len(a.context.records), 24)

    async def test_an_explicit_continuation_cap_is_still_a_hard_limit(self):
        packets = [pair(i * 2 + 1, name) for i, name in enumerate(("first", "second", "third"))]
        a = await self.setup_agent([r for r, _ in packets], [packets[0][1] + "Next."],
                                   [packets[1][1] + "Next."], max_auto_continues=1)
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn("max_auto_continues=1", a.last_error)
        self.assertIn("2/4", a.last_error)
        self.assertEqual(len(self.bodies), 3)

    async def test_stalled_announcement_gets_one_batch_of_unseen_sources_and_can_finish(self):
        read, write = pair(1, "first")
        # Remove reliance on the model knowing what the next source contains.
        (self.root / "source" / "fourth.txt").write_bytes(b"new-input-431")
        next_writes = "".join(pair(i, name)[1] for i, name in ((2, "second"), (3, "third"), (4, "fourth")))
        a = await self.setup_agent([read], [write + "Will read the next input."],
                                   ["Now reading."], [next_writes + "4"])
        await a.run(TASK)
        self.assertEqual(a.last_answer, "4")
        self.assertEqual(self.answer(), "4")
        self.assertEqual(len(self.bodies), 4)
        self.assertNotIn("new-input-431", json.dumps(self.bodies[2]))
        self.assertIn("new-input-431", json.dumps(self.bodies[3]))
        supplied = [e["path"] for e in self.events if e.get("channel") == "delivery"
                    and e["type"] == "tool_completed" and e["tool"] == "read"]
        self.assertEqual(supplied, ["source/fourth.txt", "source/second.txt", "source/third.txt"])

    async def test_script_delivery_proves_a_pair_only_in_the_named_output_directory(self):
        (self.root / "GUIDE.md").write_text("最终只交付 product 下的同名文件。", encoding="utf8")
        read, _ = pair(1, "first")
        script = ('<tf-python id="2">from pathlib import Path\nPath("product").mkdir()\n'
                  'Path("product/first.txt").write_bytes(b"first")</tf-python>')
        writes = ''.join(pair(i, name)[1] for i, name in ((3, "second"), (4, "third"), (5, "fourth")))
        agent = await self.setup_agent([read], [script], ["Preparing."], ["Continuing."], [writes + "4"])
        await agent.run("按 GUIDE.md 处理。" + TASK)
        self.assertEqual(agent.last_answer, "4")
        self.assertEqual(self.answer(), "4")
        self.assertEqual([r.tool for r in agent.context.records], ["read", "python"] + ["read"] * 3 + ["write"] * 3)
        self.assertEqual((self.root / "product/first.txt").read_bytes(), b"first")

    async def test_an_unrelated_disk_output_is_not_a_pair(self):
        (self.root / "GUIDE.md").write_text("最终只交付 product 下的同名文件。", encoding="utf8")
        (self.root / "product").mkdir()
        (self.root / "product/second.txt").write_bytes(b"unrelated")
        a = await self.setup_agent([pair(1, "first")[0]], ["Ready."], ["Still ready."])
        await a.run("按 GUIDE.md 处理。" + TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual([r.path for r in a.context.records], ["source/first.txt"])

    async def test_next_inputs_follow_proven_progress_and_stay_within_a_page(self):
        for name in ("second", "third", "fourth"):
            (self.root / "source" / (name + ".txt")).write_bytes(name.encode() + b"." * 3000)
        read, write = pair(1, "first")
        batch = pair(2, "fourth")[1] + pair(3, "second")[1]
        a = await self.setup_agent([read], [write + "Next."], ["Reading now."], [batch + "Next."],
                                   [pair(4, "third")[1] + "4"])
        await a.run(TASK)
        self.assertEqual(a.last_answer, "4")
        self.assertEqual(len(self.bodies), 5)
        supplied = [(e["turn"], e["path"]) for e in self.events if e.get("channel") == "delivery"
                    and e["type"] == "tool_completed"]
        self.assertEqual(supplied, [(3, "source/fourth.txt"), (3, "source/second.txt"), (4, "source/third.txt")])
        self.assertEqual(self.events[-1]["auto_continues"], 3)

    async def test_partial_page_does_not_supply_unrequested_inputs_from_the_next_page(self):
        for n in range(9):
            (self.root / "source" / f"extra-{n}.txt").write_bytes(b"x")
        read, write = pair(1, "first")
        a = await self.setup_agent([read], [write + "Next."], ["Reading."],
                                   [pair(2, "extra-0")[1] + "Working."], ["Still working."])
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn("2/13", a.last_error)
        self.assertEqual([e["path"] for e in self.events
                          if e.get("channel") == "delivery" and e["type"] == "tool_completed"],
                         [f"source/extra-{i}.txt" for i in range(8)])
        self.assertEqual([r.path for r in a.context.records if r.tool == "write"],
                         ["product/first.txt", "product/extra-0.txt"])

    async def test_no_automatic_read_of_an_oversized_source(self):
        for name in ("second", "third", "fourth"):
            (self.root / "source" / (name + ".txt")).write_bytes(b"." * 8001)
        read, write = pair(1, "first")
        a = await self.setup_agent([read], [write + "Next."], ["Still waiting."])
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual([r.tool for r in a.context.records], ["read", "write"])

    async def test_no_background_read_on_budget_exhaustion_or_an_already_observed_input(self):
        read, write = pair(1, "first")
        a = await self.setup_agent([read], [write + "Next."], ["No progress."], max_auto_continues=1)
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertEqual([r.tool for r in a.context.records], ["read", "write"])
        scripts = [pair(2*i+1, name) for i, name in enumerate(("first", "second", "third", "fourth"))]
        b = await self.setup_agent([r for r, _ in scripts], [scripts[1][1] + "Next."], ["No progress."])
        await b.run(TASK)
        self.assertEqual(b.stopped_reason, "incomplete_response")
        self.assertEqual(len(b.context.records), 5)

    async def test_multiple_suffixes_are_checked_in_a_single_pass(self):
        for name in ("one.md", "two.md"):
            (self.root / "source" / name).write_bytes(b"text")
        commands = ('<tf-copy id="1" path="source/first.txt" dest="product/first.txt"/>'
                    '<tf-copy id="2" path="source/one.md" dest="product/one.md"/>')
        a = await self.setup_agent([commands + "Done."], ["No more."])
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn("product/two.md", a.last_error)
        self.assertIn("product/second.txt", a.last_error)
        self.assertIn("2/6", a.last_error)

    async def test_unique_glob_and_unrelated_directory_do_not_hide_the_observed_pair(self):
        first = '<tf-read id="1" path="source" glob="fir*.txt"/>'
        a = await self.setup_agent([first], [pair(1, "first")[1] + "Done."], ["No more."], ["Still done."])
        await a.run(TASK + "不要修改 archive/。")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn("product/second.txt", a.last_error)
        self.assertNotIn("archive/", a.last_error)

    async def test_previewing_a_template_never_asks_for_a_copy_in_the_source(self):
        (self.root / "product").mkdir()
        (self.root / "product" / "example.md").write_bytes(b"Example")
        a = await self.setup_agent(['<tf-read id="1" path="product/example.md"/>'], ["Done."], ["No more."])
        await a.run(TASK)
        self.assertNotIn("source/example.md", a.last_error)
        self.assertNotIn("source/example.md", json.dumps(self.bodies))

    async def test_source_and_destination_can_be_separated_by_a_comma(self):
        read, write = pair(1, "first")
        agent = await self.setup_agent([read], [write + "Done."], ["No more."], ["Still done."])
        await agent.run("逐个处理 source/ 的每份文件，在 product/ 写入同名文件。")
        self.assertEqual(agent.stopped_reason, "incomplete_response")
        self.assertIn("product/second.txt", agent.last_error)

    async def test_check_goes_to_the_project_only_after_all_files_and_the_summary_are_present(self):
        (self.root / 'GUIDE.md').write_text("在根目录 totals.json 交接总次数。", encoding='utf-8')
        items = [pair(2*i+1, name) for i, name in enumerate(('first', 'second', 'third', 'fourth'))]
        a = await self.setup_agent([r for r, _ in items], [*(w for _, w in items), "4"],
                                   ['<tf-write id="10" path="totals.json">{"count":4}</tf-write>4'])
        observed = []
        def project():
            observed.append((self.root / "totals.json").is_file())
            return None if observed[-1] else "Project validation failed."
        await a.run("按 GUIDE.md 处理。"+TASK+"全部完成后汇总交接。", check_completion=project)
        self.assertEqual(observed, [True])
        self.assertEqual(a.last_answer, "4")
        self.assertIn("totals.json", json.dumps(self.bodies[-1]))
        self.assertIn("4/4", json.dumps(self.bodies[-1]))

    async def test_authorized_subset_does_not_request_writes_outside_host_grants(self):
        read, write = pair(1, 'first')
        a = await self.setup_agent([read], [write + 'Done.'], security={'write_roots': ['product/first.txt']})
        await a.run(TASK)
        self.assertEqual(a.last_answer, 'Done.')
        self.assertEqual(len(self.bodies), 2)

    async def test_a_named_output_directory_can_be_checked_before_the_first_tool(self):
        (self.root / "GUIDE.md").write_text("最终只交付 product 下的同名文件。", encoding="utf8")
        task = "按 GUIDE.md 处理。" + TASK + "只回复文件数的阿拉伯数字。"
        agent = await self.setup_agent(["4"], ["4"])
        await agent.run(task)
        self.assertEqual(agent.stopped_reason, "incomplete_response")
        self.assertIsNone(agent.last_answer)
        self.assertIn("0/4", agent.last_error)
        self.assertIn("product/second.txt", agent.last_error)
        self.assertFalse(agent.context.records)
        self.assertFalse((self.root / "product").exists())
        self.assertNotIn("ignored.txt", str(self.bodies[1]))

    async def test_check_a_script_only_batch_without_treating_input_names_as_read_receipts(self):
        (self.root / "GUIDE.md").write_text("Only deliver files in product/.", encoding="utf8")
        script = ('<tf-python id="1">from pathlib import Path\nPath("product").mkdir()\n'
                  'Path("product/first.txt").write_bytes(b"first")</tf-python>')
        a = await self.setup_agent([script], ["Done."], ["Still done."])
        await a.run("Follow GUIDE.md. " + TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn("1/4", a.last_error)
        self.assertEqual([r.tool for r in a.context.records], ["python"])
        self.assertFalse(a.executor.has_pending_reads)

    async def test_proven_empty_input_is_not_an_arbitrary_file_count(self):
        (self.root / "empty").mkdir()
        a = await self.setup_agent(["3"], ["0"])
        await a.run(TASK.replace("source/", "empty/") + "最终只交付 product/。只回复文件数的阿拉伯数字。")
        self.assertEqual(a.last_answer, "0")
        self.assertEqual(self.answer(), "0")
        self.assertFalse(a.context.records)

    async def test_an_observed_source_and_explicit_destination_reveal_a_completely_missing_batch(self):
        a = await self.setup_agent(['<tf-read id="1" path="source/first.txt"/>'], ["Ready."], ["Ready again."])
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn("product/second.txt", a.last_error)
        self.assertIn("4 份", a.last_error)

    async def test_a_copy_supplies_both_halves_of_the_correspondence(self):
        copy = '<tf-copy id="1" path="source/first.txt" dest="product/first.txt"/>'
        a = await self.setup_agent([copy + "Ready."], ["Ready again."])
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn("product/second.txt", a.last_error)
        self.assertIn("3 份", a.last_error)

    async def test_explicit_user_cancellation_stops_the_previous_requirements(self):
        a = await self.setup_agent(['<tf-read id="1" path="source/first.txt"/>'], ['Cancelled.'])
        a.steering_source = steering("取消之前的交付，确认即可。")
        await a.run("Create report.json. "+TASK)
        self.assertEqual(a.stopped_reason, "completed")
        self.assertEqual(len(self.bodies), 2)
        self.assertEqual(a.last_answer, "Cancelled.")

    @skipUnless(os.name == "nt", "Windows case rules")
    async def test_mixed_case_suffix_and_one_missing_entry_per_file(self):
        (self.root / "source" / "CASE.TXT").write_bytes(b'data')
        read, write = pair(1, "first")
        a = await self.setup_agent([read], [write + "Done."], max_auto_continues=0)
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn("case.txt", a.last_error.lower())
        self.assertIn("CASE.TXT", a.last_error)
        self.assertIn("4 份", a.last_error)

    async def test_a_removed_source_folder_is_reported_instead_of_crashing(self):
        def peer(event):
            if event["type"] == "tool_completed" and event["tool"] == "write":
                (self.root / "source").rename(self.root / "moved")
        read, write = pair(1, "first")
        a = await self.setup_agent([read], [write + "Done."], on_event=peer)
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, "delivery_verification_failed")
        self.assertIn("来源", a.last_error)
        self.assertIsNone(a.last_answer)

    async def test_a_named_final_report_is_a_separate_requirement_after_the_batch(self):
        (self.root / "rules.md").write_text("全部配对后，在根目录 result.json 记录本批总数。", encoding="utf8")
        items = [pair(2*i+1, name) for i, name in enumerate(('first', 'second', 'third', 'fourth'))]
        a = await self.setup_agent([r for r, _ in items], [*(w for _, w in items), '4'],
                                   ['<tf-write id="9" path="result.json">{"count":4}</tf-write>4'])
        await a.run("按 rules.md 处理。"+TASK+"全部做完汇总交接。")
        self.assertEqual(len(self.bodies), 3)
        self.assertIn("result.json", json.dumps(self.bodies[2]))
        self.assertEqual(self.answer(), "4")
        self.assertEqual((self.root / 'result.json').read_bytes(), b'{"count":4}')

    async def test_redirecting_a_batch_does_not_reuse_the_previous_destination(self):
        read, write = pair(1, "first")
        a = await self.setup_agent([read], [write.replace("product/", "new/") + "Partial."], ["Still done."],
                                   ["No progress."])
        a.steering_source = steering(TASK.replace("product/", "new/"))
        await a.run(TASK + "最终只交付 product/。")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn("new/second.txt", a.last_error)
        self.assertNotIn("product/", a.last_error)

    async def test_steering_keeps_matching_output_requirements_during_format_correction(self):
        read, write = pair(1, "first")
        a = await self.setup_agent([read], [write + 'Done.'], ['No progress.'], ['Still waiting.'])
        a.steering_source = steering("请保持 UTF-8。")
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, 'incomplete_response')
        self.assertIn("product/third.txt", a.last_error)

    async def test_do_not_hash_all_completed_siblings_on_every_partial_attempt(self):
        from src.changes import read_optional_bytes
        scripts, reads = [], []
        for i, name in enumerate(("first", "second", "third", "fourth")):
            read, write = pair(2*i+1, name)
            scripts.extend([[read], [write + "4"]])
        a = await self.setup_agent(*scripts)
        def count(file):
            if "product" in str(file):
                reads.append(str(file))
            return read_optional_bytes(file)
        compare = a.executor._compare_inputs
        def observe(*args):
            with patch("src.executor.read_optional_bytes", count):
                return compare(*args)
        with patch.object(a.executor, "_compare_inputs", side_effect=observe):
            await a.run(TASK)
        self.assertEqual(a.stopped_reason, "completed")
        self.assertEqual(len(reads), 4)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        source = self.root / 'source'
        source.mkdir()
        for item in ("first", "second", "third", "fourth", "ignored"):
            (source / (item + ".txt")).write_bytes(item.encode())
        (source / ".gitignore").write_bytes(b"ignored.txt\n")
        (source / "subdir").mkdir()
        (source / "subdir/shadow.txt").write_bytes(b"other batch")

    async def test_smaller_gaps_allow_continuation_without_rewriting_previous_work(self):
        scripts = []
        for i, name in enumerate(("first", "second", "third", "fourth")):
            read, write = pair(2*i+1, name)
            scripts.extend([[read], [write + ("4" if i == 3 else "Next batch.")]])
        a = await self.setup_agent(*scripts)
        await a.run(TASK)
        self.assertEqual(a.last_answer, "4")
        self.assertEqual(self.answer(), "4")
        self.assertEqual(len(self.bodies), 8)
        self.assertEqual([r.id for r in a.context.records], list(map(str, range(1,9))))
        self.assertIn("product/second.txt", json.dumps(self.bodies[2]))
        self.assertIn("1/4", json.dumps(self.bodies[2]))
        self.assertNotIn("ignored.txt", json.dumps(self.bodies[2]))
        self.assertFalse((self.root / "product/subdir").exists())
        self.assertEqual(a.stopped_reason, "completed")

    async def test_status_only_or_unrelated_work_cannot_reset_a_missing_batch(self):
        read, write = pair(1, 'first')
        a = await self.setup_agent([read], [write + 'Next.'], ['<tf-touch id="3" path="unrelated" />Done.'])
        await a.run("For each file in source/ create an output with the same name in product/.")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIsNone(a.last_answer)
        self.assertIn('product/second.txt', a.unfinished_request()['missing'])
        self.assertEqual(len(self.bodies), 3)

    async def test_pairing_does_not_require_folder_names_if_receipts_are_unambiguous(self):
        first = pair(1, 'first')
        second = pair(3, 'second')
        a = await self.setup_agent([first[0] + second[0]], [first[1] + second[1] + 'Done.'],
                                   ['No progress.'], ['Still waiting.'])
        await a.run("为每份原稿生成同名副本。")
        self.assertEqual(a.stopped_reason, "incomplete_response")
        self.assertIn('product/third.txt', a.last_error)

    async def test_a_sample_and_a_question_do_not_turn_into_a_whole_batch(self):
        for i, task in enumerate(("Only convert one sample with the same name.",
                                  "Do not create a file with the same name for every input.",
                                  "要给每个文件生成同名副本吗？",
                                  "Example:\n```\n" + TASK + "\n```")):
            read, write = pair(1, ('first', 'second', 'third', 'fourth')[i])
            a = await self.setup_agent([read], [write+'Sample.'])
            await a.run(task)
            self.assertEqual(a.last_answer, 'Sample.')
            self.assertEqual(len(self.bodies), 2)

    async def test_continue_after_checkpoint_remembers_the_batch_without_releasing_a_new_task(self):
        first = pair(1, 'first')
        a = await self.setup_agent([first[0]], [first[1] + 'Partial.'], max_auto_continues=0)
        await a.run(TASK)
        self.assertEqual(a.stopped_reason, 'incomplete_response')
        b = await self.setup_agent(["Done."], ["Done again."], ["No more."], ["New question."])
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(b.stopped_reason, 'incomplete_response')
        self.assertIn('product/third.txt', b.last_error)
        self.assertEqual([r.tool for r in b.context.records], ["read", "write", "read", "read", "read"])
        await b.run("What is here?")
        self.assertEqual(b.last_answer, "New question.")
        self.assertEqual(len(self.bodies), 4)

    async def test_successful_complete_batch_still_needs_only_the_original_two_turns(self):
        items = [pair(2*i+1, name) for i, name in enumerate(('first','second','third','fourth'))]
        a = await self.setup_agent(Wire([r for r, _ in items]), [*(w for _,w in items), '4'])
        await a.run(TASK)
        self.assertEqual(a.last_answer,'4')
        self.assertEqual(len(self.bodies),2)
        self.assertEqual([p.name for p in sorted((self.root / 'product').glob('*.txt'))],
                         ['first.txt','fourth.txt','second.txt','third.txt'])
