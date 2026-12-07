"""Tool and command text is literal even when it contains Rich markup."""
import io
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from rich.console import Console
from rich.text import Text

from src import renderer
from src.context import CommandRecord


class RendererLiteralTests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        self.enterContext(patch.object(renderer, 'console', Console(
            file=self.output, force_terminal=False, width=500, theme=renderer.THEME)))

    def test_tool_result_preserves_markup_in_name_and_output(self):
        renderer.render_tool_result('custom[/foo]', '[/foo]\n[bold]literal[/bold]')
        text = self.output.getvalue()
        self.assertIn('custom[/foo]', text)
        self.assertIn('  [/foo]', text)
        self.assertIn('[bold]literal[/bold]', text)

    def test_tool_call_preserves_argument_keys_and_values(self):
        renderer.render_tool_call('custom[/foo]', {'[/key]': '[bold]value[/foo]'})
        text = self.output.getvalue()
        self.assertIn('custom[/foo]', text)
        self.assertIn('[/key]=[bold]value[/foo]', text)

    def test_truncated_arguments_keep_markup_balanced_and_literal(self):
        args = {f'key{i}[/foo]': '[bold]' * 8 for i in range(8)}
        text = Text.from_markup(renderer._format_args(args)).plain
        self.assertEqual(len(text), 140)
        self.assertTrue(text.endswith('...'))
        self.assertIn('key0[/foo]=[bold]', text)

    def test_command_notices_preserve_tool_id_path_and_error(self):
        for success in (True, False):
            with self.subTest(success=success):
                renderer.render_command_start('tool[/foo]', 'id[/foo]', 'path[/foo]')
                renderer.render_command_exec('tool[/foo]', 'id[/foo]', 'path[/foo]', success, 'extra[/foo]')
        renderer.render_tool_summary([
            CommandRecord(id='id[/foo]', tool='tool[/foo]', path='path[/foo]', status='success'),
        ])
        renderer.render_need_result_return('tool[/foo]', 'id[/foo]')
        text = self.output.getvalue()
        for value in ('tool[/foo]', 'id[/foo]', 'path[/foo]', 'extra[/foo]'):
            self.assertIn(value, text)

    def test_error_info_and_stop_reason_preserve_markup(self):
        renderer.render_error('error[/foo]')
        renderer.render_info('info[bold]literal[/bold]')
        renderer.render_stream_stop('stop[/foo]')
        text = self.output.getvalue()
        for value in ('error[/foo]', 'info[bold]literal[/bold]', 'stop[/foo]'):
            self.assertIn(value, text)

    def test_context_preserves_model_markup(self):
        agent = SimpleNamespace(
            config=SimpleNamespace(provider=SimpleNamespace(model='model[/foo]')),
            usage=SimpleNamespace(api_calls=0, total_commands=0, estimated_saved_api_calls=0,
                                  total_cached_tokens=0),
            message_stats=lambda: {'chars': 0, 'messages': 0, 'compactions': 0},
        )
        renderer.render_context_compact(agent)
        self.assertIn('model[/foo]', self.output.getvalue())


if __name__ == '__main__':
    unittest.main()
