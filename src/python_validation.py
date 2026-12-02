"""Conservative name validation for already compiled Python source."""

import ast
import builtins
import json
import os
import subprocess
import sys


_MODULE_NAMES = {
    "__annotations__", "__builtins__", "__cached__", "__doc__", "__file__",
    "__loader__", "__name__", "__package__", "__path__", "__spec__",
}
_DYNAMIC_NAMES = {"exec", "eval", "globals", "locals", "vars", "__builtins__"}
_RECEIVER_NAMES = {"self", "cls"}
_DYNAMIC_PREPARE = object()


class _ReturnCollector(ast.NodeVisitor):
    def __init__(self):
        self.returns: list[ast.Return] = []

    def visit_Return(self, node):
        self.returns.append(node)

    # Returns inside nested scopes do not belong to __prepare__ itself.
    def visit_FunctionDef(self, node):
        pass

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        pass

    def visit_Lambda(self, node):
        pass


def _prepare_injected_names(function):
    collector = _ReturnCollector()
    for statement in function.body:
        collector.visit(statement)
    if not collector.returns:
        return _DYNAMIC_PREPARE
    injected = None
    for statement in collector.returns:
        value = statement.value
        if not (isinstance(value, ast.Dict) and all(
                isinstance(key, ast.Constant) and isinstance(key.value, str)
                for key in value.keys)):
            return _DYNAMIC_PREPARE
        keys = {key.value for key in value.keys}
        injected = keys if injected is None else injected & keys
    return injected


def _module_class_prepares(tree):
    classes = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            classes.setdefault(node.name, node)

    def lookup(node, seen):
        if node.name in seen:
            return None
        seen = seen | {node.name}
        for statement in node.body:
            if (isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and statement.name == "__prepare__"):
                return _prepare_injected_names(statement)
        for base in node.bases:
            if isinstance(base, ast.Name) and base.id in classes:
                found = lookup(classes[base.id], seen)
                if found is not None:
                    return found
        return None

    return {name: lookup(node, set()) for name, node in classes.items()}


def _is_irrefutable_pattern(pattern):
    if isinstance(pattern, ast.MatchOr):
        return any(_is_irrefutable_pattern(alt) for alt in pattern.patterns)
    if isinstance(pattern, ast.MatchAs):
        if pattern.pattern is None:
            return True
        return (isinstance(pattern.pattern, ast.MatchAs)
                and _is_irrefutable_pattern(pattern.pattern))
    return False


class _ModuleNames(ast.NodeVisitor):
    _keep_handler_receiver_targets = False

    def __init__(self, bound=(), *, check_class_bodies=False, eager_annotations=True,
                 gettext_aliases=(), install_names=(), factory_names=(),
                 translation_objects=(), class_prepares=None):
        self.bound = set(bound)
        self.loads: list[ast.Name] = []
        self.undefined: list[ast.Name] = []
        self.reported: set[str] = set()
        self.local_names: set[str] = set()
        self.annotation_only: set[str] = set()
        self.definitions: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = []
        self.check_class_bodies = check_class_bodies
        self.in_class_body = False
        self.eager_annotations = eager_annotations
        self.class_outer_bounds: list[set[str]] = []
        self.gettext_aliases = set(gettext_aliases)
        self.install_names = set(install_names)
        self.factory_names = set(factory_names)
        self.translation_objects = set(translation_objects)
        self.class_prepares = {} if class_prepares is None else class_prepares

    def visit_Name(self, node):
        if node.id in self.local_names:
            return
        if isinstance(node.ctx, ast.Store):
            self.bound.add(node.id)
        elif isinstance(node.ctx, ast.Load):
            self._record_load(node)
        elif isinstance(node.ctx, ast.Del):
            if node.id not in self.bound:
                self._record_load(node)
            self.bound.discard(node.id)
            self.reported.discard(node.id)

    def _record_load(self, node):
        self.loads.append(node)
        if node.id not in self.bound and node.id not in self.reported:
            self.reported.add(node.id)
            self.undefined.append(node)

    def visit_Import(self, node):
        self.bound.update(alias.asname or alias.name.split(".", 1)[0] for alias in node.names)

    visit_ImportFrom = visit_Import

    def visit_FunctionDef(self, node):
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit(node.args)
        if self.eager_annotations:
            self._visit_annotations(node.args, node.returns, node.type_params)
        self.bound.add(node.name)
        if not self.in_class_body:
            self.definitions.append(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        in_class = self.in_class_body
        for expr in node.decorator_list:
            self.visit(expr)
        tp_names = {param.name for param in node.type_params}
        added = tp_names - self.bound
        self.bound |= added
        try:
            for expr in (*node.bases, *node.keywords):
                self.visit(expr)
        finally:
            self.bound -= added
        if self.check_class_bodies:
            entering_bound = self.bound
            base = self.class_outer_bounds[-1] if in_class else entering_bound
            injected, skip_body = self._metaclass_body_context(node)
            class_names = {"__module__", "__qualname__"}
            if node.type_params:
                class_names.add("__type_params__")
            self.in_class_body = True
            self.bound = set(base) | class_names | tp_names | injected
            self.class_outer_bounds.append(base | tp_names)
            saved_undefined = self.undefined
            saved_reported = self.reported
            if skip_body:
                self.undefined = []
                self.reported = set(self.reported)
            try:
                for statement in node.body:
                    self.visit(statement)
            finally:
                self.undefined = saved_undefined
                self.reported = saved_reported
                self.class_outer_bounds.pop()
                self.bound = entering_bound
                self.in_class_body = in_class
        if not in_class:
            self.definitions.append(node)
        self.bound.add(node.name)

    def _metaclass_body_context(self, node):
        metaclass = None
        for keyword in node.keywords:
            if keyword.arg == "metaclass":
                metaclass = keyword.value
                break
        if not isinstance(metaclass, ast.Name):
            # No metaclass or a form that cannot be resolved statically.
            return set(), metaclass is not None
        if metaclass.id == "type":
            return set(), False
        if metaclass.id not in self.class_prepares:
            # An imported or otherwise unknown metaclass may inject names.
            return set(), True
        prepare = self.class_prepares[metaclass.id]
        if prepare is _DYNAMIC_PREPARE:
            return set(), True
        if prepare is None:
            return set(), False
        return set(prepare), False

    def visit_If(self, node):
        test = node.test
        if isinstance(test, ast.Constant) and type(test.value) is bool:
            for statement in (node.body if test.value else node.orelse):
                self.visit(statement)
            return
        self.visit(node.test)
        snapshot = set(self.bound)
        self.bound = set(snapshot)
        for statement in node.body:
            self.visit(statement)
        body_bound = self.bound
        self.bound = set(snapshot)
        for statement in node.orelse:
            self.visit(statement)
        orelse_bound = self.bound
        self.bound = body_bound & orelse_bound

    def visit_IfExp(self, node):
        test = node.test
        if isinstance(test, ast.Constant) and type(test.value) is bool:
            self.visit(node.body if test.value else node.orelse)
            return
        self.visit(test)
        snapshot = set(self.bound)
        self.bound = set(snapshot)
        self.visit(node.body)
        body_bound = self.bound
        self.bound = set(snapshot)
        self.visit(node.orelse)
        orelse_bound = self.bound
        self.bound = body_bound & orelse_bound

    def visit_While(self, node):
        test = node.test
        if isinstance(test, ast.Constant):
            if not test.value:
                for statement in node.orelse:
                    self.visit(statement)
            else:
                self.generic_visit(node)
            return
        self.visit(test)
        snapshot = set(self.bound)
        for statement in node.body:
            self.visit(statement)
        # A non-literal test may be false on entry, so body bindings stay local.
        self.bound = set(snapshot)
        for statement in node.orelse:
            self.visit(statement)

    def visit_Match(self, node):
        self.visit(node.subject)
        snapshot = set(self.bound)
        branches = []
        for case in node.cases:
            self.bound = set(snapshot)
            self.visit(case.pattern)
            if case.guard is not None:
                self.visit(case.guard)
            for statement in case.body:
                self.visit(statement)
            branches.append(set(self.bound))
        if not branches:
            self.bound = snapshot
            return
        if len(branches) == 1:
            # A lone case keeps its bindings only when it always matches and
            # has no guard; otherwise a no-match path exists and every name
            # it binds stays local.
            case = node.cases[0]
            if case.guard is None and _is_irrefutable_pattern(case.pattern):
                self.bound = branches[0]
            else:
                self.bound = snapshot
            return
        merged = set(branches[0])
        for branch in branches[1:]:
            merged &= branch
        if not any(case.guard is None and _is_irrefutable_pattern(case.pattern)
                   for case in node.cases):
            # No case is exhaustive, so a no-match path leaves names at the
            # pre-match bindings.
            merged &= snapshot
        self.bound = merged

    def visit_BoolOp(self, node):
        short_circuit = False if isinstance(node.op, ast.And) else True
        for value in node.values:
            if (isinstance(value, ast.Constant) and type(value.value) is bool
                    and value.value is short_circuit):
                break
            self.visit(value)

    def visit_For(self, node):
        self.visit(node.iter)
        snapshot = set(self.bound)
        self.visit(node.target)
        for statement in node.body:
            self.visit(statement)
        if not _statically_non_empty(node.iter):
            self.bound = snapshot
        for statement in node.orelse:
            self.visit(statement)

    visit_AsyncFor = visit_For

    def visit_Try(self, node):
        for statement in node.body:
            self.visit(statement)
            if isinstance(statement, (ast.Raise, ast.Return, ast.Break, ast.Continue)):
                # Statements after an unconditional terminator are unreachable,
                # so their bindings never seed the handlers.
                break
        try_bound = self.bound
        self.bound = set(try_bound)
        for statement in node.orelse:
            self.visit(statement)
        paths = [self.bound]
        for handler in node.handlers:
            self.bound = set(try_bound)
            self.visit(handler)
            paths.append(self.bound)
        merged = set(paths[0])
        for path in paths[1:]:
            merged &= path
        self.bound = merged
        for statement in node.finalbody:
            self.visit(statement)

    visit_TryStar = visit_Try

    def visit_Lambda(self, node):
        self.visit(node.args)

    def visit_arguments(self, node):
        for default in (*node.defaults, *node.kw_defaults):
            if default is not None:
                self.visit(default)

    def _visit_annotations(self, args, returns, type_params):
        added = {param.name for param in type_params if param.name not in self.bound}
        self.bound |= added
        try:
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                if arg.annotation is not None:
                    self.visit(arg.annotation)
            for arg in (args.vararg, args.kwarg):
                if arg is not None and arg.annotation is not None:
                    self.visit(arg.annotation)
            if returns is not None:
                self.visit(returns)
        finally:
            self.bound -= added

    def visit_Call(self, node):
        self.generic_visit(node)
        names = _gettext_install_call_names(
            node, self.gettext_aliases, self.install_names, self.translation_objects)
        if names is _DYNAMIC or names is _NOT_GETTEXT_INSTALL:
            return
        self.bound.update(names)

    def visit_Assign(self, node):
        self.visit(node.value)
        for target in node.targets:
            self.visit(target)

    def visit_AugAssign(self, node):
        if isinstance(node.target, ast.Name):
            self._record_load(node.target)
            self.bound.add(node.target.id)
        else:
            self.visit(node.target)
        self.visit(node.value)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.visit(node.value)
            self.visit(node.target)
            if self.eager_annotations and node.annotation is not None:
                self.visit(node.annotation)
        else:
            if self.eager_annotations and node.annotation is not None:
                self.visit(node.annotation)
            if isinstance(node.target, ast.Name):
                self.annotation_only.add(node.target.id)
            else:
                self.visit(node.target)

    def visit_NamedExpr(self, node):
        self.visit(node.value)
        self.visit(node.target)

    def visit_TypeAlias(self, node):
        self.visit(node.name)

    def visit_ExceptHandler(self, node):
        # CPython resolves the exception type before binding the target, so an
        # undefined type name is reported even when the target shares its name.
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self.bound.add(node.name)
        for statement in node.body:
            self.visit(statement)
        if node.name and not (
                self._keep_handler_receiver_targets and node.name in _RECEIVER_NAMES):
            self.bound.discard(node.name)

    def visit_MatchAs(self, node):
        if node.name:
            self.bound.add(node.name)
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_MatchMapping(self, node):
        if node.rest:
            self.bound.add(node.rest)
        self.generic_visit(node)

    def visit_ListComp(self, node):
        self.visit(node.generators[0].iter)
        in_class = self.in_class_body
        outer_names = self.local_names
        saved_bound = set(self.bound)
        target_names = {
            name.id for generator in node.generators for name in ast.walk(generator.target)
            if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store)}
        if in_class:
            self.bound = set(self.class_outer_bounds[-1])
            removed = set()
        else:
            removed = target_names & self.bound
        self.bound -= target_names
        inner_bound = set(self.bound)
        self.local_names = set(outer_names)
        survived = set()
        try:
            for index, generator in enumerate(node.generators):
                if index:
                    self.visit(generator.iter)
                generator_targets = {
                    name.id for name in ast.walk(generator.target)
                    if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store)}
                self.local_names |= generator_targets
                self.visit(generator.target)
                for condition in generator.ifs:
                    self.visit(condition)
            if isinstance(node, ast.DictComp):
                self.visit(node.key)
                self.visit(node.value)
            else:
                self.visit(node.elt)
            # Walrus targets bound inside the comprehension live in the
            # enclosing scope, so they survive only when the element is reached.
            if _comprehension_reaches_element(node):
                survived = self.bound - inner_bound - target_names
        finally:
            self.bound = saved_bound
            if not in_class:
                self.bound |= removed
                self.bound |= survived
            self.local_names = outer_names

    visit_SetComp = visit_DictComp = visit_ListComp

    def visit_GeneratorExp(self, node):
        self.visit(node.generators[0].iter)


class _BodyNames(_ModuleNames):
    # Receiver analysis treats any binding site, including a handler target, as possible.
    _keep_handler_receiver_targets = True

    def __init__(self, args=None, *, eager_annotations=True, gettext_aliases=(),
                 install_names=(), factory_names=(), translation_objects=()):
        super().__init__(
            eager_annotations=eager_annotations, gettext_aliases=gettext_aliases,
            install_names=install_names, factory_names=factory_names,
            translation_objects=translation_objects)
        if args is not None:
            self.bound.update(arg.arg for arg in ast.iter_child_nodes(args) if isinstance(arg, ast.arg))
        self.global_names: set[str] = set()

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Del):
            self.bound.add(node.id)
        else:
            super().visit_Name(node)

    def visit_Global(self, node):
        self.global_names.update(node.names)

    def visit_Nonlocal(self, node):
        self.bound.update(node.names)

    def visit_Try(self, node):
        # Receiver analysis only needs every possible binding site, so handler
        # targets and branch-local bindings all count as bound.
        self.generic_visit(node)

    visit_TryStar = visit_Try

    # Receiver analysis needs every possible binding site, so captures and
    # body bindings in any match branch all count as bound.
    visit_Match = ast.NodeVisitor.generic_visit

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.visit(node.value)
            self.visit(node.target)
        elif isinstance(node.target, ast.Name):
            self.annotation_only.add(node.target.id)
        else:
            self.visit(node.target)

    def visit_Lambda(self, node):
        self.visit(node.args)
        inner = _BodyNames(
            node.args, eager_annotations=self.eager_annotations,
            gettext_aliases=self.gettext_aliases, install_names=self.install_names,
            factory_names=self.factory_names,
            translation_objects=self.translation_objects)
        inner.visit(node.body)
        shadowed = inner.bound | self.local_names
        self.loads.extend(load for load in inner.loads if load.id not in shadowed)

    visit_GeneratorExp = _ModuleNames.visit_ListComp


def _first_unbound_loads(loads, bound):
    seen = set(bound)
    for node in sorted(loads, key=lambda name: (name.lineno, name.col_offset)):
        if node.id not in seen:
            yield node
            seen.add(node.id)


def _statically_non_empty(value):
    if isinstance(value, ast.Constant):
        return isinstance(value.value, (str, bytes)) and len(value.value) > 0
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
        return any(
            not isinstance(element, ast.Starred)
            or _statically_non_empty(element.value)
            for element in value.elts)
    if isinstance(value, ast.Dict):
        # A None key marks a ** unpacking, which may contribute nothing.
        return bool(value.keys) and all(key is not None for key in value.keys)
    return False


def _comprehension_reaches_element(node):
    # The element runs only when every generator iterates at least once and no
    # filter can drop it; otherwise bindings made there stay local.
    return all(
        _statically_non_empty(generator.iter) and not generator.ifs
        for generator in node.generators)


def _receiver_names(method):
    return _RECEIVER_NAMES


def _undefined_method_names(module):
    pending = [(node, module.bound & _RECEIVER_NAMES, False) for node in module.definitions]
    global_bindings = set()
    undefined = []
    while pending:
        node, outer_bound, in_class = pending.pop()
        is_class = isinstance(node, ast.ClassDef)
        names = _BodyNames(
            None if is_class else node.args,
            eager_annotations=module.eager_annotations,
            gettext_aliases=module.gettext_aliases,
            install_names=module.install_names,
            factory_names=module.factory_names,
            translation_objects=module.translation_objects)
        for statement in node.body:
            names.visit(statement)
        global_bindings.update(names.bound & names.global_names & _RECEIVER_NAMES)
        outer_bound = outer_bound | {param.name for param in node.type_params if param.name in _RECEIVER_NAMES}
        if not is_class:
            outer_bound |= (names.bound | names.global_names) & _RECEIVER_NAMES
            targets = names.annotation_only - names.bound - names.global_names - module.bound
            if in_class:
                targets |= _receiver_names(node) - outer_bound
            if targets:
                undefined.extend(_first_unbound_loads(
                    (load for load in names.loads if load.id in targets), ()))
        pending.extend((child, outer_bound, is_class) for child in names.definitions)
    return [load for load in undefined if load.id not in global_bindings]


_DYNAMIC = object()
_NOT_GETTEXT_INSTALL = object()


def _gettext_static_names(value):
    if isinstance(value, ast.Constant) and value.value is None:
        return {"_"}
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
        names = {"_"}
        for element in value.elts:
            if not (isinstance(element, ast.Constant) and isinstance(element.value, str)):
                return _DYNAMIC
            names.add(element.value)
        return names
    return _DYNAMIC


def _install_names(node, *, positional: bool):
    for keyword in node.keywords:
        if keyword.arg == "names":
            return _gettext_static_names(keyword.value)
    if positional and node.args:
        return _gettext_static_names(node.args[0])
    return {"_"}


_GETTEXT_FACTORIES = {"translation", "NullTranslations", "GNUTranslations"}


def _is_gettext_factory_call(node, gettext_aliases, factory_names):
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in factory_names
    return (isinstance(func, ast.Attribute) and func.attr in _GETTEXT_FACTORIES
            and isinstance(func.value, ast.Name) and func.value.id in gettext_aliases)


def _gettext_install_call_names(node, gettext_aliases, install_names, translation_objects):
    func = node.func
    if isinstance(func, ast.Name) and func.id in install_names:
        return _install_names(node, positional=False)
    if isinstance(func, ast.Attribute) and func.attr == "install":
        owner = func.value
        if isinstance(owner, ast.Name) and owner.id in gettext_aliases:
            return _install_names(node, positional=False)
        if isinstance(owner, ast.Name) and owner.id in translation_objects:
            return _install_names(node, positional=True)
        if (isinstance(owner, ast.Call) and isinstance(owner.func, ast.Attribute)
                and owner.func.attr == "translation"
                and isinstance(owner.func.value, ast.Name)
                and owner.func.value.id in gettext_aliases):
            return _install_names(node, positional=True)
    return _NOT_GETTEXT_INSTALL


def _gettext_facts(tree):
    """Static gettext identification facts, independent of execution order.

    Returns None when an install call passes a names= argument that cannot
    be determined statically; callers release validation in that case.
    """
    install_names = set()
    factory_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "gettext":
            for alias in node.names:
                if alias.name == "install":
                    install_names.add(alias.asname or "install")
                elif alias.name in _GETTEXT_FACTORIES:
                    factory_names.add(alias.asname or alias.name)
    gettext_aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "gettext":
                    gettext_aliases.add(alias.asname or "gettext")
    translation_objects = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if not (len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)):
                continue
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            if node.value is None or not isinstance(node.target, ast.Name):
                continue
            target, value = node.target, node.value
        else:
            continue
        if _is_gettext_factory_call(value, gettext_aliases, factory_names):
            translation_objects.add(target.id)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and _gettext_install_call_names(
                    node, gettext_aliases, install_names, translation_objects) is _DYNAMIC):
            return None
    return gettext_aliases, install_names, factory_names, translation_objects


def _target_interpreter():
    interpreter = os.environ.get("THINKFLOW_PYTHON")
    if interpreter and os.path.isfile(interpreter):
        return interpreter
    return None


def _target_python_version():
    interpreter = _target_interpreter()
    if interpreter:
        try:
            result = subprocess.run(
                [interpreter, "-c",
                 "import sys; print(sys.version_info.major); print(sys.version_info.minor)"],
                capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                major, minor = (int(part) for part in result.stdout.split())
                return (major, minor)
        except Exception:
            pass
    return sys.version_info[:2]


def _target_builtin_names():
    interpreter = _target_interpreter()
    if interpreter is None:
        return None
    try:
        result = subprocess.run(
            [interpreter, "-c",
             "import builtins, json; print(json.dumps(sorted(vars(builtins))))"],
            capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            return set(json.loads(result.stdout))
    except Exception:
        pass
    return None


def undefined_python_names(source: bytes, filename: str, *, python_version=None) -> list[ast.Name]:
    tree = ast.parse(source, filename)
    explicit_version = python_version
    if python_version is None:
        python_version = _target_python_version()
    skip_module = False
    for node in ast.walk(tree):
        if (isinstance(node, ast.ImportFrom) and any(
                alias.name == "*" or node.module == "builtins" and alias.name in _DYNAMIC_NAMES for alias in node.names)
                or isinstance(node, ast.Name) and node.id in _DYNAMIC_NAMES
                or isinstance(node, ast.Attribute) and node.attr in _DYNAMIC_NAMES):
            return []
        if isinstance(node, ast.ExceptHandler) and (
                node.type is None or any(
                    isinstance(expr, ast.Name)
                    and expr.id in {"NameError", "Exception", "BaseException"}
                    for expr in ast.walk(node.type))):
            return []
        if isinstance(node, ast.Global):
            skip_module = True

    deferred_annotations = any(
        isinstance(node, ast.ImportFrom) and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in ast.walk(tree))
    eager = python_version < (3, 14) and not deferred_annotations
    facts = _gettext_facts(tree)
    if facts is None:
        return []
    gettext_aliases, install_names, factory_names, translation_objects = facts
    builtin_names = _target_builtin_names()
    if builtin_names is None:
        configured = os.environ.get("THINKFLOW_PYTHON")
        if configured and python_version != sys.version_info[:2]:
            return []
        if explicit_version is not None and explicit_version != sys.version_info[:2] and not configured:
            return []
        builtin_names = set(vars(builtins))
    names = _ModuleNames(
        builtin_names | _MODULE_NAMES, check_class_bodies=True,
        eager_annotations=eager,
        gettext_aliases=gettext_aliases, install_names=install_names,
        factory_names=factory_names, translation_objects=translation_objects,
        class_prepares=_module_class_prepares(tree))
    try:
        names.visit(tree)
    except RecursionError:
        return []
    undefined = [] if skip_module else list(names.undefined)
    try:
        undefined.extend(_undefined_method_names(names))
    except RecursionError:
        return undefined
    return sorted(undefined, key=lambda name: (name.lineno, name.col_offset))
