"""Trace local receipts and archived output from the interactive /cmds entry."""
import io
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from rich.console import Console

from src import renderer
from src.cli import handle_slash_command
from src.context import ContextManager
from src.executor import ExecutionResult
from src.output_store import OutputStore
from src.parser import Command


class ReceiptCliTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix='tf-receipts-'))
        self.store = OutputStore(directory)
        self.context = ContextManager(output_store=self.store)

    def show(self, arguments=''):
        output = io.StringIO()
        console = Console(theme=renderer.THEME, file=output, width=220)
        with patch.object(renderer, 'console', console):
            self.assertTrue(handle_slash_command('/cmds ' + arguments, SimpleNamespace(context=self.context)))
        return output.getvalue()

    def test_filter_by_instruction_skips_legacy_and_neighboring_requests(self):
        for key, owner in (("1",""), ("2","request:1"), ("3","request:2")):
            self.context.current_request = owner
            self.context.record(Command(key, "read", path=key), ExecutionResult(True, "read"))
        self.context = ContextManager.from_dict(self.context.to_dict(), output_store=self.store)
        output = self.show("request:1")
        self.assertIn("read#2", output)
        self.assertNotIn("read#1", output)
        self.assertNotIn("read#3", output)
        self.assertIn("request:1", self.show("receipt:2"))

    def test_reused_id_lists_both_choices_and_keeps_each_outcome_addressable(self):
        self.context.record(Command('7', 'read', path='first'),
                            ExecutionResult(True, 'read', content='ORIGINAL'))
        self.context.record(Command('7', 'read', path='second'),
                            ExecutionResult(False, 'read', error='conflict [bold]not markup[/bold]'))
        listing = self.show()
        self.assertIn('receipt:1  success  read#7', listing)
        self.assertIn('receipt:2  failed  read#7', listing)
        for arguments in ('7', '#7 stdout'):
            choices = self.show(arguments)
            self.assertIn('receipt:1', choices)
            self.assertIn('receipt:2', choices)
            self.assertNotIn('ORIGINAL', choices)
        self.assertIn('ORIGINAL', self.show('receipt:1 stdout'))
        self.assertIn('conflict [bold]not markup[/bold]', self.show('receipt:2'))
        self.assertIn('/cmds receipt:2:error', self.show('receipt:2'))

    def test_hash_forces_native_id_lookup_and_old_offsets_still_work(self):
        self.context.record(Command('custom-call', 'read'),
                            ExecutionResult(True, 'read', content='first'))
        self.context.record(Command('receipt:1', 'read'),
                            ExecutionResult(True, 'read', content='skip[bold]second[/bold]'))
        self.assertIn('first', self.show('receipt:1 stdout'))
        self.assertIn('first', self.show('custom-call stdout'))
        self.assertIn('[bold]second[/bold]', self.show('#receipt:1 stdout 4'))
        self.assertNotIn('skip', self.show('receipt:2:stdout 4'))

    def test_literal_query_and_error_survive_receipt_compaction_and_snapshot(self):
        key = '[red]missing  field[/red]'
        first = '前一处 ' + key + '\r\n'
        self.context.record(Command('5', 'bash'),
                            ExecutionResult(False, 'bash', stderr=first + 'last ' + key,
                                            error='x' * 8500 + '\nFINAL ERROR at line 412'))
        self.assertIn('last ' + key, self.show(f'5 stderr {len(first)} --find {key}'))
        self.context.records[0].injected = 1
        self.context.compact_history(keep_records=0)
        self.context = ContextManager.from_dict(self.context.to_dict(), output_store=self.store)
        self.assertFalse(self.context.records)
        found = self.show(f'receipt:1:stderr {len(first)} --find {key}')
        self.assertIn('last ' + key, found)
        self.assertNotIn('前一处', found)
        self.assertIn('FINAL ERROR at line 412', self.show('receipt:1:error --find FINAL ERROR'))

    def test_details_label_partial_results_and_keep_legacy_errors(self):
        self.context.record(Command('1', 'read', path='src'),
                            ExecutionResult(True, 'read', content='HEAD', truncated=True,
                                            read_note='[Resolved path: src/app.py]'))
        details = self.show('1')
        self.assertIn('src/app.py', details)
        self.assertIn('片段', details)
        self.assertIn('4 字符', details)
        self.context = ContextManager()
        self.context.record(Command('2', 'bash'), ExecutionResult(False, 'bash', error='legacy failure'))
        self.assertIn('legacy failure', self.show('receipt:1'))

    def test_missing_output_and_invalid_arguments_do_not_print_the_body(self):
        self.context.record(Command('7', 'read'), ExecutionResult(True, 'read', content='DO_NOT_PRINT'))
        for argument in ('7 stderr', '7 stdout x', 'receipt:1:stdout -1', 'receipt:1:stdout --find',
                         'receipt:1 --find word', 'receipt:1:stdout 2 extra', 'receipt:17'):
            with self.subTest(argument=argument):
                result = self.show(argument)
                self.assertTrue(result.strip())
                self.assertNotIn('DO_NOT_PRINT', result)
