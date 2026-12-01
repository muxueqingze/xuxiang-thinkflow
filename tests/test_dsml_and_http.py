"""Regression tests for the 2026-12-02 field failures:
- DSML tool calls were silently dropped (long-task phase-1 / resume deaths)
- httpx crashed at startup on malformed proxy env (NO_PROXY with [::1])
"""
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
