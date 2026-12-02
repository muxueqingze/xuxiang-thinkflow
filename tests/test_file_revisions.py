"""File freshness + private change receipts; no provider/network dependency."""

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from textwrap import indent
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.changes import ChangeStore, content_revision
from src.executor import Executor
from src.parser import Command
from src.python_validation import undefined_python_names


class FileRevisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="thinkflow-revisions-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        self.store = ChangeStore(self.root / "session" / "changes", self.cwd)
        self.executor = Executor(cwd=str(self.cwd), change_store=self.store)
        self.counter = 0

    async def command(self, tool, path="a.txt", **kwargs):
        self.counter += 1
        return await self.executor.execute(Command(str(self.counter), tool, path=path, **kwargs))

    def seed(self, name="a.txt", data=b"old\n"):
        path = self.cwd / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def undefined(self, source):
        return [node.id for node in undefined_python_names(source.encode(), "case.py")]

    async def test_existing_file_requires_full_read_for_every_mutator(self):
        self.seed()
        self.seed("source.txt", b"source\n")
        cases = [("write", {"content": "new"}), ("append", {"content": "tail"}),
                 ("touch", {}), ("edit", {"old_text": "old", "new_text": "new"})]
        for tool, args in cases:
            with self.subTest(tool=tool):
                result = await self.command(tool, **args)
                self.assertFalse(result.success)
                self.assertIn("read_required", result.error)
        copied = await self.command("copy", "source.txt", dest="a.txt")
        self.assertIn("read_required", copied.error)
        self.assertEqual((self.cwd / "a.txt").read_bytes(), b"old\n")
        self.assertEqual(self.store.list_changes(), [])

    async def test_same_size_and_mtime_external_edit_is_conflict(self):
        path = self.seed(data=b"AAAA")
        old_stat = path.stat()
        self.assertTrue((await self.executor.read("a.txt")).success)
        path.write_bytes(b"BBBB")
        os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        result = await self.command("write", content="CCCC")
        self.assertEqual(result.status, "conflict")
        self.assertIn("revision_conflict", result.error)
        self.assertEqual(path.read_bytes(), b"BBBB")

    async def test_new_file_and_own_writes_keep_streaming(self):
        results = [await self.command("write", content="first"),
                   await self.command("append", content=" next"),
                   await self.command("edit", old_text="first", new_text="final"),
                   await self.command("touch"),
                   await self.command("copy", dest="copy.txt"),
                   await self.command("mkdir", "nested/dir")]
        for result in results:
            self.assertTrue(result.success, result.error)
        self.assertEqual((self.cwd / "copy.txt").read_text(), "final next")
        self.assertEqual(len(self.store.list_changes()), 6)

    async def test_python_mutations_report_syntax_errors_without_losing_change_receipts(self):
        original = "count = 1\n"
        invalid = "total - count = 2\n"
        cases = (("write", {"content": original + invalid}), ("append", {"content": invalid}),
                 ("edit", {"old_text": original, "new_text": original + invalid}))
        for tool, args in cases:
            with self.subTest(tool=tool):
                name = f"{tool}.py"
                if tool != "write":
                    self.assertTrue((await self.command("write", name, content=original)).success)
                result = await self.command(tool, name, **args)
                self.assertFalse(result.success)
                self.assertEqual(result.status_str, "failed")
                self.assertTrue(result.python_syntax_error)
                self.assertIn(f"{name}:2: SyntaxError: cannot assign to expression", result.error)
                self.assertTrue(result.content_changed)
                data = (self.cwd / name).read_bytes()
                self.assertEqual(data, (original + invalid).encode())
                self.assertEqual(result.revision, content_revision(data))
                change = self.store.list_changes()[-1]
                self.assertEqual((change["id"], change["status"]), (result.change_id, "success"))
                repair = await self.command("edit", name, old_text="total - count", new_text="total")
                self.assertTrue(repair.success, repair.error)

    async def test_python_mutations_report_module_level_undefined_names(self):
        original = "import json\n"
        invalid = "музыка\n"
        cases = (("write", {"content": original + invalid}), ("append", {"content": invalid}),
                 ("edit", {"old_text": original, "new_text": original + invalid}))
        for tool, args in cases:
            with self.subTest(tool=tool):
                name = f"{tool}.py"
                if tool != "write":
                    self.assertTrue((await self.command("write", name, content=original)).success)
                result = await self.command(tool, name, **args)
                self.assertFalse(result.success)
                self.assertIn(f"{name}:2: NameError: name 'музыка' is not defined", result.error)
                self.assertTrue(result.content_changed)
                data = (self.cwd / name).read_bytes()
                self.assertEqual(data, (original + invalid).encode())
                self.assertEqual(result.revision, content_revision(data))
                change = self.store.list_changes()[-1]
                self.assertEqual((change["id"], change["status"]), (result.change_id, "success"))

    async def test_python_reports_unbound_method_receivers(self):
        source = '''class Inventory:
    def __init__(self965) -> None:
        self.products: dict[str, object] = {}

    @classmethod
    async def create(klass):
        return [cls() for item in range(1)]

    @staticmethod
    def describe():
        return self, cls

    @property
    def count(other):
        def helper():
            self = 1
        return lambda: self.products
'''
        result = await self.command("write", "store/inventory.py", content=source)
        self.assertFalse(result.success)
        self.assertTrue(result.python_syntax_error)
        self.assertTrue(result.content_changed)
        self.assertEqual(result.revision, content_revision(source.encode()))
        self.assertEqual(result.error.splitlines()[:-1], [
            f"{self.cwd / 'store/inventory.py'}:{line}: NameError: name {name!r} is not defined"
            for line, name in ((3, "self"), (7, "cls"), (11, "self"), (11, "cls"), (17, "self"))
        ])

    async def test_python_reports_unbound_self_in_classmethod_and_cls_in_method(self):
        source = '''class Inventory:
    @classmethod
    def build(cls):
        return self.items

    def count(self):
        return cls.items
'''
        result = await self.command("write", "receivers.py", content=source)
        self.assertFalse(result.success)
        self.assertTrue(result.python_syntax_error)
        self.assertEqual(result.error.splitlines()[:-1], [
            f"{self.cwd / 'receivers.py'}:4: NameError: name 'self' is not defined",
            f"{self.cwd / 'receivers.py'}:7: NameError: name 'cls' is not defined",
        ])

    async def test_python_accepts_bound_receivers_in_classmethod_and_method(self):
        source = '''class Inventory:
    @classmethod
    def build(cls):
        return cls.items

    def count(self):
        return self.items

    @classmethod
    def local(cls):
        self = object()
        return self
'''
        result = await self.command("write", "bound_receivers.py", content=source)
        self.assertTrue(result.success, result.error)

    async def test_python_accepts_valid_method_receivers_and_ignores_nested_scopes(self):
        source = '''class Inventory:
    def __init__(self, /):
        self.products = {}

    @classmethod
    async def create(cls):
        return cls()

    @staticmethod
    def size(*, self, cls):
        return self + cls

    @staticmethod
    def names():
        return (self for self in (1,)), (lambda cls: cls)(1)

    def deferred(other):
        def helper():
            return self
        class Local:
            value = self
        return helper

def enclosing():
    self = 42
    class Local:
        def from_closure(other):
            return self
        def declared(other):
            nonlocal self
            return self
    return Local
'''
        result = await self.command("write", "valid_methods.py", content=source)
        self.assertTrue(result.success, result.error)

    async def test_python_method_receiver_check_skips_possible_bindings(self):
        bodies = (
            "self = 1\nreturn self",
            "for self in (1,):\n    return self",
            "with open(__file__) as self:\n    return self.read()",
            "try:\n    raise ValueError()\nexcept ValueError as self:\n    return self",
            "from json import dumps as self\nreturn self({})",
            "match (1,):\n    case (self,):\n        return self",
            "global self\nreturn self",
        )
        for index, body in enumerate(bodies):
            with self.subTest(body=body):
                source = "class Inventory:\n    def size(other):\n" + indent(body, "        ") + "\n"
                result = await self.command("write", f"receiver_binding_{index}.py", content=source)
                self.assertTrue(result.success, result.error)

    async def test_undefined_name_check_respects_module_bindings_and_nested_scopes(self):
        source = '''from __future__ import annotations
import json as codec
from collections import Counter

LABELS: LaterType = ["alpha", "beta"]
class Inventory:
    def __init__(self):
        self.counts = Counter(LABELS)

def deferred():
    return not_checked_in_function

def format_labels(labels=LABELS):
    return codec.dumps(labels)

for label in ["alpha", "beta"]:
    key = label
with open(__file__) as module_file:
    text = module_file.read()
message = ""
try:
    raise ValueError("example")
except ValueError as error:
    message = str(error)
# A single refutable case's bindings are not guaranteed after the match, so pre-bind tail.
tail = ()
match LABELS:
    case [first, *rest]:
        tail = (first, rest)
counts = {label: len(label) for label in LABELS}
matrix = [[char.upper() for char in label] for label in LABELS]
# A name iterable is not statically non-empty, so pre-bind the walrus target.
last = ""
kept = [(last := label) for label in LABELS]
result = (Inventory(), format_labels(), counts, last, key, message, text, tail, matrix)
'''
        result = await self.command("write", "valid.py", content=source)
        self.assertTrue(result.success, result.error)

    async def test_undefined_name_check_skips_modules_with_dynamic_bindings(self):
        for setup in ('from settings import *', 'exec("dynamic = 1")', 'eval("setup()")',
                      'globals()["dynamic"] = 1', 'locals()["dynamic"] = 1',
                      'import builtins\nbuiltins.exec("dynamic = 1")',
                      'from builtins import exec as execute\nexecute("dynamic = 1")'):
            with self.subTest(setup=setup):
                result = await self.command("write", "dynamic.py", content=setup + "\ndynamic\n")
                self.assertTrue(result.success, result.error)

    async def test_gettext_install_binds_underscore_for_name_validation(self):
        forms = (
            'import gettext\ngettext.install("myapp")\nprint(_("Hello"))\n',
            'from gettext import install\ninstall("myapp")\nprint(_("Hello"))\n',
            'import gettext\ngettext.translation("myapp", languages=["fr"]).install()\n'
            'print(_("Hello"))\n',
        )
        for index, source in enumerate(forms):
            with self.subTest(form=index):
                result = await self.command("write", f"gettext_{index}.py", content=source)
                self.assertTrue(result.success, result.error)
        undefined = await self.command("write", "no_install.py", content='print(_("Hello"))\n')
        self.assertFalse(undefined.success)
        self.assertTrue(undefined.python_syntax_error)
        self.assertIn("no_install.py:1: NameError: name '_' is not defined", undefined.error)

    async def test_gettext_install_binds_configured_names(self):
        custom = await self.command(
            "write", "gettext_custom.py",
            content='import gettext\ngettext.install("app", names=["ngettext"])\nprint(ngettext("Hello"))\n')
        self.assertTrue(custom.success, custom.error)
        underscore = await self.command(
            "write", "gettext_underscore.py",
            content='import gettext\ngettext.install("app", names=["ngettext"])\nprint(_("Hello"))\n')
        self.assertTrue(underscore.success, underscore.error)
        both = await self.command(
            "write", "gettext_both.py",
            content='import gettext\ngettext.install("app", names=["_", "ngettext"])\n'
                    'print(_("Hello"), ngettext("Hello"))\n')
        self.assertTrue(both.success, both.error)
        dynamic = await self.command(
            "write", "gettext_dynamic.py",
            content='import gettext\nNAMES = ["ngettext"]\ngettext.install("app", names=NAMES)\n'
                    'print(ngettext("Hello"))\n')
        self.assertTrue(dynamic.success, dynamic.error)

    async def test_python_name_check_follows_execution_order(self):
        read_before_bind = await self.command(
            "write", "read_before_bind.py", content="counter = counter + 1\ncounter = 0\n")
        self.assertFalse(read_before_bind.success)
        self.assertTrue(read_before_bind.python_syntax_error)
        self.assertIn("read_before_bind.py:1: NameError: name 'counter' is not defined",
                      read_before_bind.error)
        bind_before_read = await self.command(
            "write", "bind_before_read.py", content="counter = 0\ncounter = counter + 1\n")
        self.assertTrue(bind_before_read.success, bind_before_read.error)
        augassign_missing = await self.command(
            "write", "augassign_missing.py", content="counter += 1\n")
        self.assertFalse(augassign_missing.success)
        self.assertTrue(augassign_missing.python_syntax_error)
        self.assertIn("augassign_missing.py:1: NameError: name 'counter' is not defined",
                      augassign_missing.error)

    async def test_python_checks_class_body_immediate_execution(self):
        missing = await self.command(
            "write", "class_missing.py",
            content="class Inventory:\n    items = missing_items\n")
        self.assertFalse(missing.success)
        self.assertTrue(missing.python_syntax_error)
        self.assertIn("class_missing.py:2: NameError: name 'missing_items' is not defined",
                      missing.error)
        module_bound = await self.command(
            "write", "class_module_bound.py",
            content="default = 1\nclass Inventory:\n    items = default\n")
        self.assertTrue(module_bound.success, module_bound.error)
        class_local = await self.command(
            "write", "class_local.py",
            content="class Inventory:\n    x = 1\n    y = x\n")
        self.assertTrue(class_local.success, class_local.error)
        leaked = await self.command(
            "write", "class_leak.py",
            content="class A:\n    x = 1\ny = x\n")
        self.assertFalse(leaked.success)
        self.assertTrue(leaked.python_syntax_error)
        self.assertIn("class_leak.py:3: NameError: name 'x' is not defined", leaked.error)
        deferred_method = await self.command(
            "write", "class_method_deferred.py",
            content="class Inventory:\n    def get(self):\n        return missing_items\n")
        self.assertTrue(deferred_method.success, deferred_method.error)

    async def test_gettext_alias_install_binds_underscore(self):
        forms = (
            'import gettext as gt\ngt.install("app")\n_("x")\n',
            'import gettext as gt\ngt.translation("app").install()\n_("x")\n',
        )
        for index, source in enumerate(forms):
            with self.subTest(form=index):
                result = await self.command("write", f"gettext_alias_{index}.py", content=source)
                self.assertTrue(result.success, result.error)
        missing = await self.command(
            "write", "gettext_alias_missing.py", content='import gettext as gt\n_("x")\n')
        self.assertFalse(missing.success)
        self.assertTrue(missing.python_syntax_error)
        self.assertIn("gettext_alias_missing.py:2: NameError: name '_' is not defined",
                      missing.error)

    async def test_exception_handlers_release_undefined_name_check(self):
        forms = (
            "try:\n    optional_helper()\nexcept Exception:\n    pass\n",
            "try:\n    optional_helper()\nexcept:\n    pass\n",
            "try:\n    optional_helper()\nexcept BaseException:\n    pass\n",
            "try:\n    optional_helper()\nexcept (ValueError, Exception):\n    pass\n",
        )
        for index, source in enumerate(forms):
            with self.subTest(form=index):
                result = await self.command("write", f"except_handler_{index}.py", content=source)
                self.assertTrue(result.success, result.error)
        narrow = await self.command(
            "write", "except_narrow.py",
            content="try:\n    optional_helper()\nexcept ValueError:\n    pass\n")
        self.assertFalse(narrow.success)
        self.assertTrue(narrow.python_syntax_error)
        self.assertIn("except_narrow.py:2: NameError: name 'optional_helper' is not defined",
                      narrow.error)

    async def test_gettext_translator_install_binds_underscore(self):
        forms = (
            'import gettext\ntranslator = gettext.NullTranslations()\ntranslator.install()\n_("x")\n',
            'import gettext\ntranslator = gettext.translation("app")\ntranslator.install()\n_("x")\n',
            'import gettext\ntranslator = gettext.GNUTranslations(open("app.mo", "rb"))\n'
            'translator.install()\n_("x")\n',
        )
        for index, source in enumerate(forms):
            with self.subTest(form=index):
                result = await self.command(
                    "write", f"gettext_translator_{index}.py", content=source)
                self.assertTrue(result.success, result.error)
        unknown = await self.command(
            "write", "gettext_unknown_install.py",
            content='import gettext\nfoo = object()\nfoo.install()\n_("x")\n')
        self.assertFalse(unknown.success)
        self.assertTrue(unknown.python_syntax_error)
        self.assertIn("gettext_unknown_install.py:4: NameError: name '_' is not defined",
                      unknown.error)

    async def test_unreachable_literal_branches_do_not_report_undefined_names(self):
        cases = (
            "if False:\n    optional_helper()\n",
            "while False:\n    missing()\n",
            "if True:\n    x = 1\nelse:\n    missing()\n",
        )
        for index, source in enumerate(cases):
            with self.subTest(source=index):
                result = await self.command("write", f"dead_branch_{index}.py", content=source)
                self.assertTrue(result.success, result.error)

    async def test_bindings_inside_dead_branches_are_not_visible(self):
        result = await self.command(
            "write", "dead_binding.py", content="if False:\n    x = 1\nprint(x)\n")
        self.assertFalse(result.success)
        self.assertTrue(result.python_syntax_error)
        self.assertIn("dead_binding.py:3: NameError: name 'x' is not defined", result.error)

    async def test_class_body_sees_injected_module_and_qualname(self):
        result = await self.command(
            "write", "class_injected.py",
            content="class C:\n    x = __module__\n    y = __qualname__\n")
        self.assertTrue(result.success, result.error)
        leaked = await self.command(
            "write", "class_injected_leak.py",
            content="class C:\n    x = __module__\nprint(__module__)\n")
        self.assertFalse(leaked.success)
        self.assertTrue(leaked.python_syntax_error)
        self.assertIn("class_injected_leak.py:3: NameError: name '__module__' is not defined",
                      leaked.error)

    async def test_from_gettext_install_alias_binds_underscore(self):
        bound = await self.command(
            "write", "gettext_from_alias.py",
            content='from gettext import install as setup\nsetup("app")\n_("x")\n')
        self.assertTrue(bound.success, bound.error)
        missing = await self.command(
            "write", "gettext_from_alias_missing.py",
            content='from gettext import install as setup\n_("x")\n')
        self.assertFalse(missing.success)
        self.assertTrue(missing.python_syntax_error)
        self.assertIn("gettext_from_alias_missing.py:2: NameError: name '_' is not defined",
                      missing.error)
        unrelated = await self.command(
            "write", "gettext_unrelated_setup.py",
            content='def setup(name):\n    return name\nsetup("app")\n_("x")\n')
        self.assertFalse(unrelated.success)
        self.assertIn("NameError: name '_' is not defined", unrelated.error)

    async def test_for_loop_evaluates_iterator_before_target_binding(self):
        missing = await self.command(
            "write", "for_missing.py", content="for item in item:\n    pass\n")
        self.assertFalse(missing.success)
        self.assertTrue(missing.python_syntax_error)
        self.assertIn("for_missing.py:1: NameError: name 'item' is not defined", missing.error)
        bound = await self.command(
            "write", "for_bound.py",
            content="items = [1]\nfor item in items:\n    print(item)\n")
        self.assertTrue(bound.success, bound.error)

    async def test_uppercase_py_suffix_is_validated_like_lowercase(self):
        syntax = await self.command("write", "module.PY", content="return 1\n")
        self.assertFalse(syntax.success)
        self.assertTrue(syntax.python_syntax_error)
        self.assertIn("module.PY:1: SyntaxError", syntax.error)
        names = await self.command("write", "names.PY", content="missing_name\n")
        self.assertFalse(names.success)
        self.assertTrue(names.python_syntax_error)
        self.assertIn("names.PY:1: NameError: name 'missing_name' is not defined", names.error)

    async def test_python_annotation_without_value_does_not_bind_name(self):
        module_missing = await self.command(
            "write", "annotated_missing.py", content="token: str\nprint(token)\n")
        self.assertFalse(module_missing.success)
        self.assertTrue(module_missing.python_syntax_error)
        self.assertIn("annotated_missing.py:2: NameError: name 'token' is not defined",
                      module_missing.error)
        module_bound = await self.command(
            "write", "annotated_bound.py", content='token: str = "x"\nprint(token)\n')
        self.assertTrue(module_bound.success, module_bound.error)
        function_missing = await self.command(
            "write", "annotated_function.py",
            content="def f():\n    token: str\n    return token\nf()\n")
        self.assertFalse(function_missing.success)
        self.assertTrue(function_missing.python_syntax_error)
        self.assertIn("annotated_function.py:3: NameError: name 'token' is not defined",
                      function_missing.error)

    async def test_literal_boolean_short_circuit_skips_dead_operands(self):
        for source in ("value = False and missing()\n", "value = True or missing()\n"):
            with self.subTest(source=source):
                self.assertEqual(self.undefined(source), [])
        for source in ("value = True and missing()\n", "value = False or missing()\n"):
            with self.subTest(source=source):
                self.assertEqual(self.undefined(source), ["missing"])

    async def test_annotation_names_are_evaluated_eagerly(self):
        missing = (
            "item: Missing = 1\n",
            "item: Missing\n",
            "class C:\n    item: Missing = 1\n",
            "class C:\n    item: Missing\n",
        )
        for index, source in enumerate(missing):
            with self.subTest(source=index):
                self.assertEqual(self.undefined(source), ["Missing"])
        deferred = "from __future__ import annotations\nitem: Missing = 1\n"
        self.assertEqual(self.undefined(deferred), [])
        local = "def f():\n    item: Missing = 1\n    return item\n"
        self.assertEqual(self.undefined(local), [])
        builtin = "item: int = 1\n"
        self.assertEqual(self.undefined(builtin), [])

    async def test_annotation_eagerness_follows_target_python_version(self):
        source = "item: Missing = 1\n"

        def names(version=None):
            kwargs = {} if version is None else {"python_version": version}
            return [node.id for node in undefined_python_names(
                source.encode(), "case.py", **kwargs)]

        self.assertEqual(names((3, 14)), [])
        self.assertEqual(names((3, 12)), ["Missing"])
        self.assertEqual(self.undefined(
            "from __future__ import annotations\nitem: Missing = 1\n"), [])

    async def test_function_annotations_are_evaluated_when_eager(self):
        missing = (
            "def parse(value: Missing):\n    pass\n",
            "def f() -> Missing:\n    pass\n",
        )
        for index, source in enumerate(missing):
            with self.subTest(source=index):
                self.assertEqual(self.undefined(source), ["Missing"])
        self.assertEqual(self.undefined(
            "from __future__ import annotations\ndef parse(value: Missing):\n    pass\n"), [])
        self.assertEqual(self.undefined("def build[T](value=missing):\n    pass\n"), ["missing"])
        for source in (
                "def f[T](x: T):\n    pass\n",
                "def f[T](x: T = 1):\n    pass\n",
                "def f(x: int = 1):\n    pass\n"):
            with self.subTest(source=source):
                self.assertEqual(self.undefined(source), [])

    async def test_nested_class_body_does_not_see_outer_class_locals(self):
        self.assertEqual(self.undefined(
            "class Outer:\n    token = 1\n    class Inner:\n        copied = token\n"), ["token"])
        self.assertEqual(self.undefined(
            "class Outer:\n    token = 1\n    class Inner:\n        copied = Outer\n"), ["Outer"])
        self.assertEqual(self.undefined(
            "token = 1\nclass C:\n    copied = token\n"), [])

    async def test_generic_class_type_params_are_available_to_bases_and_body(self):
        self.assertEqual(self.undefined("class Box[T]:\n    item = T\n"), [])
        self.assertEqual(self.undefined("class C[T](list[T]):\n    pass\n"), [])
        self.assertEqual(self.undefined("class C[T](Missing):\n    pass\n"), ["Missing"])
        self.assertEqual(self.undefined(
            "class Outer[T]:\n    class Inner:\n        item = T\n"), [])
        self.assertEqual(self.undefined(
            "class Outer:\n    class Inner[T]:\n        item = T\n"), [])
        self.assertEqual(self.undefined(
            "class Outer:\n    token = 1\n    class Inner:\n        copied = token\n"), ["token"])
        self.assertEqual(self.undefined("class C[T: Missing]:\n    pass\n"), [])

    async def test_metaclass_prepare_injects_literal_class_locals(self):
        self.assertEqual(self.undefined(
            "class Meta(type):\n"
            "    def __prepare__(name, bases):\n"
            "        return {'injected': 1}\n"
            "class C(metaclass=Meta):\n"
            "    value = injected\n"), [])
        # A dict(...) call cannot be read statically, so the class body is
        # conservatively skipped and the undefined 'missing' is not reported.
        self.assertEqual(self.undefined(
            "class Meta(type):\n"
            "    def __prepare__(name, bases):\n"
            "        return dict(extra=1)\n"
            "class C(metaclass=Meta):\n"
            "    value = missing\n"), [])
        # A module metaclass without __prepare__ still validates the body.
        self.assertEqual(self.undefined(
            "class Meta(type):\n"
            "    pass\n"
            "class C(metaclass=Meta):\n"
            "    value = missing\n"), ["missing"])

    async def test_generic_class_body_binds_dunder_type_params(self):
        self.assertEqual(self.undefined(
            "class Box[T]:\n    params = __type_params__\n"), [])
        self.assertEqual(self.undefined(
            "class Plain:\n    params = __type_params__\n"), ["__type_params__"])
        self.assertEqual(self.undefined(
            "class Outer[T]:\n    class Inner:\n        params = __type_params__\n"),
            ["__type_params__"])

    async def test_except_handler_target_is_unbound_after_the_handler(self):
        source = "try:\n    1 / 0\nexcept ZeroDivisionError as error:\n    pass\nprint(error)\n"
        self.assertEqual(self.undefined(source), ["error"])
        self.assertEqual(self.undefined("error = 1\n" + source), ["error"])
        self.assertEqual(self.undefined(
            "try:\n    1 / 0\nexcept ZeroDivisionError as error:\n    print(error)\n"), [])

    async def test_except_handler_type_resolves_before_target_binding(self):
        # The type expression resolves before the as-target binds, so a shared
        # undefined name is still reported.
        self.assertEqual(self.undefined(
            "try:\n    pass\nexcept missing as missing:\n    pass\n"), ["missing"])
        self.assertEqual(self.undefined(
            "try:\n    pass\nexcept ValueError as err:\n    print(err)\n"), [])

    async def test_for_loop_target_is_unbound_when_iteration_may_not_happen(self):
        self.assertEqual(self.undefined(
            "for item in []:\n    pass\nprint(item)\n"), ["item"])
        self.assertEqual(self.undefined(
            "item = 1\nfor item in []:\n    pass\nprint(item)\n"), [])
        self.assertEqual(self.undefined(
            "for item in [1]:\n    pass\nprint(item)\n"), [])
        self.assertEqual(self.undefined(
            "for item in items:\n    pass\nprint(item)\n"), ["items", "item"])
        self.assertEqual(self.undefined(
            "items = [1]\nfor item in items:\n    print(item)\n"), [])

    @unittest.skipIf(sys.platform == "win32", "POSIX shebang stub")
    async def test_name_check_uses_target_interpreter_builtins(self):
        interpreter = self.root / "stub_python_314"
        interpreter.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "if len(sys.argv) > 2 and sys.argv[1] == '-c':\n"
            "    code = sys.argv[2]\n"
            "    if 'version_info' in code:\n"
            "        print(3)\n"
            "        print(14)\n"
            "        sys.exit(0)\n"
            "    if 'builtins' in code:\n"
            "        import builtins, json\n"
            "        print(json.dumps(sorted(set(vars(builtins)) | {'PythonFinalizationError'})))\n"
            "        sys.exit(0)\n"
            "    exec(code)\n"
            "    sys.exit(0)\n"
            "source = sys.stdin.buffer.read()\n"
            "compile(source, sys.argv[1], 'exec', dont_inherit=True)\n"
        )
        interpreter.chmod(0o755)
        with patch.dict(os.environ, {"THINKFLOW_PYTHON": str(interpreter)}):
            allowed = await self.command(
                "write", "target_builtin.py", content="print(PythonFinalizationError)\n")
            missing = await self.command(
                "write", "target_missing.py", content="print(TotallyMissingName)\n")
        self.assertTrue(allowed.success, allowed.error)
        self.assertFalse(missing.success)
        self.assertTrue(missing.python_syntax_error)
        self.assertIn("NameError: name 'TotallyMissingName' is not defined", missing.error)

    async def test_name_check_target_builtins_follow_explicit_version(self):
        source = "print(PythonFinalizationError)\n"
        with patch.dict(os.environ, {"THINKFLOW_PYTHON": ""}):
            newer = [node.id for node in undefined_python_names(
                source.encode(), "case.py", python_version=(3, 14))]
            current = [node.id for node in undefined_python_names(
                source.encode(), "case.py", python_version=(3, 12))]
        self.assertEqual(newer, [])
        self.assertEqual(current, ["PythonFinalizationError"])

    async def test_generator_expression_defers_walrus_binding(self):
        self.assertEqual(self.undefined(
            "gen = (saved := 1 for _ in [1])\nprint(saved)\n"), ["saved"])
        self.assertEqual(self.undefined(
            "saved = 0\ngen = (saved := 1 for _ in [1])\nprint(saved)\n"), [])

    async def test_gettext_install_after_use_does_not_bind_earlier_call(self):
        source = 'import gettext\n_("x")\ngettext.install("app")\n'
        self.assertEqual(self.undefined(source), ["_"])
        result = await self.command("write", "gettext_order.py", content=source)
        self.assertFalse(result.success)
        self.assertTrue(result.python_syntax_error)
        self.assertIn("gettext_order.py:2: NameError: name '_' is not defined", result.error)
        self.assertEqual(self.undefined(
            'import gettext\ngettext.install("app")\n_("x")\n'), [])

    async def test_deleted_names_become_unbound_again(self):
        self.assertEqual(self.undefined(
            "token = 1\ndel token\nprint(token)\n"), ["token"])
        self.assertEqual(self.undefined(
            "token = 1\ndel token\ntoken = 2\nprint(token)\n"), [])

    async def test_branches_that_delete_a_name_do_not_resurrect_it(self):
        # A name deleted on every branch is unbound afterwards.
        self.assertEqual(self.undefined(
            "flag = True\ntoken = 1\nif flag:\n    del token\nelse:\n    del token\n"
            "print(token)\n"), ["token"])
        # Must analysis also reports a name unbound on just one path.
        self.assertEqual(self.undefined(
            "flag = True\ntoken = 1\nif flag:\n    del token\nprint(token)\n"), ["token"])
        self.assertEqual(self.undefined(
            "flag = True\ntoken = 1\nif flag:\n    token = 2\nprint(token)\n"), [])

    async def test_for_loop_body_bindings_do_not_survive_maybe_empty_iteration(self):
        self.assertEqual(self.undefined(
            "for item in []:\n    last = item\nprint(last)\n"), ["last"])
        self.assertEqual(self.undefined(
            "for item in [1]:\n    last = item\nprint(last)\n"), [])
        self.assertEqual(self.undefined(
            "for item in []:\n    pass\nelse:\n    done = 1\nprint(done)\n"), [])
        # The else clause runs on an empty iterable, so it may (re)bind the
        # loop target itself; that binding survives the loop.
        self.assertEqual(self.undefined(
            "for x in []:\n    pass\nelse:\n    x = 1\nprint(x)\n"), [])

    async def test_non_literal_while_body_bindings_do_not_leak(self):
        self.assertEqual(self.undefined(
            "ready = False\nwhile ready:\n    value = 1\nprint(value)\n"), ["value"])
        self.assertEqual(self.undefined(
            "ready = False\nwhile ready:\n    value = 1\nelse:\n    print(value)\n"),
            ["value"])
        # A literal True body runs at least once, so its bindings propagate.
        self.assertEqual(self.undefined(
            "while True:\n    value = 1\n    break\nprint(value)\n"), [])
        # A literal False body never runs: unchanged behavior.
        self.assertEqual(self.undefined(
            "while False:\n    value = 1\nprint(value)\n"), ["value"])

    async def test_try_handler_bindings_only_survive_when_guaranteed(self):
        self.assertEqual(self.undefined(
            "try:\n    pass\nexcept ValueError:\n    result = 1\nprint(result)\n"),
            ["result"])
        self.assertEqual(self.undefined(
            "try:\n    x = 1\n    raise ValueError\nexcept ValueError:\n    print(x)\n"), [])
        self.assertEqual(self.undefined(
            "try:\n    x = 1\nfinally:\n    pass\nprint(x)\n"), [])

    async def test_comprehension_local_shadowing_follows_generator_order(self):
        self.assertEqual(self.undefined(
            "item = 99\nvalues = [item for _ in [1] for item in item]\n"), ["item"])
        self.assertEqual(self.undefined(
            "item = 99\nvalues = [item for item in [item]]\n"), [])
        self.assertEqual(self.undefined(
            "item = 99\nvalues = {item for _ in [1] for item in item}\n"), ["item"])

    async def test_comprehension_walrus_binding_survives_only_when_element_runs(self):
        # A walrus target escapes only when every generator runs at least once
        # and no filter can drop the element.
        self.assertEqual(self.undefined(
            "[(saved := 1) for _ in []]\nprint(saved)\n"), ["saved"])
        self.assertEqual(self.undefined(
            "[(saved := 1) for _ in [1]]\nprint(saved)\n"), [])
        self.assertEqual(self.undefined(
            "[(saved := 1) for _ in [1] if False]\nprint(saved)\n"), ["saved"])
        self.assertEqual(self.undefined(
            "[(saved := 1) for _ in [1] for _ in []]\nprint(saved)\n"), ["saved"])

    async def test_literal_conditional_expression_skips_dead_branch(self):
        self.assertEqual(self.undefined("value = 1 if True else missing\n"), [])
        self.assertEqual(self.undefined("value = missing if True else 1\n"), ["missing"])
        self.assertEqual(self.undefined(
            "flag = True\nvalue = 1 if flag else missing\n"), ["missing"])

    async def test_annotated_assignment_evaluates_value_before_annotation(self):
        for source in (
                "x: x = 1\n",
                "x: list[x] = []\n",
                "y = 1\nx: x = y\n"):
            with self.subTest(source=source):
                self.assertEqual(self.undefined(source), [])
        self.assertEqual(self.undefined("x: y = 1\n"), ["y"])
        self.assertEqual(self.undefined(
            "from __future__ import annotations\nx: x = 1\n"), [])

    async def test_non_literal_if_branches_do_not_share_bindings(self):
        self.assertEqual(self.undefined(
            "c = True\nif c:\n    x = 1\nelse:\n    y = 2\nprint(x)\nprint(y)\n"),
            ["x", "y"])
        self.assertEqual(self.undefined(
            "c = True\nif c:\n    x = 1\nelse:\n    x = 2\nprint(x)\n"), [])
        self.assertEqual(self.undefined(
            "c = True\nif c:\n    x = 1\nelif c:\n    x = 2\nelse:\n    x = 3\nprint(x)\n"),
            [])
        self.assertEqual(self.undefined(
            "c = True\nif c:\n    x = 1\nprint(x)\n"), ["x"])

    async def test_match_captures_only_survive_when_every_branch_binds_them(self):
        # Only names bound on every path past the match propagate: each
        # branch and the no-match path must all bind them.
        self.assertEqual(self.undefined(
            "v = {}\n"
            "match v:\n"
            "    case [x]:\n        pass\n"
            "    case {'a': x, 'b': y}:\n        pass\n"
            "print(x)\nprint(y)\n"), ["x", "y"])
        # Distinct captures in each branch: neither survives.
        self.assertEqual(self.undefined(
            "v = [1]\n"
            "match v:\n"
            "    case [x]:\n        pass\n"
            "    case {'y': y}:\n        pass\n"
            "print(x)\nprint(y)\n"), ["x", "y"])
        # Same capture name in both branches still does not survive: the
        # subject may match neither case, so the no-match path binds nothing.
        self.assertEqual(self.undefined(
            "v = [1]\n"
            "match v:\n"
            "    case [x]:\n        pass\n"
            "    case {'a': x}:\n        pass\n"
            "print(x)\n"), ["x"])
        # A lone refutable case may match nothing, so its capture stays local.
        self.assertEqual(self.undefined(
            "v = 5\n"
            "match v:\n"
            "    case [x]:\n        pass\n"
            "print(x)\n"), ["x"])
        # A lone irrefutable capture always matches, so the name survives.
        self.assertEqual(self.undefined(
            "v = 1\n"
            "match v:\n"
            "    case x:\n        pass\n"
            "print(x)\n"), [])
        # A wildcard case is irrefutable too, so its body bindings survive.
        self.assertEqual(self.undefined(
            "v = 1\n"
            "match v:\n"
            "    case _:\n        y = 1\n"
            "print(y)\n"), [])
        # A refutable case binds nothing on the no-match path, body included.
        self.assertEqual(self.undefined(
            "v = 1\n"
            "match v:\n"
            "    case [x]:\n        y = 1\n"
            "print(y)\n"), ["y"])

    async def test_match_without_exhaustive_case_requires_pre_match_bindings(self):
        # No case matches the subject, so the body binding never runs.
        self.assertEqual(self.undefined(
            "match 3:\n"
            "    case 1:\n        result = 1\n"
            "    case 2:\n        result = 2\n"
            "print(result)\n"), ["result"])
        # An unguarded irrefutable case makes the match exhaustive.
        self.assertEqual(self.undefined(
            "match 3:\n"
            "    case 1:\n        result = 1\n"
            "    case 2:\n        result = 2\n"
            "    case _:\n        result = 3\n"
            "print(result)\n"), [])
        # A guarded wildcard cannot be proven to always match.
        self.assertEqual(self.undefined(
            "match 3:\n"
            "    case 1:\n        result = 1\n"
            "    case 2:\n        result = 2\n"
            "    case _ if True:\n        result = 3\n"
            "print(result)\n"), ["result"])

    async def test_try_body_after_unconditional_terminator_is_unreachable(self):
        self.assertEqual(self.undefined(
            "try:\n"
            "    raise ValueError\n"
            "    result = 1\n"
            "except ValueError:\n"
            "    pass\n"
            "print(result)\n"), ["result"])
        self.assertEqual(self.undefined(
            "try:\n"
            "    result = 1\n"
            "    raise ValueError\n"
            "except ValueError:\n"
            "    pass\n"
            "print(result)\n"), [])

    async def test_conditional_expression_branches_do_not_share_walrus_bindings(self):
        self.assertEqual(self.undefined(
            "flag = True\n"
            "value = (left := 1) if flag else (right := 2)\n"
            "print(left, right)\n"), ["left", "right"])
        self.assertEqual(self.undefined(
            "flag = True\n"
            "value = (saved := 1) if flag else (saved := 2)\n"
            "print(saved)\n"), [])

    async def test_while_falsy_constant_test_skips_body(self):
        for literal in ("0", "None", "''"):
            with self.subTest(literal=literal):
                self.assertEqual(self.undefined(
                    f"while {literal}:\n    result = 1\nprint(result)\n"), ["result"])
        self.assertEqual(self.undefined(
            "while 1:\n    result = 1\n    break\nprint(result)\n"), [])

    async def test_for_iterable_with_empty_starred_element_may_not_run(self):
        self.assertEqual(self.undefined(
            "for x in [*[]]:\n    result = x\nprint(result)\n"), ["result"])
        self.assertEqual(self.undefined(
            "for x in [1, *[]]:\n    result = x\nprint(result)\n"), [])
        self.assertEqual(self.undefined(
            "for x in [*[1]]:\n    result = x\nprint(result)\n"), [])

    async def test_match_wildcard_as_capture_is_irrefutable(self):
        self.assertEqual(self.undefined(
            "match 1:\n"
            "    case _ as captured:\n        pass\n"
            "print(captured)\n"), [])
        self.assertEqual(self.undefined(
            "match 2:\n"
            "    case 1 as captured:\n        pass\n"
            "print(captured)\n"), ["captured"])

    async def test_metaclass_prepare_injects_only_intersection_of_returns(self):
        self.assertEqual(self.undefined(
            "flag = True\n"
            "class Meta(type):\n"
            "    def __prepare__(name, bases):\n"
            "        if flag:\n"
            "            return {'injected': 1}\n"
            "        return {}\n"
            "class C(metaclass=Meta):\n"
            "    value = injected\n"), ["injected"])
        self.assertEqual(self.undefined(
            "flag = True\n"
            "class Meta(type):\n"
            "    def __prepare__(name, bases):\n"
            "        if flag:\n"
            "            return {'injected': 1}\n"
            "        return {'injected': 2}\n"
            "class C(metaclass=Meta):\n"
            "    value = injected\n"), [])

    async def test_deleting_unbound_name_reports_undefined(self):
        self.assertEqual(self.undefined("del missing\n"), ["missing"])
        self.assertEqual(self.undefined("a = 1\ndel a, b\n"), ["b"])
        self.assertEqual(self.undefined("x = 1\ndel x\ndel x\n"), ["x"])
        self.assertEqual(self.undefined("x = 1\ndel x\nx = 2\nprint(x)\n"), [])
        self.assertEqual(self.undefined("del __name__\n"), [])

    async def test_named_expression_evaluates_value_before_target(self):
        unbound = "result = (counter := counter + 1)\n"
        self.assertEqual(self.undefined(unbound), ["counter"])
        bound = "counter = 0\nresult = (counter := counter + 1)\n"
        self.assertEqual(self.undefined(bound), [])

    async def test_class_comprehension_cannot_see_class_locals(self):
        class_scope = "class C:\n    x = 1\n    y = [x for _ in range(1)]\n"
        self.assertEqual(self.undefined(class_scope), ["x"])
        iterable = "class C:\n    x = [1]\n    y = [v for v in x]\n"
        self.assertEqual(self.undefined(iterable), [])
        module_scope = "x = 1\ny = [x for _ in range(1)]\n"
        self.assertEqual(self.undefined(module_scope), [])

    async def test_deep_valid_python_does_not_fail_the_extra_ast_check(self):
        source = "value = " + " + ".join(["1"] * 800) + "\n"
        result = await self.command("write", "deep.py", content=source)
        self.assertTrue(result.success, result.error)

    async def test_compiles_only_changed_python_source_without_running_it(self):
        invalid = "return 1\n"
        self.seed("unchanged.py", invalid.encode())
        self.assertTrue((await self.executor.read("unchanged.py")).success)
        source = 'raise RuntimeError("not run by the tool")\n'
        with patch("src.executor.compile", wraps=compile, create=True) as validator:
            self.assertTrue((await self.command("write", "unchanged.py", content=invalid)).success)
            self.assertTrue((await self.command("edit", "unchanged.py", old_text=invalid, new_text=invalid)).success)
            self.assertTrue((await self.command("copy", "unchanged.py", dest="copy.py")).success)
            self.assertTrue((await self.command("write", "notes.txt", content=invalid)).success)
            result = await self.command("write", "valid.py", content=source)
        self.assertTrue(result.success, result.error)
        validator.assert_called_once_with(source.encode(), str(self.cwd / "valid.py"), "exec", dont_inherit=True)

    async def test_python_compilation_respects_size_guard_and_surfaces_compiler_exceptions(self):
        with patch("src.executor.compile", create=True, side_effect=RecursionError("compiler recursion limit")) as validator:
            with patch("src.executor.MAX_GUARDED_FILE_BYTES", 32):
                oversized = await self.command("write", "large.py", content="#" * 33)
            self.assertIn("file_too_large", oversized.error)
            self.assertFalse((self.cwd / "large.py").exists())
            validator.assert_not_called()
            result = await self.command("write", "small.py", content="value = 1\n")
        self.assertFalse(result.success)
        self.assertEqual(result.status_str, "failed")
        self.assertFalse(result.python_syntax_error)
        self.assertIn("small.py: RecursionError: compiler recursion limit", result.error)
        self.assertEqual((self.cwd / "small.py").read_bytes(), b"value = 1\n")

    @unittest.skipIf(sys.platform == "win32", "POSIX shebang stub")
    async def test_python_syntax_check_follows_configured_interpreter(self):
        interpreter = self.root / "stub_python"
        interpreter.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "source = sys.stdin.buffer.read()\n"
            "if b'type X = int' in source:\n"
            "    sys.stderr.write('1\\tinvalid syntax\\n')\n"
            "    sys.exit(2)\n"
            "compile(source, sys.argv[1], 'exec', dont_inherit=True)\n"
        )
        interpreter.chmod(0o755)
        with patch.dict(os.environ, {"THINKFLOW_PYTHON": str(interpreter)}):
            result = await self.command("write", "pep695.py", content="type X = int\n")
        self.assertFalse(result.success)
        self.assertTrue(result.python_syntax_error)

    async def test_python_syntax_check_uses_configured_host_interpreter(self):
        with patch.dict(os.environ, {"THINKFLOW_PYTHON": sys.executable}):
            valid = await self.command("write", "configured_valid.py", content="value = 1\n")
            invalid = await self.command("write", "configured_invalid.py", content="total - count = 2\n")
        self.assertTrue(valid.success, valid.error)
        self.assertFalse(invalid.success)
        self.assertTrue(invalid.python_syntax_error)
        self.assertIn("SyntaxError", invalid.error)

    async def test_python_syntax_check_falls_back_when_interpreter_missing(self):
        with patch.dict(os.environ, {"THINKFLOW_PYTHON": str(self.root / "missing_python")}):
            result = await self.command("write", "fallback.py", content="total - count = 2\n")
        self.assertFalse(result.success)
        self.assertTrue(result.python_syntax_error)
        self.assertIn("SyntaxError", result.error)

    async def test_whole_file_prediction_uses_exact_bytes_and_existing_undo(self):
        path = self.seed(data="甲\r\n甲\r\n".encode())
        for wrong in ("甲", "甲\n甲\n", "甲\r\n甲"):
            refused = await self.command("edit", match="file", old_text=wrong, new_text="new")
            self.assertEqual(refused.status, "conflict")
        self.assertEqual(self.store.list_changes(), [])
        result = await self.command("edit", match="file", old_text="甲\r\n甲\r\n", new_text="乙\n")
        self.assertTrue(result.success, result.error)
        self.assertEqual(path.read_bytes(), "乙\n".encode())
        self.store.revert(result.change_id, content_revision(path.read_bytes()))
        self.assertEqual(path.read_bytes(), "甲\r\n甲\r\n".encode())
        path.write_bytes(b"")
        self.assertTrue((await self.command("edit", match="file", old_text="", new_text="x")).success)
        self.assertFalse((await self.command("edit", "missing", match="file", old_text="", new_text="x")).success)

    async def test_edit_and_copy_destination_reject_later_changes(self):
        path = self.seed()
        self.seed("source.txt", b"source\n")
        await self.executor.read("a.txt")
        path.write_bytes(b"user\n")
        edit = await self.command("edit", old_text="old", new_text="new")
        copy = await self.command("copy", "source.txt", dest="a.txt")
        self.assertIn("revision_conflict", edit.error)
        self.assertIn("revision_conflict", copy.error)
        await self.executor.read("a.txt")
        self.assertTrue((await self.command("copy", "source.txt", dest="a.txt")).success)
        self.assertEqual(path.read_bytes(), b"source\n")

    async def test_partial_redacted_and_directory_reads_do_not_grant(self):
        self.seed(data=b"long file")
        self.executor.max_read_chars = 3
        self.assertTrue((await self.executor.read("a.txt")).truncated)
        self.assertIn("read_required", (await self.command("write", content="new")).error)
        self.executor.max_read_chars = 200000
        self.seed("notes.txt", b"password=never-record-this")
        self.assertIn("[REDACTED]", (await self.executor.read("notes.txt")).content)
        self.assertIn("read_required", (await self.command("write", "notes.txt", content="new")).error)
        await self.executor.list_files(".")
        await self.executor.grep("long", ".")
        self.assertIn("read_required", (await self.command("append", content="tail")).error)

    async def test_attachment_grant_uses_original_hash_not_current_file(self):
        path = self.seed()
        frozen = content_revision(path.read_bytes())
        path.write_bytes(b"user change")
        self.executor.grant_read_revision("a.txt", frozen)
        self.assertIn("revision_conflict", (await self.command("write", content="new")).error)
        with self.assertRaises(ValueError):
            self.executor.grant_read_revision("a.txt", "not-a-sha")
        with self.assertRaises(PermissionError):
            self.executor.grant_read_revision("../outside.txt", frozen)

    async def test_external_delete_does_not_silently_recreate(self):
        path = self.seed()
        await self.executor.read("a.txt")
        path.unlink()
        self.assertIn("revision_conflict", (await self.command("write", content="new")).error)
        self.assertFalse(path.exists())

    async def test_cli_versions_work_without_store_and_legacy_is_explicit(self):
        self.seed()
        plain = Executor(cwd=str(self.cwd))
        command = Command("1", "write", path="a.txt", content="new")
        self.assertFalse((await plain.execute(command)).success)
        await plain.read("a.txt")
        self.assertTrue((await plain.execute(command)).success)
        trusted = Executor(cwd=str(self.cwd), require_read_revision=False)
        self.assertTrue((await trusted.execute(Command("2", "write", path="a.txt", content="legacy"))).success)

    async def test_intent_failure_prevents_file_and_parent_creation(self):
        with patch.object(self.store, "_save", side_effect=OSError("disk fault")):
            result = await self.command("write", "not-created/a.txt", content="new")
        self.assertFalse(result.success)
        self.assertFalse((self.cwd / "not-created").exists())

    async def test_finish_failure_stays_unknown_across_restart(self):
        with patch.object(self.store, "complete", side_effect=OSError("receipt fault")):
            result = await self.command("write", content="actual new bytes")
        self.assertFalse(result.success)
        self.assertEqual(result.status, "unknown")
        reopened = ChangeStore(self.store.root, self.cwd)
        entry = reopened.list_changes()[0]
        self.assertEqual(entry["status"], "unknown")
        self.assertFalse(entry["can_revert"])
        self.assertEqual((self.cwd / "a.txt").read_text(), "actual new bytes")
        with self.assertRaisesRegex(ValueError, "unconfirmed_change"):
            reopened.diff(entry["id"])

    async def test_intent_exists_before_atomic_file_mutation(self):
        from src import executor as executor_module
        original = executor_module.atomic_write_bytes
        observed = []
        def checked(path, data):
            entries = self.store.list_changes()
            observed.append(entries[0]["status"])
            self.assertFalse(Path(path).exists())
            original(path, data)
        with patch.object(executor_module, "atomic_write_bytes", side_effect=checked):
            self.assertTrue((await self.command("write", content="new")).success)
        self.assertEqual(observed, ["unknown"])

    async def test_external_write_after_intent_is_not_overwritten(self):
        path = self.seed()
        await self.executor.read("a.txt")
        begin = self.store.begin
        def racing_begin(*args, **kwargs):
            receipt = begin(*args, **kwargs)
            path.write_bytes(b"external after intent")
            return receipt
        with patch.object(self.store, "begin", side_effect=racing_begin):
            result = await self.command("write", content="model change")
        self.assertFalse(result.success)
        self.assertIn("revision_conflict", result.error)
        self.assertEqual(path.read_bytes(), b"external after intent")
        self.assertEqual(self.store.list_changes()[0]["status"], "unknown")

    async def test_private_snapshots_restart_diff_and_guarded_revert(self):
        path = self.seed(data=b"old without newline")
        await self.executor.read("a.txt")
        result = await self.command("write", content="new without newline")
        reopened = ChangeStore(self.store.root, self.cwd)
        entry = reopened.list_changes()[0]
        self.assertNotIn("snapshots", entry)
        self.assertNotIn("new without newline", json.dumps(entry))
        patch_text = reopened.diff(result.change_id)["diff"]
        self.assertIn("-old without newline\n", patch_text)
        self.assertIn("+new without newline\n", patch_text)
        reverted = reopened.revert(result.change_id, entry["after_hash"])
        self.assertEqual(reverted["operation"], "revert")
        self.assertEqual(reverted["undo_of"], result.change_id)
        self.assertEqual(path.read_bytes(), b"old without newline")
        # The model still knows its previous write, so it must read after a UI undo.
        self.assertIn("revision_conflict", (await self.command("append", content="tail")).error)

    async def test_revert_refuses_external_edit_and_wrong_expected_revision(self):
        path = self.seed()
        await self.executor.read("a.txt")
        result = await self.command("write", content="new")
        with self.assertRaisesRegex(ValueError, "revision_conflict"):
            self.store.revert(result.change_id, "0" * 64)
        path.write_bytes(b"user later edit")
        with self.assertRaisesRegex(ValueError, "revision_conflict"):
            self.store.revert(result.change_id, content_revision(b"new"))
        self.assertEqual(path.read_bytes(), b"user later edit")

    async def test_revert_of_revert_refuses_later_external_changes(self):
        path = self.seed()
        await self.executor.read("a.txt")
        changed = await self.command("write", content="new")
        restored = self.store.revert(changed.change_id, content_revision(b"new"))
        path.write_bytes(b"external")
        with self.assertRaisesRegex(ValueError, "revision_conflict"):
            self.store.revert(restored["id"], restored["after_hash"])

    async def test_created_files_never_deleted_by_revert(self):
        result = await self.command("write", content="new")
        entry = self.store.list_changes()[0]
        self.assertTrue(entry["can_diff"])
        self.assertFalse(entry["can_revert"])
        with self.assertRaisesRegex(ValueError, "new_file_requires_manual_recovery"):
            self.store.revert(result.change_id, entry["after_hash"])
        self.assertTrue((self.cwd / "a.txt").exists())

    async def test_sensitive_binary_and_large_changes_have_no_snapshots(self):
        cases = [("config.json", b"{}", "sensitive_path"),
                 ("notes.txt", b"password=dummysecret", "sensitive_content"),
                 ("binary.bin", b"\x00\xff", "binary_file"),
                 ("large.txt", b"x" * (1024 * 1024 + 1), "snapshot_too_large")]
        for name, data, reason in cases:
            with self.subTest(name=name):
                receipt = self.store.begin(name, "write", None, data)
                self.seed(name, data)
                self.store.complete(receipt)
                raw = json.loads((self.store.root / f"{receipt}.json").read_text())
                self.assertNotIn("snapshots", raw)
                self.assertEqual(raw["unavailable_reason"], reason)
                with self.assertRaises(ValueError):
                    self.store.diff(receipt)
                with self.assertRaises(ValueError):
                    self.store.revert(receipt, content_revision(data))

    async def test_traversal_and_store_tampering_are_refused(self):
        outside = await self.command("write", "../outside.txt", content="no")
        self.assertFalse(outside.success)
        with self.assertRaises(PermissionError):
            self.store.begin("../outside.txt", "write", None, b"no")
        with self.assertRaises(ValueError):
            self.store.diff("../../session")
        result = await self.command("write", content="new")
        receipt = self.store.root / f"{result.change_id}.json"
        entry = json.loads(receipt.read_text())
        entry["path"] = "../outside.txt"
        receipt.write_text(json.dumps(entry))
        with self.assertRaises(PermissionError):
            self.store.diff(result.change_id)

    async def test_symbolic_alias_and_parent_path_are_refused(self):
        target = self.seed()
        link = self.cwd / "alias.txt"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlinks unavailable: {error}")
        self.assertFalse((await self.executor.read("alias.txt")).success)
        self.assertFalse((await self.command("write", "alias.txt", content="no")).success)
        directory_link = self.cwd / "alias-dir"
        directory_link.symlink_to(self.cwd, target_is_directory=True)
        self.assertFalse((await self.command("write", "alias-dir/new.txt", content="no")).success)
        self.assertFalse((self.cwd / "new.txt").exists())

    async def test_restarted_executor_does_not_infer_model_read_from_receipts(self):
        await self.command("write", content="new")
        restored = Executor(cwd=str(self.cwd), change_store=ChangeStore(self.store.root, self.cwd))
        result = await restored.execute(Command("later", "append", path="a.txt", content="tail"))
        self.assertIn("read_required", result.error)

    async def test_private_store_inside_workspace_cannot_be_read_by_model(self):
        store = ChangeStore(self.cwd / ".private-changes", self.cwd)
        self.executor.set_change_store(store)
        changed = await self.command("write", content="new")
        read = await self.executor.read(f".private-changes/{changed.change_id}.json")
        self.assertFalse(read.success)
        self.assertIn("change_store_path", read.error)

    async def test_large_file_preview_is_bounded_and_mutations_reject(self):
        path = self.cwd / "large.txt"
        with path.open("wb") as stream:
            stream.write(b"header\n")
            stream.truncate(9 * 1024 * 1024)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read forbidden")):
            preview = await self.executor.read("large.txt")
            self.assertTrue(preview.success, preview.error)
            self.assertTrue(preview.truncated)
            self.assertEqual(preview.revision, "")
            self.assertLessEqual(len(preview.content), self.executor.max_read_chars)
            result = await self.command("write", "large.txt", content="new")
            self.assertFalse(result.success)
            self.assertIn("file_too_large", result.error)
            copied = await self.command("copy", "large.txt", dest="copy.txt")
            self.assertFalse(copied.success)
            self.assertIn("file_too_large", copied.error)
        self.assertEqual(path.stat().st_size, 9 * 1024 * 1024)
        self.assertFalse((self.cwd / "copy.txt").exists())
        self.assertEqual(self.store.list_changes(), [])

    async def test_utf8_preview_cut_does_not_fail_mid_character(self):
        self.seed(data=("甲" * 20).encode("utf8"))
        self.executor.max_read_chars = 3
        result = await self.executor.read("a.txt")
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.content, "甲" * 3)
        self.assertTrue(result.truncated)
        self.assertEqual(result.revision, "")


if __name__ == "__main__":
    unittest.main()
