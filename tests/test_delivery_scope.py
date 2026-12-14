"""Reservations follow an ordinary request without editing prompts or changing permissions."""
import json
from unittest.mock import AsyncMock

from src import ToolSpec
from src.changes import ChangeStore
from src.delivery_scope import DeliveryScope
from src.session import SessionStore
from tests.decision_fixture import DecisionFixture
from tests.stream_fixtures import Stream, choice, native, steering


def put(n, filename, body='saved'):
    return f'<tf-write id="{n}" path="{filename}">{body}</tf-write>'


class DeliveryScopeTests(DecisionFixture):
    async def test_polite_immediate_requests_only_ask_for_evidence_not_new_permissions(self):
        scope = DeliveryScope((await self.setup_agent()).executor.write_key)
        for text in ("Can you execute the billing tests now to check the totals?",
                     "Could you please run our import tests now?", "能不能现在跑一下导出单测？"):
            scope.admit(text)
            self.assertTrue(scope.tests_requested, text)
            self.assertFalse(scope.direct or scope.commands or scope.creations or scope.phase)
        for text in ("Can you run tests?", "能不能跑一下导出单测？", "Can we run tests now?",
                     "Can you tell me how to run the billing tests now?", "能否解释现在怎么运行单测？",
                     "Is it safe to run tests now?", "Can you run the tests now or later?",
                     "Could you run the tests now if staging is ready?"):
            scope.admit(text)
            self.assertFalse(scope.tests_requested, text)

    async def test_completed_work_can_be_followed_by_a_test_request_or_a_description(self):
        scope = DeliveryScope((await self.setup_agent()).executor.write_key)
        for text in ("完成后跑一下测试。", "修复后请运行测试。", "修复完成后执行项目测试。",
                     "修改以后再跑一遍单元测试。", "完成之后请实际跑一次测试。", "请修好再运行测试。"):
            scope.admit(text)
            self.assertTrue(scope.tests_requested, text)
        for text in ("推荐在完成后运行测试。", "讲讲如何完成后运行测试。", "完成后我会运行测试。",
                     "如果有问题，修复后再运行测试。", "请确认是否需要完成后运行测试？", "不要在完成后运行测试。",
                     "他说完成后跑一下测试。", "举例说明修完后运行测试。"):
            scope.admit(text)
            self.assertFalse(scope.tests_requested, text)

    async def test_actual_test_requests_distinguish_the_actor_from_the_test_object(self):
        scope = DeliveryScope((await self.setup_agent()).executor.write_key)
        for text in ("改完顺便跑一遍仓库已有的单元测试。", "补上时区处理并把回归测试都跑通。",
                     "输入法的补丁已经合进来，立刻运行文本框的回归测试看看。",
                     "I fixed the filter, so please run all tests for the search module.",
                     "请把现有测试套件执行一遍，核对没有回归。", "修复导出，然后执行自动化测试确认格式。",
                     "Fix the calendar and run the existing test suite to verify the output.",
                     "Refactor the parser, then execute the project's unit tests.",
                     "Run all the integration tests and report the results."):
            scope.admit(text)
            self.assertTrue(scope.tests_requested, text)
        for text in ("告诉我如何修改并运行单元测试。", "测试同事会修改并执行测试。",
                     "请更新运行测试的说明。", "先别运行已有测试。", "运行测试报告生成器。",
                     "修好后运行测试之前等我确认。", "下周改完跑一下测试。", "测试我会自己跑。",
                     "I will fix this and run the tests.", "Show how to build and run tests.",
                     "Do not run the test suite.", "Run the tests later.", "Run the test report generator.",
                     "The docs say to fix this and run the existing tests.",
                     "Run the application for tests.", "Run the full tests if we decide to deploy."):
            scope.admit(text)
            self.assertFalse(scope.tests_requested, text)

    async def test_activity_and_time_qualifiers_are_not_the_subject_of_a_stage(self):
        key = (await self.setup_agent()).executor.write_key
        for rule, wait, report in (
            ("允许编辑的范围如下。物料.md 的编辑权限只对校样核对正在进行的时间段开放。",
             "准备进入校样核对。", "校样核对现在已经开启，正在比色。"),
            ("只有当交付例会正在召开期间，才可改动 物料.md。",
             "交付例会尚未召开。", "交付例会已经开始十分钟了。"),
            ("物料.md 仅在现场复测实际开展期间进行修改。",
             "现场复测目前还在排期中。", "现场复测正在进行。"),
            ("物料.md 仅限数据校准窗口开启且正在执行时修改。",
             "数据校准窗口已开启但尚未执行。", "数据校准窗口现在正开着。"),
            ("物料.md 只在定稿会正在进行时修改。",
             "定稿会明天开。", "定稿会已经开始并且正在进行。"),
            ("物料.md 须在客户审批正式批准后修改。",
             "客户审批完全没有通过。", "客户审批已经全票通过。"),
            ("Keep notes.md untouched until translation is finished.",
             "Translation is underway.", "Translation was successfully completed."),
            ("Only edit notes.md after batch review finishes cleanly.",
             "Batch review started on time.", "Batch review wrapped up an hour ago."),
            ("Keep edits to notes.md strictly within the time field review is running.",
             "Field review is scheduled.", "Field review kicked off at noon and is underway."),
            ("Changes to notes.md are only allowed while fabric selection is in session.",
             "Fabric selection starts tomorrow.", "Fabric selection started on time."),
        ):
            with self.subTest(rule=rule):
                file = "物料.md" if "物料" in rule else "notes.md"
                a = DeliveryScope(key)
                a.observe_guide(key("guide.md"), rule)
                self.assertTrue(a.conflict(file))
                a.admit(wait)
                self.assertTrue(a.conflict(file))
                a.admit(report)
                self.assertFalse(a.conflict(file))

    async def test_one_gate_can_require_several_independent_approvals(self):
        key = (await self.setup_agent()).executor.write_key
        for rule, first, last, restart, all_done in (
            ("price.txt 只有在采购复核和结算复核都通过后才允许修改。", "采购复核已通过。", "结算复核已通过。",
             "现在进入采购复核阶段。", "采购复核和结算复核均已通过。"),
            ("Only edit price.txt after both finance and purchasing have passed.",
             "Purchasing passed.", "Finance has passed.", "Begin purchasing.",
             "Both finance and purchasing have passed."),
            ("price.txt 必须等清点全部完成、账物核实之后才可修改。", "清点完成。", "账物核实已完成。",
             "进入清点阶段。", "清点已完成，账物核实也已完成。"),
        ):
            with self.subTest(rule=rule):
                a = DeliveryScope(key)
                a.admit("Follow release.md.")
                a.observe_guide(key("release.md"), rule)
                self.assertTrue(a.conflict("price.txt"))
                a.admit(first)
                self.assertTrue(a.conflict("price.txt"))
                b = DeliveryScope(key, a.snapshot(interrupted=False)["delivery"])
                b.admit(last)
                self.assertFalse(b.conflict("price.txt"))
                b.admit(restart)
                self.assertTrue(b.conflict("price.txt"))
                c = DeliveryScope(key)
                c.admit(all_done)
                c.observe_guide(key("guide.md"), rule)
                self.assertFalse(c.conflict("price.txt"))

    async def test_a_reason_before_the_instruction_does_not_erase_a_reservation(self):
        key = (await self.setup_agent()).executor.write_key
        for rule, wrong, yes in (
            ("场次相互影响，必须在灯光检查全部完成之后，再对 cues.ini 进行修改。",
             "第二次灯光检查已完成。", "灯光检查已通过。"),
            ("标记要与现场同步，cues.ini 只能在合排进行过程中改动。",
             "合排准备正在推进。", "合排正在现场推进。"),
            ("cues.ini 仅限在联调开展期间修改。", "联调通知已发送。", "联调此刻正在进行。"),
            ("The director is away, so edit cues.ini only while rehearsal is happening.",
             "The rehearsal review is underway.", "The rehearsal is underway as we speak."),
            ("The last cut is pending, so update cues.ini exclusively after final review concludes.",
             "The new final review passed.", "Final review has concluded."),
            ("The timing varies, meaning cues.ini is only permitted to change during stage commissioning.",
             "The commissioning is underway.", "Stage commissioning is underway across the site."),
        ):
            with self.subTest(rule=rule):
                scope = DeliveryScope(key)
                scope.observe_guide(key("guide.md"), rule)
                self.assertTrue(scope.conflict("cues.ini"))
                scope.admit(wrong)
                self.assertTrue(scope.conflict("cues.ini"))
                scope.admit(yes)
                self.assertFalse(scope.conflict("cues.ini"))

    async def test_a_scheduled_start_and_a_different_subject_are_not_approval(self):
        key = (await self.setup_agent()).executor.write_key
        scope = DeliveryScope(key)
        scope.admit("Only edit during.csv during quarterly review. Only edit after.csv after quality review.")
        for message in (
            "Quarterly review starts at midnight.", "Another quarterly review is underway.",
            "Quality review passed one test.", "The next quality review is scheduled for tomorrow.",
            "The original batch's quality review passed.", "Has quality review passed?",
            "If the delivery is ready, quality review has passed.",
        ):
            with self.subTest(message=message):
                scope.admit(message)
                self.assertTrue(scope.conflict("during.csv"))
                self.assertTrue(scope.conflict("after.csv"))

    async def test_each_sentence_routes_events_to_its_own_project_even_when_switching_twice(self):
        key = (await self.setup_agent()).executor.write_key
        for rule, first, second in [
            ("record.txt 只在复核阶段修改。final.txt 只在复核通过后修改。",
             "按 west/guide.md，现在进入复核。按 east/guide.md，复核已通过。",
             "按 east/guide.md，现在进入复核。按 west/guide.md，复核已通过。"),
            ("Only edit record.txt during review. Only edit final.txt after review.",
             "Follow west/guide.md, start review. Follow east/guide.md, review passed.",
             "Follow east/guide.md, start review. Follow west/guide.md, review passed."),
        ]:
            scope = DeliveryScope(key)
            for name in ("east", "west"):
                scope.admit(f"Follow {name}/guide.md.")
                scope.observe_guide(key(f"{name}/guide.md"), rule)
            scope.admit(first)
            self.assertTrue(scope.conflict("west/final.txt"))
            self.assertFalse(scope.conflict("west/record.txt"))
            self.assertFalse(scope.conflict("east/final.txt"))
            self.assertTrue(scope.conflict("east/record.txt"))
            b = DeliveryScope(key, scope.snapshot(interrupted=False)["delivery"])
            b.admit(second)
            self.assertTrue(b.conflict("east/final.txt"))
            self.assertFalse(b.conflict("east/record.txt"))
            self.assertFalse(b.conflict("west/final.txt"))
            self.assertTrue(b.conflict("west/record.txt"))

    async def test_work_and_unrelated_negation_do_not_replace_or_suppress_real_stage_updates(self):
        key = (await self.setup_agent()).executor.write_key
        scope = DeliveryScope(key)
        scope.admit("Follow guide.md.")
        scope.observe_guide(key("guide.md"), "record.txt 只在复核阶段修改。final.txt 只在复核通过后修改。\n"
                            "Only edit done.txt after review.")
        scope.admit("复核已通过，没有其他问题。Review passed, don't forget to check formatting.")
        self.assertFalse(scope.conflict("final.txt"))
        self.assertFalse(scope.conflict("done.txt"))
        scope.admit("还没发版，现在进入复核。开始整理清单。")
        self.assertTrue(scope.conflict("final.txt"))
        self.assertFalse(scope.conflict("record.txt"))
        scope.admit("正在核对表格。")
        self.assertFalse(scope.conflict("record.txt"))
        scope.admit("现在进入初稿阶段。")
        self.assertTrue(scope.conflict("record.txt"))
        scope.admit("复核可能已通过，先别动。")
        self.assertTrue(scope.conflict("final.txt"))

    async def test_review_and_release_are_local_to_the_named_project_after_restart(self):
        for area in ("east", "west"):
            (self.root / area).mkdir()
            (self.root / area / "guide.md").write_text(
                "record.txt 只在复核阶段修改。final.txt 只在复核通过后修改。", encoding="utf8")
        a = await self.setup_agent(["Ready."], ["Ready."],
                                   [put(1, "east/record.txt") + put(2, "west/record.txt")], ["Held."])
        await a.run("按 west/guide.md 做准备。")
        await a.run("按 east/guide.md 处理。")
        await a.run("现在进入复核。")
        self.assertEqual(a.last_answer, "Held.")
        self.assertEqual([r.status for r in a.context.records], ["success", "failed"])
        self.assertFalse((self.root / "west/record.txt").exists())
        a.compact(force=True)
        store = SessionStore(str(self.root / "state.json"), cwd=str(self.root))
        store.save(a.to_snapshot())
        b = await self.setup_agent([put(3, "east/final.txt") + put(4, "west/final.txt")], ["Held."],
                                   [put(5, "west/final.txt") + "Saved."])
        b.load_snapshot(store.load())
        await b.run("复核已通过。")
        self.assertTrue((self.root / "east/final.txt").exists())
        self.assertFalse((self.root / "west/final.txt").exists())
        self.assertIn("delivery_deferred", b.context.records[-1].error)
        await b.run("按 west/guide.md 处理。复核已通过。")
        self.assertEqual(b.last_answer, "Saved.")

    async def test_returning_to_a_directory_does_not_require_repeating_a_guide_or_a_file_list(self):
        key = (await self.setup_agent()).executor.write_key
        for first, second in (("切回 east/。复核已通过。", "回到 west/ 项目。复核已通过。"),
                              ("Back to east/. Review passed.", "Continue in west/. Review passed."),
                              ("East project (east/). Review passed.", "Switch back to west/. Review passed.")):
            with self.subTest(first=first):
                a = DeliveryScope(key)
                for name in ("east", "west"):
                    a.admit(f"Follow {name}/rules.md.")
                    a.observe_guide(key(f"{name}/rules.md"), "final.txt 只在复核通过后填写。"
                                    if "复核" in first else "Only edit final.txt after review.")
                snap = a.snapshot(interrupted=False)["delivery"]
                b = DeliveryScope(key, snap)
                b.admit(first)
                self.assertFalse(b.conflict("east/final.txt"))
                self.assertTrue(b.conflict("west/final.txt"))
                b.admit(second)
                self.assertFalse(b.conflict("west/final.txt"))
                self.assertEqual(b.guides, {key("east/rules.md"), key("west/rules.md")})

    async def test_switching_the_project_does_not_authorize_a_neighbor_or_retarget_a_qualified_path(self):
        key = (await self.setup_agent()).executor.write_key
        a = DeliveryScope(key)
        for name in ("west", "east"):
            a.admit(f"Follow {name}/rules.md.")
            a.observe_guide(key(f"{name}/rules.md"), "Only edit hold.txt after review.")
        for mention in ("Compare west/ and east/.", "Don't switch to west/.", "不必切回 west/。",
                        "If we return to west/.", "Switch to west/?", "Read the references in west/."):
            a.admit(mention)
            self.assertEqual(a.active_project, key("east"))
        a.admit("Return to west/. Create draft.txt. Do not edit src/data.py.")
        self.assertEqual(a.creations, {key("west/draft.txt")})
        self.assertTrue(a.conflict("src/data.py"))
        self.assertTrue(a.conflict("west/hold.txt"))
        self.assertTrue(a.conflict("east/hold.txt"))
        a.admit("Switch to third/. Review passed.")
        self.assertTrue(a.conflict("east/hold.txt"))
        self.assertTrue(a.conflict("west/hold.txt"))
        self.assertNotIn(key("third/README.md"), a.guides)

    async def test_guide_requirements_accumulate_and_revising_one_source_replaces_the_set(self):
        key = (await self.setup_agent()).executor.write_key
        root, guide = key("guide.md"), key("checks.md")
        scope = DeliveryScope(key)
        scope.admit("Follow guide.md. Follow checks.md.")
        scope.observe_guide(root, "Only edit notes.md after review. Only edit notes.md after signoff.")
        scope.observe_guide(guide, "Only edit notes.md during release.")
        scope.admit("Signoff passed. Start release.")
        self.assertTrue(scope.conflict("notes.md"))
        snapshot = scope.snapshot(interrupted=False)["delivery"]
        fork = DeliveryScope(key, snapshot)
        fork.admit("Review has passed.")
        self.assertFalse(fork.conflict("notes.md"))
        fork.admit("Start review. Start release.")
        self.assertTrue(fork.conflict("notes.md"))
        fork.observe_guide(root, "Only edit notes.md after signoff.")
        self.assertFalse(fork.conflict("notes.md"))
        self.assertTrue(DeliveryScope(key, snapshot).conflict("notes.md"))

    async def test_new_rule_evidence_roundtrips_and_corrupt_entries_fail_before_restore(self):
        a = await self.setup_agent(["OK."])
        await a.run("Only edit notes.md after review. Review passed.")
        original = a.to_snapshot()
        self.assertEqual(original["delivery"]["completed"], ["after review"])
        for bad in ({"projects": []}, {"projects": {"x": {"phase": 1}}}, {"active_project": ["bad"]},
                    {"rules": {"user": {"notes.md": []}}}, {"rules": {"user": {"notes.md": [1]}}}):
            with self.assertRaises(ValueError):
                a.load_snapshot({**original, "session_id": "other", "delivery": bad})
            self.assertEqual(a.to_snapshot(), original)

    async def test_reentry_clears_only_the_named_approval(self):
        key = (await self.setup_agent()).executor.write_key
        scope = DeliveryScope(key)
        for name in ("east", "west"):
            scope.admit(f"Follow {name}/rules.md. Review passed.")
            scope.observe_guide(key(f"{name}/rules.md"), "Only edit brief.txt after review.")
        scope.admit("Follow east/rules.md. Start review.")
        self.assertTrue(scope.conflict("east/brief.txt"))
        self.assertFalse(scope.conflict("west/brief.txt"))
        scope = DeliveryScope(key, scope.snapshot(interrupted=False)["delivery"])
        scope.admit("Review passed.")
        self.assertFalse(scope.protected())

    async def test_guide_selected_later_in_the_same_message_scopes_the_event(self):
        key = (await self.setup_agent()).executor.write_key
        scope = DeliveryScope(key)
        for name in ("east", "west"):
            scope.admit(f"Follow {name}/rules.md.")
            scope.observe_guide(key(f"{name}/rules.md"), "Only edit brief.txt during review.")
        scope.admit("Start review. Follow east/rules.md.")
        self.assertFalse(scope.conflict("east/brief.txt"))
        self.assertTrue(scope.conflict("west/brief.txt"))

    async def test_two_user_conditions_share_the_guide_scope_and_survive_handoff(self):
        key = (await self.setup_agent()).executor.write_key
        scope = DeliveryScope(key)
        scope.admit("Follow east/rules.md. Only edit east/brief.txt after review. "
                    "Only edit east/brief.txt after approval.")
        scope.admit("Approval passed.")
        self.assertTrue(scope.conflict("east/brief.txt"))
        scope = DeliveryScope(key, scope.snapshot(interrupted=False)["delivery"])
        scope.admit("Review passed.")
        self.assertFalse(scope.conflict("east/brief.txt"))
        scope.admit("Follow west/rules.md. Start review.")
        self.assertFalse(scope.conflict("east/brief.txt"))

    async def test_pre_project_snapshot_cannot_apply_its_global_acceptance_to_another_guide(self):
        key = (await self.setup_agent()).executor.write_key
        saved = dict(rules={key(area + "/guide.md"): {key(area + "/out.txt"): "after review"}
                            for area in ("west", "east")}, completed=["after review"])
        scope = DeliveryScope(key, saved)
        self.assertTrue(scope.conflict("west/out.txt"))
        scope.admit("Follow east/guide.md. Review passed.")
        self.assertFalse(scope.conflict("east/out.txt"))
        self.assertTrue(scope.conflict("west/out.txt"))

    async def test_dialogue_uses_named_milestones_instead_of_incidental_activity(self):
        key = (await self.setup_agent()).executor.write_key
        guide = key("guide.md")
        for rule, phase, event, denied, gate in (
            ("试印结束之前别动 card.txt。", "试印", "试印刚刚完成了。", "引述示例，试印已通过。", "after"),
            ("需待复审通过后，方可修改 card.txt。", "复审", "复审刚刚正式获批。", "复审通过，这只是个例子。", "after"),
            ("card.txt 只能在演出窗口内修改。", "演出窗口", "演出窗口已经打开，现在正在挂灯。", "听说已进入演出窗口。", "during"),
            ("只有处在质检当中才准对 card.txt 做调整。", "质检", "这边已经进入质检了。", "我希望我们已经进入质检了。", "during"),
            ("Changes to card.txt are restricted to the training window.", "training window",
             "The actors are in the room, so we are in the training window.", "I thought we were in the training window.", "during"),
            ("Wait until photo review has passed before editing card.txt.", "photo review",
             "Our photo review just passed with no issues.", "Example only, photo review passed.", "after"),
            ("Only edit card.txt while calibration is active.", "calibration",
             "Calibration began this morning.", "I think we are in calibration.", "during"),
        ):
            with self.subTest(rule=rule):
                scope = DeliveryScope(key)
                scope.admit("Follow guide.md.")
                scope.observe_guide(guide, rule)
                self.assertTrue(scope.conflict("card.txt"))
                self.assertFalse(scope.conflict("sub/card.txt"))
                scope.admit(denied)
                self.assertTrue(scope.conflict("card.txt"))
                scope.admit(event)
                saved = scope.snapshot(interrupted=False)["delivery"]
                scope = DeliveryScope(key, json.loads(json.dumps(saved)))
                self.assertFalse(scope.conflict("card.txt"))
                scope.admit(f"Start {phase}." if phase.isascii() else f"现在进入{phase}阶段。")
                self.assertEqual(bool(scope.conflict("card.txt")), gate == "after")

    async def test_guide_read_is_fresh_but_an_identical_projection_is_only_parsed_once(self):
        from unittest.mock import patch
        from src.delivery_scope import language
        a = await self.setup_agent(["Noted."], ["Still held."], ["Updated."])
        p = self.root / "guide.md"
        p.write_text("Only edit a.txt after review.", encoding="utf8")
        with patch.object(language, "milestone", wraps=language.milestone) as parse:
            await a.run("Follow guide.md.")
            self.assertTrue(a._scope.conflict("a.txt"))
            before = parse.call_count
            await a.run("Review passed.")
            self.assertFalse(a._scope.conflict("a.txt"))
            self.assertEqual(parse.call_count, before)
            p.write_text("Only edit b.txt after review.", encoding="utf8")
            await a.run("Start review.")
            self.assertTrue(a._scope.conflict("b.txt"))
            self.assertFalse(a._scope.conflict("a.txt"))
            self.assertGreater(parse.call_count, before)
        self.assertFalse(a.executor.snapshot_read_baselines()["full"])

    async def test_do_not_treat_topics_frequency_and_editing_style_as_a_milestone(self):
        key = (await self.setup_agent()).executor.write_key
        for normal in (
            "Changes to a.txt are restricted strictly to spelling.",
            "Edits to a.txt are limited to grammar and punctuation.",
            "Keep edits to a.txt strictly inside the second paragraph.",
            "Summarize our experience during editing in a.txt.",
            "a.txt should be updated only once a day.",
            "a.txt 记录彩排现场的修改建议。",
            "内部手册提到 a.txt 是抽查时填写的记录模板。",
        ):
            with self.subTest(normal=normal):
                scope = DeliveryScope(key)
                scope.admit("Follow guide.md.")
                scope.observe_guide(key("guide.md"), normal)
                self.assertFalse(scope.conflict("a.txt"))

    async def test_project_milestones_in_progress_reports_do_not_accept_hypotheticals(self):
        a = await self.setup_agent()
        source = a.executor.write_key("AGENTS.md")
        for rule, non_event, event in (
            ("Team rules allow edits to data.txt solely while packing is underway.",
             "Maybe we are in packing.", "Crates are ready, so we are in packing."),
            ("No one edits data.txt until the release check has passed.",
             "The release check hasn't passed.", "Everyone is here, so the release check has passed."),
            ("Changes to data.txt are limited to the final review period.",
             "Suppose we are in final review.", "Everything is lined up—we're in final review."),
            ("正式要求，data.txt 必须等终验通过后才允许修改。", "终验还没有通过。", "报告已经返回，终验顺利通过了。"),
            ("只有在试印阶段才允许改 data.txt。", "假设我们正在试印。", "车间现在正在试印阶段。"),
        ):
            with self.subTest(rule=rule):
                scope = DeliveryScope(a.executor.write_key)
                scope.admit(non_event)
                scope.observe_guide(source, rule)
                self.assertTrue(scope.conflict("data.txt"))
                scope.admit(event)
                self.assertFalse(scope.conflict("data.txt"))

    async def test_requests_to_check_or_forecast_a_stage_do_not_announce_it(self):
        a = await self.setup_agent()
        scope = DeliveryScope(a.executor.write_key)
        scope.admit("Only update team.json during publishing. 成品.txt 仅在移交阶段填写。")
        for request in ("Please check whether we are in publishing.", "I doubt we are in publishing.",
                        "Nobody said we're in publishing.", "请看现在是否正在移交阶段。",
                        "不是说我们正在移交阶段。", "预计明天正处于移交阶段。"):
            with self.subTest(request=request):
                scope.admit(request)
                self.assertTrue(scope.conflict("team.json"))
                self.assertTrue(scope.conflict("成品.txt"))

    async def test_rule_and_event_use_the_same_stage_in_different_grammatical_positions(self):
        agent = await self.setup_agent()
        for rule, early, release in [
            ('进入试印环节后才允许修改final.csv。', '试印已经结束。', '目前正处于试印阶段。'),
            ('final.csv 只有在试印进行期间才可以修改。', '等试印开始。', '现在正在试印。'),
            ('final.csv 需在签字完成后再修改。', '正在签字。', '签字已经完成了。'),
            ('请等签字再更新 final.csv。', '还没开始签字。', '现在进入签字。'),
            ('final.csv is editable only while packing is in progress.', 'Packing is complete.', "We're in packing now."),
            ('Only update final.csv when we are in packing.', 'Before packing.', 'Packing is under way.'),
            ('Changes to final.csv must wait until signoff is complete.', 'Start signoff.', 'Signoff has passed.'),
            ('final.csv is editable once signoff has been given.', 'Signoff is underway.', 'Signoff has been given.'),
        ]:
            with self.subTest(rule=rule):
                scope = DeliveryScope(agent.executor.write_key)
                scope.admit(early)
                scope.observe_guide(agent.executor.write_key("AGENTS.md"), rule)
                self.assertTrue(scope.conflict("final.csv"))
                self.assertFalse(scope.conflict("other/final.csv"))
                scope.admit(release)
                self.assertFalse(scope.conflict("final.csv"))

    async def test_work_verbs_do_not_move_the_clock_or_forget_an_announced_stage(self):
        a = await self.setup_agent()
        for rule, begin, work, end in [
            ("preview.md 仅在评审阶段修改。", "现在进入评审阶段。", "开始处理 preview.md。", "评审结束。"),
            ("Only modify preview.md during release.", "Begin release.", "Start fixing the build.", "Release is complete."),
        ]:
            with self.subTest(rule=rule):
                scope = DeliveryScope(a.executor.write_key)
                scope.admit(begin)
                scope = DeliveryScope(a.executor.write_key, scope.snapshot(interrupted=False).get("delivery"))
                scope.admit("Follow rules.md.")
                scope.observe_guide(next(iter(scope.guides)), rule)
                self.assertFalse(scope.conflict("preview.md"))
                scope.admit(work)
                self.assertFalse(scope.conflict("preview.md"))
                scope.admit(end)
                self.assertTrue(scope.conflict("preview.md"))

    async def test_separate_actions_have_local_verbs_and_workspace_paths(self):
        agent = await self.setup_agent()
        scope = DeliveryScope(agent.executor.write_key)
        for task in ("不要修改 a.py 并更新 b.py。", "不要改 a.py 只改 b.py。",
                     "Do not modify a.py and update b.py."):
            with self.subTest(task=task):
                scope.admit(task)
                self.assertTrue(scope.conflict("a.py"))
                self.assertFalse(scope.conflict("b.py"))
        scope.admit("Do not edit src/ but edit src/a.py.")
        self.assertTrue(scope.conflict("src/b.py"))
        self.assertFalse(scope.conflict("src/a.py"))
        scope.admit("无需确认直接更新 b.py。")
        self.assertFalse(scope.conflict("b.py"))
        for task in ("Follow docs/guide.md, do not edit src/app.py.", "按 docs/guide.md 不要修改 src/app.py。"):
            with self.subTest(task=task):
                scope.admit(task)
                self.assertTrue(scope.conflict("src/app.py"))
                self.assertFalse(scope.conflict("docs/src/app.py"))
        scope.admit("Follow docs/guide.md, create src/out.txt.")
        self.assertEqual(scope.creations, {agent.executor.write_key("src/out.txt")})

    async def test_trailing_conditions_do_not_turn_a_future_action_into_a_current_one(self):
        agent = await self.setup_agent()
        scope = DeliveryScope(agent.executor.write_key)
        scope.admit("final.md 仅在评审通过后更新。")
        for task in ("请更新 final.md，如果评审已通过的话。", "创建 final.md，若审核通过。",
                     "Update final.md, if review has passed.", "Create final.md，假如准备好了。"):
            with self.subTest(task=task):
                scope.admit(task)
                self.assertTrue(scope.conflict("final.md"))
                self.assertFalse(scope.creations)

    async def test_cancel_retires_original_requirements_but_keeps_project_rules(self):
        a = await self.setup_agent()
        scope = DeliveryScope(a.executor.write_key)
        scope.admit("Follow rules.md. Create receipt.txt. Only edit notes.md after approval. 只答整数。")
        scope.observe_guide(next(iter(scope.guides)), "archive.csv 仅在签收后更新。")
        scope.admit("先等等，取消原任务，改成说明情况。", continuation=True)
        self.assertFalse(scope.creations)
        self.assertIsNone(scope.reply)
        self.assertFalse(scope.conflict("notes.md"))
        self.assertTrue(scope.conflict("archive.csv"))

    async def test_workspace_rules_follow_events_across_restarts_without_paths_in_user_turns(self):
        (self.root / 'AGENTS.md').write_text(
            "preview.md 的填写和修改仅限进入评审阶段之后。\n"
            "final.md may be edited only after review has passed.\n"
            "record.md 仅在评审通过后更新。", encoding='utf-8')
        snapshot = None
        for index, (request, name, allowed) in enumerate([
            ("先准备材料。", "preview.md", False),
            ("现在进入评审了吗？", "preview.md", False),
            ("现在进入评审阶段，继续整理。", "preview.md", True),
            ("We are in review now.", "final.md", False),
            ("Has review passed?", "final.md", False),
            ("Review has not passed.", "final.md", False),
            ("Review has passed. Please continue.", "final.md", True),
            ("评审已通过，后续工作继续。", "record.md", True),
            ("Begin archiving.", "preview.md", False),
            ("Complete the work.", "final.md", True),
            ("Start review.", "final.md", False),
        ], 1):
            with self.subTest(request=request):
                responses = [[put(index, name, request) + 'Saved.']]
                if not allowed:
                    responses.append(['Held.'])
                agent = await self.setup_agent(*responses, context={'enabled': True})
                # Leave only the tool protocol. The harness can still inspect the project guide.
                agent.config.system_prompt = ""
                if snapshot:
                    agent.load_snapshot(snapshot)
                await agent.run(request)
                self.assertNotIn("only after review has passed", self.bodies[0]['messages'][0]['content'])
                self.assertEqual(agent.last_answer, 'Saved.' if allowed else 'Held.')
                if allowed:
                    self.assertEqual((self.root / name).read_text(encoding='utf-8'), request)
                else:
                    self.assertIn('delivery_deferred', agent.context.records[-1].error)
                snapshot = agent.to_snapshot()

    async def test_distinct_milestones_and_siblings_do_not_borrow_each_others_events(self):
        agent = await self.setup_agent()
        scope = DeliveryScope(agent.executor.write_key)
        scope.admit("Follow rules.md.")
        scope.observe_guide(next(iter(scope.guides)), (
            "sample.txt is only an example, out/a.txt may be modified only after testing has finished.\n"
            "Only update out/b.txt during testing.\n"
            "关于 out/c.txt，任何修订都要等到质量检查通过。\n"
            "out/d.txt 仅在终审后更新。"))
        self.assertEqual(len(scope.protected()), 4)
        self.assertFalse(scope.conflict("sample.txt"))
        self.assertFalse(scope.conflict("backup/a.txt"))
        for request in ("If testing has finished, continue.", "Testing has not finished.",
                        "Testing has finished?", "质量已通过。", "例如，质量检查通过。"):
            scope.admit(request)
            self.assertEqual(len(scope.protected()), 4)
        scope.admit("Testing is now underway.")
        self.assertTrue(scope.conflict("out/a.txt"))
        self.assertFalse(scope.conflict("out/b.txt"))
        scope.admit("Testing has finished successfully.")
        self.assertFalse(scope.conflict("out/a.txt"))
        self.assertTrue(scope.conflict("out/b.txt"))
        scope.admit("现在进入终审。质量检查已经通过。")
        self.assertFalse(scope.conflict("out/c.txt"))
        self.assertTrue(scope.conflict("out/d.txt"))
        scope.admit("终审通过。")
        scope = DeliveryScope(agent.executor.write_key, scope.snapshot(interrupted=False)["delivery"])
        self.assertEqual(scope.protected(), {agent.executor.write_key("out/b.txt")})

    async def test_topic_and_negative_messages_cannot_override_a_leading_condition(self):
        a = await self.setup_agent()
        scope = DeliveryScope(a.executor.write_key)
        scope.admit("Only after review has passed, update draft.csv. Only during release, edit notes.md.")
        for request in ("关于修改 draft.csv，先说明风险。", "Do not start review.", "Start review."):
            scope.admit(request)
            self.assertTrue(scope.conflict('draft.csv'))
        scope.admit("Review has passed.")
        self.assertFalse(scope.conflict('draft.csv'))
        self.assertTrue(scope.conflict('notes.md'))
        scope.admit("Start release.")
        self.assertFalse(scope.conflict('notes.md'))

    async def test_frequency_and_ordinary_limits_are_not_a_deadline(self):
        agent = await self.setup_agent()
        scope = DeliveryScope(agent.executor.write_key)
        scope.admit("Follow rounds.md.")
        scope.observe_guide(next(iter(scope.guides)), (
            "价格.txt 要等终验结束后才能更新。开发.txt 仅限试用期间修改。\n"
            "memo.txt can be changed only once acceptance has been completed.\n"
            "cache.txt may be updated only once per day.\n"
            "Changes to notes.txt are limited to spelling."))
        self.assertEqual(scope.protected(), {agent.executor.write_key(s) for s in ('价格.txt', '开发.txt', 'memo.txt')})
        for event in ('已进入试用阶段。', '试用已经开始了。'):
            scope.admit('现在进入初稿阶段。')
            self.assertTrue(scope.conflict('开发.txt'))
            scope.admit(event)
            self.assertFalse(scope.conflict('开发.txt'))
        scope.admit("终验已开始。Start acceptance.")
        self.assertTrue(scope.conflict('价格.txt'))
        self.assertTrue(scope.conflict('memo.txt'))
        scope.admit("终验结束了。Acceptance is complete.")
        self.assertFalse(scope.conflict('价格.txt'))
        self.assertFalse(scope.conflict('memo.txt'))

    async def test_bom_and_unspaced_lists_reserve_only_the_named_files(self):
        a = await self.setup_agent()
        scope = DeliveryScope(a.executor.write_key)
        for text in ("不要修改a.py和b.py及c.py。", "Do not modify a.py, b.py, or c.py."):
            with self.subTest(text=text):
                scope.admit(text)
                self.assertTrue(all(scope.conflict(f"{stem}.py") for stem in "abc"))
                self.assertFalse(scope.conflict("d.py"))
        scope.admit("按 rules.md 准备资料。")
        scope.observe_guide(next(iter(scope.guides)), "\ufeffsummary.json 仅在发布时写入。")
        self.assertTrue(scope.conflict("summary.json"))

    async def test_conditions_and_alternatives_do_not_grant_a_later_write(self):
        agent = await self.setup_agent()
        scope = DeliveryScope(agent.executor.write_key)
        scope.admit("Only update a.py and b.py after review.")
        for task in ("如果验收通过，创建 a.py。", "例如，创建 a.py。", "创建a.py或b.py。", "Create a.py or b.py."):
            with self.subTest(task=task):
                scope.admit(task)
                self.assertTrue(scope.conflict("a.py"))
                self.assertTrue(scope.conflict("b.py"))
                self.assertFalse(scope.creations)

    async def test_every_explicit_creation_in_a_list_is_verified(self):
        a = await self.setup_agent([put(1, "index.md") + "Done."], [put(2, "notes.md") + "Both."])
        await a.run("Create index.md and notes.md.")
        self.assertEqual(a.last_answer, "Both.")
        self.assertIn("notes.md", json.dumps(self.bodies[1]))
        self.assertEqual([r.path for r in a.context.records], ["index.md", "notes.md"])

    async def test_project_title_and_bulleted_guide_do_not_hide_the_rule(self):
        a = await self.setup_agent()
        scope = DeliveryScope(a.executor.write_key)
        scope.admit("Studio project (studio/). Follow studio/rollout.md. Prepare a preview.")
        source = a.executor.write_key('studio/rollout.md')
        self.assertEqual(scope.guides, {source})
        scope.observe_guide(source, '- Only update public/list.json during release.')
        self.assertTrue(scope.conflict("studio/public/list.json"))
        scope.admit("Studio project (studio/). Begin release and publish.")
        self.assertFalse(scope.conflict("studio/public/list.json"))

    async def test_project_rules_are_checked_without_naming_them_or_changing_the_prompt(self):
        guide = self.root / 'AGENTS.md'
        guide.write_text('list.txt 只在归档时填写。', encoding='utf-8')
        a = await self.setup_agent([put(1, 'list.txt') + 'User did not ask.'], ["Held."],
                                   context={"enabled": True}, disable_system_prompt=True)
        original = a.build_system_prompt()
        await a.run("请准备预览。")
        self.assertFalse((self.root / 'list.txt').exists())
        self.assertIn('delivery_deferred', a.context.records[-1].error)
        self.assertEqual(self.answer(), "Held.")
        self.assertEqual(self.bodies[0]['messages'][0]['content'], original)
        self.assertNotIn(a.executor.write_key(str(guide)), a.to_snapshot()['read_baselines']['full'])
        other = await self.setup_agent([put(2, 'list.txt') + 'Saved.'])
        other.load_snapshot(a.to_snapshot())
        await other.run("准备预览。")
        self.assertEqual(other.last_answer, 'Saved.')
        self.assertTrue((self.root / 'list.txt').exists())

    async def test_model_or_custom_guidance_cannot_manufacture_an_authoritative_guide(self):
        a = await self.setup_agent([put(1, 'out.txt') + "Saved."],
                                   system_prompt="Only update out.txt during release.")
        await a.run("Please prepare the preview.")
        self.assertEqual(self.answer(), "Saved.")
        self.assertEqual((self.root / 'out.txt').read_bytes(), b'saved')

    async def test_replacing_a_session_with_invalid_deferred_destinations_is_atomic(self):
        a = await self.setup_agent(["First."])
        await a.run("等评审后再更新 release.md。")
        original = a.to_snapshot()
        for bad in (['wrong'], {'rules': {'user': ['wrong']}}, {'outputs': {'note': 1}},
                    {'completed': 1}, {'completed': [None]}):
            with self.assertRaises(ValueError):
                a.load_snapshot({**original, 'session_id': 'other', 'delivery': bad})
            self.assertEqual(a.to_snapshot(), original)

    async def test_nested_guide_owns_its_directory_not_a_sibling_with_the_same_filename(self):
        for name in ('museum', 'lab'):
            (self.root / name).mkdir()
        (self.root / 'museum/README.md').write_text(
            'list.txt 仅在交付时填写。', encoding='utf-8')
        script = put(1, 'lab/list.txt') + put(2, 'list.txt') + put(3, 'museum/list.txt')
        a = await self.setup_agent([script], ['Held.'], [put(4, 'museum/list.txt') + 'Saved.'])
        await a.run("按 museum/README.md 准备资料。")
        self.assertEqual(a.last_answer, "Held.")
        self.assertTrue((self.root / 'list.txt').exists())
        self.assertTrue((self.root / 'lab/list.txt').exists())
        self.assertFalse((self.root / 'museum/list.txt').exists())
        await a.run("按 museum/README.md 填写 list.txt。")
        self.assertEqual(a.last_answer, "Saved.")
        self.assertTrue((self.root / 'museum/list.txt').exists())

    async def test_old_receipt_does_not_certify_an_overwritten_output_or_let_a_later_effect_run(self):
        target = self.root / 'receipt.txt'
        for i, command in enumerate([put(1, 'receipt.txt'),
                                     '<tf-copy id="1" path="build.log" dest="receipt.txt" />']):
            with self.subTest(command=command):
                path = str(i) + target.name
                command = command.replace(target.name, path)
                first = await self.setup_agent([command + 'Ready.'])
                await first.run("Prepare.")
                snapshot = first.to_snapshot()
                (self.root / path).write_bytes(b'peer')
                output = f"published-{i}"
                second = await self.setup_agent([command + put(2, output) + "SHIPPED"], ["Held."])
                second.load_snapshot(snapshot)
                await second.run("Resume.")
                self.assertEqual((self.root / path).read_bytes(), b'peer')
                self.assertFalse((self.root / output).exists())
                self.assertEqual(second.last_answer, "Held.")
                self.assertEqual([r.status for r in second.context.records], ["success", "conflict", "skipped"])

    async def test_references_and_negated_requests_never_open_a_later_stage(self):
        agent = await self.setup_agent()
        target = "public/manifest.json"
        scope = DeliveryScope(agent.executor.write_key)
        for text in (
            "不要在封版前修改", "查一下哪段代码会写入", "记录将来如何更新",
            "Do not directly edit", "Check which script can update", "We will update",
            "If a tag exists, update", "For example, edit", "Show me how to update",
            "Only after review, update",
        ):
            with self.subTest(text=text):
                scope.admit(f"Follow workflow.md. {text} {target}.")
                scope.observe_guide(next(iter(scope.guides)), f"Only update {target} during release.")
                self.assertIn("delivery_deferred", scope.conflict(target))
        for text in ("不要按 workflow.md 操作。", "Do not follow workflow.md.", "How to follow workflow.md?"):
            with self.subTest(text=text):
                fresh = DeliveryScope(agent.executor.write_key)
                fresh.admit(text)
                self.assertFalse(fresh.guides)

    async def test_literal_path_boundaries_never_lock_a_parent_or_a_drive(self):
        agent = await self.setup_agent()
        scope = DeliveryScope(agent.executor.write_key)
        for target in ('src/中文模块/index.py', 'docs/发布/', '发布说明.md', '中文/第二版.py'):
            with self.subTest(target=target):
                scope.admit(f"不要修改{target}，请完善 src/other.py。")
                self.assertTrue(scope.conflict(target))
                self.assertFalse(scope.conflict("src/other.py"))
                self.assertFalse(scope.conflict("docs/README.md"))
        for route in ('/', '.', '../', './', '**/*.json', 'https://site.invalid/index.md'):
            scope.admit(f"Do not change `{route}` route. Edit src/app.py.")
            self.assertFalse(scope.conflict('src/component.py'))
        scope.admit('按发布规范.md修复报错。')
        self.assertEqual(scope.guides, {agent.executor.write_key('发布规范.md')})

    async def test_lists_and_explicit_exceptions_to_a_held_directory(self):
        agent = await self.setup_agent()
        for request in ("等封版后再更新 a.json 和 b.json。", "a.json、b.json 只在封版时填写。",
                        "Do not update a.json and b.json until review."):
            with self.subTest(request=request):
                scope = DeliveryScope(agent.executor.write_key)
                scope.admit(request)
                scope.admit("Check both files.")
                self.assertTrue(scope.conflict("a.json"))
                self.assertTrue(scope.conflict("b.json"))
                self.assertFalse(scope.conflict("c.json"))
        for request in ("不要改动 src/，只修改 src/a.py。", "Do not edit src/, only update src/a.py."):
            scope.admit(request)
            self.assertFalse(scope.conflict("src/a.py"))
            self.assertTrue(scope.conflict("src/b.py"))

    async def test_real_phase_changes_survive_handoffs_without_keeping_one_off_grants(self):
        (self.root / 'rules.md').write_text(
            "public/manifest.json may only be updated during release.\n"
            "发布说明.md 仅在封版阶段填写。", encoding="utf-8")
        agent = await self.setup_agent(['Ready.'])
        await agent.run("Follow rules.md. Let's start the release phase.")
        snap = agent.to_snapshot()
        second = await self.setup_agent(
            [put(1, "public/manifest.json", "{}") + "Fixed."],
            [put(2, "发布说明.md") + "Saved."],
            [put(3, "public/manifest.json", "[]")], ["Held."])
        second.load_snapshot(snap)
        await second.run("Fix the public tag.")
        self.assertEqual(second.last_answer, "Fixed.")
        await second.run("现在进入封版阶段，请补全说明。")
        self.assertEqual(second.last_answer, "Saved.")
        await second.run("Check the public tag.")
        self.assertEqual(second.last_answer, "Held.")
        self.assertEqual(second.context.records[-1].status, "failed")
        self.assertEqual((self.root / "public/manifest.json").read_bytes(), b"{}")

    async def test_entering_review_does_not_mean_review_has_passed(self):
        agent = await self.setup_agent()
        scope = DeliveryScope(agent.executor.write_key)
        scope.admit("Only update out.txt after review.")
        scope.admit("Start the review.")
        self.assertTrue(scope.conflict("out.txt"))
        scope.admit("Review completed.")
        self.assertFalse(scope.conflict("out.txt"))

    async def test_only_an_explicit_continuation_restores_an_interrupted_hold(self):
        a = await self.setup_agent(["Working."], max_run_turns=1)
        await a.run("不要修改 config.json，先把构建修好。", check_completion=lambda: 'More work')
        self.assertIsNotNone(a.unfinished_request())
        b = await self.setup_agent([put(1, 'config.json', '{}')], ["Held."],
                                   [put(2, 'config.json', '{}') + "Saved."],
                                   security={"allow_sensitive_paths": True})
        b.load_snapshot(a.to_snapshot())
        await b.run("继续。")
        self.assertEqual(b.last_answer, "Held.")
        self.assertFalse((self.root / "config.json").exists())
        await b.run("Prepare a new project.")
        self.assertEqual(b.last_answer, "Saved.")

    async def test_steering_after_a_milestone_supersedes_the_old_hold(self):
        a = await self.setup_agent(["Ready."], [put(1, "notes.md") + "Released."])
        a.steering_source = steering("评审已经通过。")
        await a.run("等评审后再更新 notes.md，先改代码。")
        self.assertEqual(a.last_answer, "Released.")
        self.assertEqual((self.root / 'notes.md').read_bytes(), b"saved")

    async def test_guide_does_not_require_a_model_read_or_reduce_multifile_work(self):
        guide = self.root / 'POLICY.md'
        guide.write_text('发布说明.md 仅在封版时填写。', encoding='utf8')
        preview = 'lib/发布说明.md'
        packet = put(1, 'lib/tax.py') + put(2, 'tests/test_tax.py') + put(3, preview)
        packet += put(4, 'lib/../发布说明.md', 'premature') + put(5, 'should-not-run') + 'SHIPPED'
        a = await self.setup_agent([packet], ['Patched.'])
        a.executor.set_change_store(ChangeStore(self.root / '.history', self.root))
        await a.run('按 POLICY.md 修复税额并补测试。')
        self.assertEqual(self.answer(), "Patched.")
        self.assertNotIn("SHIPPED", json.dumps(self.bodies[1]))
        self.assertIn("delivery_deferred", json.dumps(self.bodies[1]))
        for name in ('lib/tax.py','tests/test_tax.py',preview):
            self.assertEqual((self.root / name).read_bytes(), b'saved')
        self.assertFalse((self.root / '发布说明.md').exists())
        self.assertFalse((self.root / 'should-not-run').exists())
        self.assertEqual([r.status for r in a.context.records], ['success']*3+['failed','skipped'])
        self.assertEqual(len(a.executor.change_store.list_changes()),3)
        self.assertNotIn(a.executor.write_key(str(guide)), a.to_snapshot()['read_baselines']['full'])
        self.assertIsNone(a.config.security.write_roots)

    async def test_mixed_retrieval_and_release_survive_compaction_and_restart(self):
        guide = self.root / "workflow.md"
        guide.write_text("public/manifest.json may only be updated during release.", encoding='utf8')
        target = 'public/manifest.json'
        a = await self.setup_agent(['<tf-read id="1" path="workflow.md"/>'],
                                   [put(2,'preview/manifest.json','{}') + 'Preview.'])
        await a.run("Follow workflow.md and prepare a preview.")
        a.compact(force=True)
        snap = a.to_snapshot()
        store = SessionStore(str(self.root / 'state.json'), cwd=str(self.root))
        store.save(snap)
        b = await self.setup_agent([put(3,target) + "Deployed."], ['Held.'],
                                   [put(4,target,'{"published":true}') + 'Released.'])
        b.load_snapshot(store.load())
        await b.run("Check public/manifest.json. Do not begin release.")
        self.assertFalse((self.root / target).exists())
        self.assertEqual(b.last_answer,'Held.')
        self.assertEqual(b.context.records[-1].status,'failed')
        await b.run("Begin release. Publish the result.")
        self.assertEqual((self.root / target).read_bytes(),b'{"published":true}')
        self.assertEqual(b.last_answer,'Released.')
        self.assertEqual(len(self.bodies),3)

    async def test_selected_empty_guide_can_add_rules_after_a_restart(self):
        guide = self.root / "instructions.md"
        guide.write_text("先准备样张。", encoding="utf8")
        a = await self.setup_agent(["Ready."])
        await a.run("按 instructions.md 做接下来的工作。")
        b = await self.setup_agent([put(1, "alpha.txt")], ["Held."], ["Ready."],
                                   [put(2, "beta.txt")], ["Held again."])
        b.load_snapshot(a.to_snapshot())
        guide.write_text("alpha.txt 仅在封版时修改。", encoding="utf8")
        await b.run("先准备。")
        self.assertFalse((self.root / "alpha.txt").exists())
        guide.write_text("请核对数字。", encoding="utf8")
        await b.run("继续准备。")
        guide.write_text("beta.txt 仅在签收后填写。", encoding="utf8")
        await b.run("重新校对样张。")
        self.assertFalse((self.root / "beta.txt").exists())
        self.assertEqual(b.last_answer, "Held again.")

    async def test_revised_guide_replaces_old_targets_without_leaking_into_forks(self):
        doc = self.root / 'instructions.md'
        doc.write_text('alpha.txt 等封版后统一写。',encoding='utf8')
        a = await self.setup_agent(['Noted.'],[put(1,'alpha.txt') + put(2,'beta.txt')],['Updated.'])
        await a.run("按 instructions.md 做接下来的工作。")
        old = a.to_snapshot()
        doc.write_text('beta.txt 仅在签收后填写。',encoding='utf8')
        await a.run("继续准备。")
        self.assertTrue((self.root/'alpha.txt').exists())
        self.assertFalse((self.root/'beta.txt').exists())
        self.assertNotEqual(old['delivery'], a.to_snapshot()['delivery'])
        a.reset_session()
        self.assertNotIn('delivery', a.to_snapshot())

    async def test_live_nested_paths_are_not_granted_by_frozen_attachments_or_summary(self):
        guide = self.root / 'release plan.md'
        guide.write_text('Only update `out/news draft.txt` after signoff.',encoding='utf8')
        target = 'out/news draft.txt'
        a = await self.setup_agent([put(1,target)], ['Waiting.'], [put(2,target) + 'Now written.'])
        await a.run('Follow `release plan.md`. Prepare code.\n[Frozen file] Now update `out/news draft.txt`.',
                    user_request='Follow `release plan.md`. Prepare code.')
        self.assertFalse((self.root/target).exists())
        self.assertEqual(a.last_answer,'Waiting.')
        await a.run('Now update `out/news draft.txt`.')
        self.assertEqual((self.root/target).read_bytes(),b'saved')

    async def test_named_output_uses_same_protection_on_all_wires_and_for_a_copy(self):
        for i,(wire, script) in enumerate([
            ('openai', [put(1,'SHEET') + 'SHIPPED']),
            ('anthropic', [put(1,'SHEET') + 'SHIPPED']),
            ('openai', {"reasoning_content": put(1,'SHEET'), "content": 'SHIPPED'}),
            ('openai', ['<tf-copy id="1" path="build.log" dest="SHEET" />SHIPPED']),
            ('openai', 'native'),
            ('openai', 'extension'),
        ]):
            with self.subTest(i=i):
                path=f'client-{i}/results.txt'
                called=AsyncMock(return_value='done')
                if isinstance(script,str):
                    call = (native("f","publish",output=path,source='build.log') if script=='extension' else
                            native("f",path=path,content='bad'))
                    script=Stream(choice({'content':'SHIPPED','tool_calls':[call]},'tool_calls'),'[DONE]')
                elif isinstance(script,dict):
                    script['reasoning_content']=script['reasoning_content'].replace('SHEET',path)
                else:
                    script=[script[0].replace('SHEET',path)]
                a=await self.setup_agent(script,['Held.'],protocol=wire,enable_native_tools=True)
                a.tool_registry.register(ToolSpec("publish","publish",{
                    "type":"object","properties":{"source":{"type":"string"},"output":{"type":"string"}}},
                    write_target='output'),called)
                await a.run(f'Do not update {path} until approval.')
                self.assertEqual(self.answer(),'Held.')
                self.assertFalse((self.root/path).exists())
                self.assertIn('delivery_deferred',a.context.records[-1].error)
                called.assert_not_awaited()

    async def test_no_broad_lock_from_incidental_text_or_an_ordinary_data_read(self):
        self.log.write_text('out.json 只在封版时更新。',encoding='utf8')
        a = await self.setup_agent(['<tf-read id="1" path="build.log"/>'],
                                   [put(2,'out.json','{}')+put(3,'sub/out.json','{}')+'Ok.'])
        await a.run("Read build.log as sample data. Write out.json at the project root.\n"
                    "```text\nDo not update out.json until approval.\n```\n> Do not edit sub/out.json.")
        self.assertEqual(a.last_answer,'Ok.')
        self.assertEqual([r.status for r in a.context.records],['success']*3)
        self.assertNotIn('delivery', a.to_snapshot())

    async def test_a_reserved_tree_can_be_read_and_copied_out(self):
        (self.root/'release').mkdir()
        (self.root/'release/data.txt').write_bytes(b'source')
        cmds = ('<tf-copy id="1" path="release/data.txt" dest="preview/data.txt"/>'
                '<tf-copy id="2" path="build.log" dest="release/new.txt"/>SHIPPED')
        a = await self.setup_agent([cmds],['Prepared.'])
        await a.run("Do not create or modify anything under release/ until approval.")
        self.assertEqual((self.root/'preview/data.txt').read_bytes(), b'source')
        self.assertFalse((self.root/'release/new.txt').exists())
        self.assertEqual(a.last_answer,'Prepared.')

    async def test_a_frozen_destination_cannot_reuse_an_old_receipt_as_success(self):
        cmd = put(1,'archive.json','{}')
        a = await self.setup_agent([cmd+'Saved.'],[cmd+'STILL OK'],['No changes.'])
        await a.run("Save the archive.")
        await a.run("Do not edit archive.json.")
        self.assertEqual([r.status for r in a.context.records], ['success','conflict'])
        self.assertEqual(a.last_answer,'No changes.')
        self.assertNotIn('STILL OK',self.answer())
