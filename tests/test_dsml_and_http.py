"""Regression tests for the 2026-12-02 field failures:
- DSML tool calls were silently dropped (long-task phase-1 / resume deaths)
- httpx crashed at startup on malformed proxy env (NO_PROXY with [::1])
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.parser import StreamingParser
from src.http_client import make_async_client

DSML_BASH = ('<｜DSML｜ calls> <｜DSML｜ invoke name="bash"> '
             '<｜DSML｜ parameter name="id" string="true">25</｜DSML｜ parameter> '
             '<｜DSML｜ parameter name="cmd" string="true">ls -la store</｜DSML｜ parameter> '
             '</｜DSML｜ invoke> </｜DSML｜ calls>')
DSML_READS = ('<｜DSML｜ calls> '
              '<｜DSML｜ invoke name="read"> <｜DSML｜ parameter name="path" string="true">a.py</｜DSML｜ parameter> </｜DSML｜ invoke> '
              '<｜DSML｜ invoke name="read"> <｜DSML｜ parameter name="path" string="true">b.py</｜DSML｜ parameter> </｜DSML｜ invoke> '
              '</｜DSML｜ calls>')


class DsmlParserTests(unittest.TestCase):
    def test_dsml_bash_with_explicit_id(self):
        p = StreamingParser(allow_legacy_tags=False)
        cmds = p.feed(DSML_BASH)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].tool, "bash")
        self.assertEqual(cmds[0].id, "25")
        self.assertIn("ls -la store", cmds[0].cmd)
        self.assertIsNone(p.flush())

    def test_dsml_reads_get_auto_ids(self):
        p = StreamingParser(allow_legacy_tags=False)
        cmds = p.feed(DSML_READS)
        self.assertEqual([c.path for c in cmds], ["a.py", "b.py"])
        self.assertTrue(all(c.id.isdecimal() for c in cmds))
        self.assertEqual(len({c.id for c in cmds}), 2)

    def test_dsml_split_across_chunks(self):
        p = StreamingParser(allow_legacy_tags=False)
        out = []
        for chunk in (DSML_BASH[:40], DSML_BASH[40:120], DSML_BASH[120:]):
            out.extend(p.feed(chunk))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].tool, "bash")

    def test_unclosed_dsml_is_flush_error(self):
        p = StreamingParser(allow_legacy_tags=False)
        p.feed('<｜DSML｜ calls> <｜DSML｜ invoke name="write"> '
               '<｜DSML｜ parameter name="path" string="true">x.py</｜DSML｜ parameter>')
        err = p.flush()
        self.assertIsNotNone(err)
        self.assertEqual(err.kind, "unclosed_block")

    def test_dsml_write_content(self):
        p = StreamingParser(allow_legacy_tags=False)
        sample = ('<｜DSML｜ calls> <｜DSML｜ invoke name="write"> '
                  '<｜DSML｜ parameter name="path" string="true">m.py</｜DSML｜ parameter> '
                  '<｜DSML｜ parameter name="content" string="true">print(1)</｜DSML｜ parameter> '
                  '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(sample)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].content, "print(1)")


class HttpClientTests(unittest.TestCase):
    def test_malformed_no_proxy_does_not_crash(self):
        old = os.environ.get("NO_PROXY")
        os.environ["NO_PROXY"] = "localhost,[::1],fd8b::1"
        try:
            client = make_async_client(base_url="https://example.com")
            self.assertIsNotNone(client)
        finally:
            if old is None:
                os.environ.pop("NO_PROXY", None)
            else:
                os.environ["NO_PROXY"] = old


if __name__ == "__main__":
    unittest.main()


class DsmlVariantTests(unittest.TestCase):
    def test_dsml_attribute_style_tf_prefixed(self):
        # 实测变体：工具名带 tf- 前缀、参数写成 invoke 属性、闭合标签错位
        p = StreamingParser(allow_legacy_tags=False)
        sample = ('<｜DSML｜ calls> <｜DSML｜ invoke name="tf-bash" id="1">'
                  'cmd="pwd && ls -la"</｜DSML｜ parameter> </｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(sample)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].tool, "bash")
        self.assertEqual(cmds[0].id, "1")
        self.assertIn("pwd", cmds[0].cmd)

    def test_dsml_bare_invoke_without_calls_wrapper(self):
        p = StreamingParser(allow_legacy_tags=False)
        sample = ('<｜DSML｜ invoke name="tf-bash"> <｜DSML｜ parameter name="id" '
                  'string="true">2</｜DSML｜ parameter> <｜DSML｜ parameter name="cmd" '
                  'string="true">ls -la</｜DSML｜ parameter> </｜DSML｜ invoke>')
        cmds = p.feed(sample)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].tool, "bash")
        self.assertEqual(cmds[0].cmd, "ls -la")

    def test_dsml_bare_invoke_chunked_stream(self):
        # 流式小分片下，cmd 参数的闭合标签先于 invoke 闭合到达，
        # 不能被属性式正则提前截断。
        p = StreamingParser(allow_legacy_tags=False)
        sample = ('<｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="cmd" '
                  'string="true">cat store/orders.py</｜DSML｜ parameter> '
                  '</｜DSML｜ invoke> </｜DSML｜ calls>')
        out = []
        for i in range(0, len(sample), 17):
            out.extend(p.feed(sample[i:i + 17]))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].cmd, "cat store/orders.py")


class CodexReviewRegressionTests(unittest.TestCase):
    """Codex 对 PR #13 的 9 条 review 意见的回归用例。"""

    def test_order_preserved_tf_before_dsml(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<tf-write id="1" path="a.txt">hello</tf-write>'
                '<｜DSML｜ calls> <｜DSML｜ invoke name="append"> '
                '<｜DSML｜ parameter name="path" string="true">a.txt</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="content" string="true">world</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual([c.tool for c in cmds], ["write", "append"])

    def test_dsml_inside_tf_payload_not_executed(self):
        p = StreamingParser(allow_legacy_tags=False)
        inner = ('<｜DSML｜ calls> <｜DSML｜ invoke name="bash"> '
                 '<｜DSML｜ parameter name="cmd" string="true">echo hi</｜DSML｜ parameter> '
                 '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(f'<tf-write id="1" path="doc.md">{inner}</tf-write>')
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].tool, "write")
        self.assertIn("echo hi", cmds[0].content)

    def test_unclosed_dsml_blocks_later_tf(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="write"> '
                '<｜DSML｜ parameter name="path" string="true">x.py</｜DSML｜ parameter>'
                '<tf-write id="1" path="a.txt">hi</tf-write>')
        self.assertEqual(p.feed(text), [])
        err = p.flush()
        self.assertIsNotNone(err)
        self.assertEqual(err.kind, "unclosed_block")

    def test_batch_stops_at_first_invalid(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> '
                '<｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="id" string="true">1</｜DSML｜ parameter> </｜DSML｜ invoke> '
                '<｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="id" string="true">2</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="cmd" string="true">ls</｜DSML｜ parameter> </｜DSML｜ invoke> '
                '</｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(cmds, [])
        self.assertTrue(p.errors)

    def test_typed_params_decoded_for_json_tools(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="list_files"> '
                '<｜DSML｜ parameter name="path" string="true">.</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="recursive" string="false">false</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        payload = json.loads(cmds[0].content)
        self.assertIs(payload["recursive"], False)

    def test_malformed_explicit_id_rejected(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="bash"> '
                '<｜DSML｜ parameter name="id" string="true">abc</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="cmd" string="true">ls</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(cmds, [])
        self.assertEqual(p.errors[-1].kind, "invalid_id")

    def test_partial_dsml_marker_survives_chunks(self):
        p = StreamingParser(allow_legacy_tags=False)
        sample = DSML_BASH
        out = []
        for i in range(0, len(sample), 3):
            out.extend(p.feed(sample[i:i + 3]))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].tool, "bash")

    def test_note_executed_ids_seeds_auto_id(self):
        p = StreamingParser(allow_legacy_tags=False)
        p.note_executed_ids(["800001", "800002"])
        cmds = p.feed(DSML_READS)
        self.assertEqual([c.id for c in cmds], ["800003", "800004"])

    def test_strip_dsml_blocks(self):
        from src.text_filter import strip_dsml_blocks
        text = "前文 " + DSML_BASH + " 后文"
        stripped = strip_dsml_blocks(text)
        self.assertNotIn("DSML", stripped)
        self.assertIn("前文", stripped)
        # 不完整的 DSML 碎片保留，协议检查仍能命中
        frag = "x <｜DSML｜ parameter name=\"cmd\">ls"
        self.assertIn("DSML", strip_dsml_blocks(frag))


class CodexRound2RegressionTests(unittest.TestCase):
    """Codex 对 8232a43 复审的 7 条意见的回归用例。"""

    def test_shared_allocator_across_parsers(self):
        from src.parser import DsmlIdAllocator
        alloc = DsmlIdAllocator()
        p1 = StreamingParser(allow_legacy_tags=False, dsml_allocator=alloc)
        p2 = StreamingParser(allow_legacy_tags=False, dsml_allocator=alloc)
        a = p1.feed(DSML_READS)
        b = p2.feed(DSML_READS)
        self.assertEqual([c.id for c in a], ["800001", "800002"])
        self.assertEqual([c.id for c in b], ["800003", "800004"])

    def test_dsml_no_space_and_multi_space_forms(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜invoke name="bash"> <｜DSML｜ parameter name="cmd" '
                'string="true">ls</｜DSML｜ parameter> </｜DSML｜ invoke>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].cmd, "ls")
        p2 = StreamingParser(allow_legacy_tags=False)
        text2 = ('<｜DSML｜  calls> <｜DSML｜ invoke name="bash"> '
                 '<｜DSML｜ parameter name="cmd" string="true">ls</｜DSML｜ parameter> '
                 '</｜DSML｜ invoke> </｜DSML｜  calls>')
        cmds2 = p2.feed(text2)
        self.assertEqual(len(cmds2), 1)

    def test_outer_extraction_stops_after_dsml_batch_error(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> '
                '<｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="id" string="true">1</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="cmd" string="true">ls</｜DSML｜ parameter> </｜DSML｜ invoke> '
                '<｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="id" string="true">2</｜DSML｜ parameter> </｜DSML｜ invoke> '
                '</｜DSML｜ calls>'
                '<tf-write id="9" path="later.txt">x</tf-write>')
        cmds = p.feed(text)
        self.assertEqual([c.tool for c in cmds], ["bash"])
        self.assertTrue(p.errors)

    def test_empty_calls_block_with_broken_invoke_errors(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = '<｜DSML｜ calls> <｜DSML｜ invoke name="bash" /> </｜DSML｜ calls>'
        cmds = p.feed(text)
        self.assertEqual(cmds, [])
        self.assertTrue(any(e.kind == "dsml_invalid" for e in p.errors))

    def test_recall_offset_limit_parsed(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="recall"> '
                '<｜DSML｜ parameter name="ref" string="true">receipt:1</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="offset" string="true">10</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="limit" string="true">200</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual((cmds[0].offset, cmds[0].limit), (10, 200))

    def test_live_filter_hides_dsml_and_tracks_end(self):
        from src.text_filter import SafeTextStreamFilter
        f = SafeTextStreamFilter(allow_legacy_tags=False)
        out = ""
        full = "答 " + DSML_BASH + " 完"
        for i in range(0, len(full), 7):
            out += f.feed(full[i:i + 7])
        out += f.flush()
        self.assertNotIn("DSML", out)
        self.assertIn("答", out)
        self.assertIn("完", out)
        self.assertIn("bash", f.command_ends)


class CodexRound3RegressionTests(unittest.TestCase):
    """Codex 第三轮 review（针对 b960f83）8 条意见的回归用例。"""

    def test_cross_protocol_id_registration(self):
        from src.parser import DsmlIdAllocator
        alloc = DsmlIdAllocator()
        p1 = StreamingParser(allow_legacy_tags=False, dsml_allocator=alloc)
        p2 = StreamingParser(allow_legacy_tags=False, dsml_allocator=alloc)
        tf_cmds = p1.feed('<tf-write id="800002" path="a.txt">x</tf-write>')
        self.assertEqual(len(tf_cmds), 1)
        dsml_cmds = p2.feed(DSML_READS)
        self.assertEqual([c.id for c in dsml_cmds], ["800001", "800003"])

    def test_extra_native_tools_accepted(self):
        p = StreamingParser(allow_legacy_tags=False, extra_tools={"read_skill", "load_tools"})
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="read_skill"> '
                '<｜DSML｜ parameter name="name" string="true">thinkflow</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].tool, "read_skill")
        self.assertEqual(json.loads(cmds[0].content), {"name": "thinkflow"})

    def test_gate_preserves_backticks_inside_dsml(self):
        from src.text_filter import MarkdownFenceCommandGate
        gate = MarkdownFenceCommandGate(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="bash"> '
                '<｜DSML｜ parameter name="cmd" string="true">echo `whoami`</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        out = gate.feed(text) + gate.flush()
        self.assertIn("echo `whoami`", out)

    def test_filter_close_whitespace_variants(self):
        from src.text_filter import SafeTextStreamFilter
        f = SafeTextStreamFilter(allow_legacy_tags=False)
        text = ('<｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="cmd" '
                'string="true">ls</｜DSML｜ parameter> </｜DSML｜invoke> 后文')
        out = f.feed(text) + f.flush()
        self.assertNotIn("DSML", out)
        self.assertIn("后文", out)
        self.assertIn("bash", f.command_ends)

    def test_strip_preserves_fenced_dsml_example(self):
        from src.text_filter import strip_command_blocks
        fenced = "说明：\n```\n" + DSML_BASH + "\n```\n结束"
        out = strip_command_blocks(fenced, allow_legacy_tags=False)
        self.assertIn("DSML", out)
        top = "前 " + DSML_BASH + " 后"
        out2 = strip_command_blocks(top, allow_legacy_tags=False)
        self.assertNotIn("DSML", out2)

    def test_dsml_invalid_ranges_rejected(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="read"> '
                '<｜DSML｜ parameter name="path" string="true">a.py</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="offset" string="true">-1</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        self.assertEqual(p.feed(text), [])
        self.assertEqual(p.errors[-1].kind, "invalid_offset")
        p2 = StreamingParser(allow_legacy_tags=False)
        text2 = text.replace('offset', 'limit').replace('-1', 'abc')
        self.assertEqual(p2.feed(text2), [])
        self.assertEqual(p2.errors[-1].kind, "invalid_limit")

    def test_dsml_edit_empty_new_text_allowed(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="edit"> '
                '<｜DSML｜ parameter name="path" string="true">a.py</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="old_text" string="true">删除我</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="new_text" string="true"></｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].new_text, "")

    def test_mixed_batch_broken_invoke_reported(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> '
                '<｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="id" string="true">1</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="cmd" string="true">ls</｜DSML｜ parameter> </｜DSML｜ invoke> '
                '<｜DSML｜ invoke name="bash" /> '
                '</｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual([c.tool for c in cmds], ["bash"])
        self.assertTrue(any(e.kind == "dsml_invalid" for e in p.errors))


class CodexRound4RegressionTests(unittest.TestCase):
    """Codex 第四轮 review（针对 6766292）4 条意见的回归用例。

    本轮修复由 DeepSeek（经 ThinkFlow）完成主体，我方补完
    match 保留一行与本测试类并做全量验收。
    """

    def test_dsml_edit_match_file_preserved_and_validated(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="edit"> '
                '<｜DSML｜ parameter name="path" string="true">a.py</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="match" string="true">file</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="old_text" string="true">旧全文</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="new_text" string="true">新全文</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].match, "file")
        p2 = StreamingParser(allow_legacy_tags=False)
        self.assertEqual(p2.feed(text.replace('>file<', '>bogus<')), [])
        self.assertTrue(any(e.kind == "invalid_match" for e in p2.errors))

    def test_empty_calls_wrapper_does_not_block_tf(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = '<｜DSML｜ calls></｜DSML｜ calls><tf-write id="5" path="a.txt">正文</tf-write>'
        cmds = p.feed(text)
        self.assertEqual([c.tool for c in cmds], ["write"])
        self.assertEqual(cmds[0].content, "正文")

    def test_update_plan_payload_excludes_need_result(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="update_plan"> '
                '<｜DSML｜ parameter name="need_result" string="true">true</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="explanation" string="true">计划</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertTrue(cmds[0].need_result)
        self.assertNotIn("need_result", json.loads(cmds[0].content))

    def test_dsml_recall_missing_ref_rejected(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="recall"> '
                '<｜DSML｜ parameter name="query" string="true">x</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        self.assertEqual(p.feed(text), [])
        self.assertTrue(any(e.kind == "missing_ref" for e in p.errors))


class CodexRound5RegressionTests(unittest.TestCase):
    """Codex 第五轮 review（针对 4fdf05e）3 条意见的回归用例。

    本轮主体修复由 DeepSeek（经 ThinkFlow）完成；审核中发现其
    continue 会跳过批次停批检查、且测试类写坏，分别在此修正
    并补齐本测试类。
    """

    def test_bare_invoke_close_split_char_by_char(self):
        from src.text_filter import SafeTextStreamFilter
        f = SafeTextStreamFilter(allow_legacy_tags=False)
        sample = ('前 <｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="cmd" '
                  'string="true">ls</｜DSML｜ parameter> </｜DSML｜ invoke> 后')
        out = ""
        for i in range(len(sample)):
            out += f.feed(sample[i:i + 1])
        out += f.flush()
        self.assertNotIn("DSML", out)
        self.assertIn("前", out)
        self.assertIn("后", out)
        self.assertIn("bash", f.command_ends)

    def test_dsml_recall_empty_query_rejected(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="recall"> '
                '<｜DSML｜ parameter name="ref" string="true">receipt:1</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="query" string="true"></｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        self.assertEqual(p.feed(text), [])
        self.assertTrue(any(e.kind == "invalid_query" for e in p.errors))
        p2 = StreamingParser(allow_legacy_tags=False)
        ok = ('<｜DSML｜ calls> <｜DSML｜ invoke name="recall"> '
              '<｜DSML｜ parameter name="ref" string="true">receipt:1</｜DSML｜ parameter> '
              '</｜DSML｜ invoke> </｜DSML｜ calls>')
        self.assertEqual(len(p2.feed(ok)), 1)

    def test_dsml_typed_param_invalid_json_rejected(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="update_plan"> '
                '<｜DSML｜ parameter name="explanation" string="true">计划</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="steps" string="false">not-json</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> '
                '<｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="id" string="true">9</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="cmd" string="true">ls</｜DSML｜ parameter> </｜DSML｜ invoke> '
                '</｜DSML｜ calls>')
        self.assertEqual(p.feed(text), [])
        self.assertTrue(any(e.kind == "dsml_invalid" for e in p.errors))


class CodexRound6RegressionTests(unittest.TestCase):
    """Codex 第六轮 review（针对 4ccbb3b）5 条意见的回归用例。

    本轮 DeepSeek 两次续跑都停在计划阶段未动代码，5 条由人工
    按任务书实现并在此验收。
    """

    def test_set_extra_tools_refresh(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="project_lookup"> '
                '<｜DSML｜ parameter name="q" string="true">x</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        self.assertEqual(p.feed(text), [])
        p.set_extra_tools({"project_lookup"})
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].tool, "project_lookup")

    def test_tf_payload_dsml_example_not_diverted(self):
        from src.text_filter import MarkdownFenceCommandGate
        gate = MarkdownFenceCommandGate(allow_legacy_tags=False)
        inner = '示例：<｜DSML｜ calls> 未闭合示例'
        text = f'前 <tf-write id="3" path="doc.md">{inner}</tf-write> 后'
        out = gate.feed(text) + gate.flush()
        self.assertIn(inner, out)
        self.assertIn("write", gate.command_ends)

    def test_attr_style_bare_invoke_filtered(self):
        from src.text_filter import SafeTextStreamFilter
        f = SafeTextStreamFilter(allow_legacy_tags=False)
        text = ('答 <｜DSML｜ invoke name="bash" cmd="ls">ls</｜DSML｜ parameter> 后文')
        out = f.feed(text) + f.flush()
        self.assertNotIn("DSML", out)
        self.assertIn("后文", out)
        self.assertIn("bash", f.command_ends)

    def test_whitespace_close_split_char_by_char(self):
        from src.text_filter import SafeTextStreamFilter
        f = SafeTextStreamFilter(allow_legacy_tags=False)
        sample = ('前 <｜DSML｜ invoke name="bash"> <｜DSML｜ parameter name="cmd" '
                  'string="true">ls</｜DSML｜ parameter> </｜DSML｜   invoke> 后')
        out = ""
        for i in range(len(sample)):
            out += f.feed(sample[i:i + 1])
        out += f.flush()
        self.assertNotIn("DSML", out)
        self.assertIn("后", out)
        self.assertIn("bash", f.command_ends)

    def test_typed_param_nonfinite_rejected(self):
        for bad in ("NaN", "1e999", "Infinity"):
            p = StreamingParser(allow_legacy_tags=False)
            text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="update_plan"> '
                    '<｜DSML｜ parameter name="explanation" string="true">计划</｜DSML｜ parameter> '
                    f'<｜DSML｜ parameter name="steps" string="false">{bad}</｜DSML｜ parameter> '
                    '</｜DSML｜ invoke> </｜DSML｜ calls>')
            self.assertEqual(p.feed(text), [], bad)
            self.assertTrue(any(e.kind == "dsml_invalid" for e in p.errors), bad)


class CodexRound7RegressionTests(unittest.TestCase):
    """Codex 第七轮 review（针对 1ef1829）3 条 P2 的回归用例。

    第 1、2 条由 DeepSeek（经 ThinkFlow）完成并经审核保留；
    第 3 条与本测试类由人工补完。
    """

    def test_extra_tool_payload_keeps_schema_id(self):
        p = StreamingParser(allow_legacy_tags=False, extra_tools={"project_lookup"})
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="project_lookup" id="5"> '
                '<｜DSML｜ parameter name="id" string="true">proj-7</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="q" string="true">x</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].id, "5")
        payload = json.loads(cmds[0].content)
        self.assertEqual(payload.get("id"), "proj-7")
        self.assertEqual(payload.get("q"), "x")

    def test_builtin_json_tool_payload_still_drops_id(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="update_plan"> '
                '<｜DSML｜ parameter name="id" string="true">77</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="explanation" string="true">计划</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertNotIn("id", json.loads(cmds[0].content))

    def test_deeply_nested_typed_json_rejected_without_crash(self):
        nested = "[" * 200 + "]" * 200
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="update_plan"> '
                '<｜DSML｜ parameter name="explanation" string="true">计划</｜DSML｜ parameter> '
                f'<｜DSML｜ parameter name="steps" string="false">{nested}</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        self.assertEqual(p.feed(text), [])
        self.assertTrue(any(e.kind == "dsml_invalid" for e in p.errors))

    def test_extra_tools_cleared(self):
        p = StreamingParser(allow_legacy_tags=False, extra_tools={"read_skill"})
        p.set_extra_tools(set())
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="read_skill"> '
                '<｜DSML｜ parameter name="name" string="true">thinkflow</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        self.assertEqual(p.feed(text), [])
        self.assertTrue(any(e.kind == "dsml_invalid" for e in p.errors))


class CodexRound8RegressionTests(unittest.TestCase):
    """Codex 第八轮 review（针对 4a07edc）4 条 P2 的回归用例。

    DS 两次尝试均未产出可用改动（首轮计划阶段格式错误中断；
    第二轮 edit 冲突、写坏代码后中断），本轮 4 条修复与本测试类
    由人工按任务书实现。
    """

    def test_extra_tool_parameter_only_id_auto_allocates(self):
        p = StreamingParser(allow_legacy_tags=False, extra_tools={"project_lookup"})
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="project_lookup"> '
                '<｜DSML｜ parameter name="id" string="true">proj-7</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].id, "800001")
        self.assertEqual(json.loads(cmds[0].content).get("id"), "proj-7")
        self.assertEqual(p.errors, [])

    def test_extra_tool_payload_drops_envelope_id(self):
        p = StreamingParser(allow_legacy_tags=False, extra_tools={"project_lookup"})
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="project_lookup" id="5"> '
                '<｜DSML｜ parameter name="q" string="true">x</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].id, "5")
        self.assertEqual(json.loads(cmds[0].content), {"q": "x"})

    def test_extra_tool_match_preserved(self):
        p = StreamingParser(allow_legacy_tags=False, extra_tools={"project_lookup"})
        text = ('<｜DSML｜ calls> <｜DSML｜ invoke name="project_lookup"> '
                '<｜DSML｜ parameter name="match" string="true">exact</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(json.loads(cmds[0].content).get("match"), "exact")
        self.assertEqual(p.errors, [])

    def test_mixed_grammars_in_one_calls_block(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> '
                '<｜DSML｜ invoke name="read" path="/tmp/a.txt"> '
                '<｜DSML｜ parameter name="offset" string="true">1</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> '
                '<｜DSML｜ invoke name="write" path="/tmp/b.txt" content="hi">'
                '</｜DSML｜ parameter> '
                '</｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual([c.tool for c in cmds], ["read", "write"])
        self.assertEqual(cmds[1].content, "hi")
        self.assertFalse(any(e.kind == "dsml_invalid" for e in p.errors))


class CodexRound9RegressionTests(unittest.TestCase):
    """Codex 第九轮 review（针对 a17ab98）3 条 P2 的回归用例。

    第 1、2 条主体由 DeepSeek-V4.1-Flash 经 ThinkFlow 完成（两次续跑：
    首轮停在计划阶段、第二轮在计划叙述后只输出一行就停；第三轮
    经历一次 edit 冲突后产出两处改动，第 3 条因命令格式错误中断）；
    人工审核时发现只改排序救不回第二条调用——标准正则的 finditer
    会被跨接匹配吞掉后一个 invoke 的起始位置，须重叠收集候选，
    故第 1 条的收集逻辑与第 3 条修复、全部回归测试由人工完成。
    """

    def test_attr_first_standard_second_both_execute(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> '
                '<｜DSML｜ invoke name="write" path="/tmp/r9a" content="x">'
                '</｜DSML｜ parameter> '
                '<｜DSML｜ invoke name="read"> '
                '<｜DSML｜ parameter name="path" string="true">/tmp/r9b</｜DSML｜ parameter> '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual([c.tool for c in cmds], ["write", "read"])
        self.assertEqual(cmds[0].path, "/tmp/r9a")
        self.assertEqual(cmds[0].content, "x")
        self.assertEqual(cmds[1].path, "/tmp/r9b")
        self.assertEqual(p.errors, [])

    def test_extra_tool_body_style_id_kept_as_argument(self):
        p = StreamingParser(allow_legacy_tags=False, extra_tools={"project_lookup"})
        text = ('<｜DSML｜ calls> '
                '<｜DSML｜ invoke name="project_lookup" id="5"> '
                'id="proj-7" q="x"</｜DSML｜ parameter> '
                '</｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].id, "5")
        self.assertEqual(json.loads(cmds[0].content),
                         {"id": "proj-7", "q": "x"})
        self.assertEqual(p.errors, [])

    def test_unterminated_parameter_rejected_before_dispatch(self):
        p = StreamingParser(allow_legacy_tags=False)
        text = ('<｜DSML｜ calls> '
                '<｜DSML｜ invoke name="write"> '
                '<｜DSML｜ parameter name="path" string="true">/tmp/r9c</｜DSML｜ parameter> '
                '<｜DSML｜ parameter name="content" string="true">hello '
                '</｜DSML｜ invoke> </｜DSML｜ calls>')
        cmds = p.feed(text)
        self.assertEqual(cmds, [])
        self.assertTrue(any(e.kind == "dsml_invalid" for e in p.errors))

