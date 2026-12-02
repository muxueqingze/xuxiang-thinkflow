"""Conservative name validation for already compiled Python source."""

import ast
import builtins


_MODULE_NAMES = {
    "__annotations__", "__builtins__", "__cached__", "__doc__", "__file__",
    "__loader__", "__name__", "__package__", "__path__", "__spec__",
}
_DYNAMIC_NAMES = {"exec", "eval", "globals", "locals", "vars", "__builtins__"}
_RECEIVER_NAMES = {"self", "cls"}


class _ModuleNames(ast.NodeVisitor):
    def __init__(self, bound=(), *, check_class_bodies=False, eager_annotations=True):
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

    def visit_Name(self, node):
        if node.id in self.local_names:
            return
        if isinstance(node.ctx, ast.Store):
            self.bound.add(node.id)
        elif isinstance(node.ctx, ast.Load):
            self._record_load(node)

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
        if not node.type_params:
            self.visit(node.args)
        self.bound.add(node.name)
        if not self.in_class_body:
            self.definitions.append(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        in_class = self.in_class_body
        for expr in node.decorator_list:
            self.visit(expr)
        if not node.type_params:
            for expr in (*node.bases, *node.keywords):
                self.visit(expr)
        if self.check_class_bodies:
            self.in_class_body = True
            outer = self.bound
            self.bound = set(outer) | {"__module__", "__qualname__"}
            self.class_outer_bounds.append(outer)
            try:
                for statement in node.body:
                    self.visit(statement)
            finally:
                self.class_outer_bounds.pop()
                self.bound = outer
                self.in_class_body = in_class
        if not in_class:
            self.definitions.append(node)
        self.bound.add(node.name)

    def visit_If(self, node):
        test = node.test
        if isinstance(test, ast.Constant) and type(test.value) is bool:
            for statement in (node.body if test.value else node.orelse):
                self.visit(statement)
            return
        self.generic_visit(node)

    def visit_While(self, node):
        test = node.test
        if isinstance(test, ast.Constant) and test.value is False:
            for statement in node.orelse:
                self.visit(statement)
            return
        self.generic_visit(node)

    def visit_BoolOp(self, node):
        short_circuit = False if isinstance(node.op, ast.And) else True
        for value in node.values:
            if (isinstance(value, ast.Constant) and type(value.value) is bool
                    and value.value is short_circuit):
                break
            self.visit(value)

    def visit_For(self, node):
        self.visit(node.iter)
        self.visit(node.target)
        for statement in (*node.body, *node.orelse):
            self.visit(statement)

    visit_AsyncFor = visit_For

    def visit_Lambda(self, node):
        self.visit(node.args)

    def visit_arguments(self, node):
        for default in (*node.defaults, *node.kw_defaults):
            if default is not None:
                self.visit(default)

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
        if self.eager_annotations and node.annotation is not None:
            self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
            self.visit(node.target)
        elif isinstance(node.target, ast.Name):
            self.annotation_only.add(node.target.id)
        else:
            self.visit(node.target)

    def visit_NamedExpr(self, node):
        self.visit(node.value)
        self.visit(node.target)

    def visit_TypeAlias(self, node):
        self.visit(node.name)

    def visit_ExceptHandler(self, node):
        if node.name:
            self.bound.add(node.name)
        self.generic_visit(node)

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
        outer_names = self.local_names
        self.local_names = outer_names | {
            name.id for generator in node.generators for name in ast.walk(generator.target)
            if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store)
        }
        saved_bound = self.bound
        if self.in_class_body:
            self.bound = set(self.class_outer_bounds[-1])
        try:
            for index, generator in enumerate(node.generators):
                if index:
                    self.visit(generator.iter)
                self.visit(generator.target)
                for condition in generator.ifs:
                    self.visit(condition)
            if isinstance(node, ast.DictComp):
                self.visit(node.key)
                self.visit(node.value)
            else:
                self.visit(node.elt)
        finally:
            self.bound = saved_bound
            self.local_names = outer_names

    visit_SetComp = visit_DictComp = visit_ListComp

    def visit_GeneratorExp(self, node):
        self.visit(node.generators[0].iter)
        self.bound.update(expr.target.id for expr in ast.walk(node) if isinstance(expr, ast.NamedExpr))


class _BodyNames(_ModuleNames):
    def __init__(self, args=None):
        super().__init__()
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
        inner = _BodyNames(node.args)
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


def _receiver_names(method):
    return _RECEIVER_NAMES


def _undefined_method_names(module):
    pending = [(node, module.bound & _RECEIVER_NAMES, False) for node in module.definitions]
    global_bindings = set()
    undefined = []
    while pending:
        node, outer_bound, in_class = pending.pop()
        is_class = isinstance(node, ast.ClassDef)
        names = _BodyNames(None if is_class else node.args)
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


def _installed_gettext_names(tree):
    """Names gettext installs into builtins (empty when it never installs).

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
    installed = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in install_names:
            names = _install_names(node, positional=False)
        elif isinstance(func, ast.Attribute) and func.attr == "install":
            owner = func.value
            if isinstance(owner, ast.Name) and owner.id in gettext_aliases:
                names = _install_names(node, positional=False)
            elif isinstance(owner, ast.Name) and owner.id in translation_objects:
                names = _install_names(node, positional=True)
            elif (isinstance(owner, ast.Call) and isinstance(owner.func, ast.Attribute)
                    and owner.func.attr == "translation"
                    and isinstance(owner.func.value, ast.Name)
                    and owner.func.value.id in gettext_aliases):
                names = _install_names(node, positional=True)
            else:
                continue
        else:
            continue
        if names is _DYNAMIC:
            return None
        installed.update(names)
    return installed


def undefined_python_names(source: bytes, filename: str) -> list[ast.Name]:
    tree = ast.parse(source, filename)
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
    names = _ModuleNames(
        set(vars(builtins)) | _MODULE_NAMES, check_class_bodies=True,
        eager_annotations=not deferred_annotations)
    installed = _installed_gettext_names(tree)
    if installed is None:
        return []
    names.bound.update(installed)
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
