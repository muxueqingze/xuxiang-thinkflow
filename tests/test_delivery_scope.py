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
