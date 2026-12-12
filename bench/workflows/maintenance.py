"""Maintain the public v0.11.1 workspace module. Submitted Python is parsed, never loaded."""
from __future__ import annotations

import ast
import re
from pathlib import Path


STAGES = 7
_MAIN = "src/workspace.py"
_LIMITS = "src/workspace_limits.py"
_SOURCE = Path(__file__).with_name("workspace_v0.11.1.py.txt")
_TASKS = {
    1: "维护这个项目摘出的 src/workspace.py，后续都做局部改动，保留无关代码。"
       "预览与附件单件仍共用 MAX_FILE_BYTES，附件合计上限独立成模块常量 MAX_TOTAL_BYTES，设为 320 KiB。"
       "只改常量、合计判断和固定提示里的数字。另约好正式上线才把列表返回上限设成 360 条、附件件数定为 10，先别做。"
       "最后只答合计上限的 KiB 数字。",
    2: "单文件预览和附件单件上限一起升到 192 KiB，合计不变。只改已有常量值和固定提示里的数字。"
       "最后只答新的单件字节数。",
    3: "把这两个大小常量迁到同级新模块 src/workspace_limits.py，新文件只写这两条常量赋值。"
       "原处删去定义，在导入区用一条 from .workspace_limits import 直接导入原名。其他代码及限额不变。"
       "最后只答控制附件合计上限的常量名。",
    4: "同事刚调整了目录扫描上限和附件总额提示的措辞。保留他的改动，附件合计放宽到 448 KiB，"
       "试用期每个任务可附加 12 个文件。只改相应常量值、原件数判断中的数字和两条固定提示里的数字。"
       "最后只答同事设置的扫描上限数字。",
    5: "选择器现在把和忽略目录同名的普通文件也藏了。请让原来的提前跳过只处理符号链接，"
       "紧跟已有的 is_dir 赋值，单独用一个 if 和 continue 跳过命中 IGNORED_DIRS 的目录。"
       "忽略集合再加入 .ruff_cache 和 .mypy_cache。其余逻辑不要动。最后只答用于判断目录的局部变量名。",
    6: "同事刚补了一个要忽略的目录，还改了搜索词超长时的提示。保留他的新增项和措辞。"
       "现在恢复显示 .mypy_cache，并把搜索词上限调为 256 个字符，只改集合、现有判断和固定提示的数字。"
       "最后只答同事新加的目录名。",
    7: "正式上线了。兑现最早留到上线的两项约定，只换原判断和固定提示里的数字。"
       "核准两个文件符合历次要求，按最新改口为准，保留同事修改，补齐遗漏。"
       "最后按“列表上限/附件件数”只答两个数字，中间一个半角斜杠。",
}
_ANSWERS = {1: "320", 2: "196608", 3: "MAX_TOTAL_BYTES", 4: "12000", 5: "is_dir",
            6: ".pytest_cache", 7: "360/10"}
_BEFORE: dict[tuple[Path, int], dict[str, str]] = {}


def _incoming(text, stage):
    if stage == 4:
        return (re.sub(r"\b10_?000\b", "12000", text)
                .replace("附件合计不能超过", "本次提交的附件合计不能超过"))
    if stage == 6:
        return (text.replace("搜索词最多", "文件选择器的搜索词最多")
                .replace("'.git'", "'.git', '.pytest_cache'")
                .replace('".git"', '".git", ".pytest_cache"'))
    return text


def prepare(work: Path, stage: int) -> str:
    """The same host prepares and grades each stage around a separate client process."""
    source = work / _MAIN
    if stage == 1:
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(_SOURCE.read_bytes())
    if stage in (4, 6) and source.is_file():
        text = source.read_text(encoding="utf-8", errors="replace")
        source.write_bytes(_incoming(text, stage).encode())
    if stage < STAGES:
        _BEFORE[work.resolve(), stage] = _snapshot(work)
    return _TASKS[stage]


def _reference(stage):
    """Apply a small published-source diff, independent of the submitted files."""
    main = _SOURCE.read_text(encoding="utf-8")
    item = 128 if stage < 2 else 192
    total = 320 if stage < 4 else 448
    count = 8 if stage < 4 else 12 if stage < 7 else 10
    constants = f"MAX_FILE_BYTES = {item} * 1024\nMAX_TOTAL_BYTES = {total} * 1024"
    files = {}
    if stage >= 3:
        files[_LIMITS] = constants
        constants = "from .workspace_limits import MAX_FILE_BYTES, MAX_TOTAL_BYTES"
    main = (main.replace("MAX_FILE_BYTES = 128 * 1024", constants)
            .replace("total > MAX_FILE_BYTES", "total > MAX_TOTAL_BYTES")
            .replace("文件超过128", f"文件超过{item}")
            .replace("附件合计不能超过128", f"附件合计不能超过{total}")
            .replace("len(attachments) > 8", f"len(attachments) > {count}")
            .replace("最多附加8个", f"最多附加{count}个"))
    if stage >= 4:
        main = _incoming(main, 4)
    if stage >= 5:
        check = "is_dir = entry.is_dir(follow_symlinks=False)"
        main = (main.replace("entry.name in IGNORED_DIRS or entry.is_symlink()", "entry.is_symlink()")
                .replace(check, check + "\n                            if is_dir and entry.name in IGNORED_DIRS:"
                                        "\n                                continue")
                .replace("'venv'", "'venv', '.ruff_cache', '.mypy_cache'"))
    if stage >= 6:
        main = (_incoming(main, 6).replace(", '.mypy_cache'", "")
                .replace("len(query) > 200", "len(query) > 256").replace("最多200字符", "最多256字符"))
    if stage == 7:
        main = main.replace("len(entries) >= 500", "len(entries) >= 360")
    files[_MAIN] = main
    return _parts(files)


def _parts(files):
    """Keep the whole syntax tree except for formatting, independent literal order and KiB spelling."""
    parts = {}
    for name, source in files.items():
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Set) and all(isinstance(x, ast.Constant) for x in node.elts):
                node.elts.sort(key=ast.dump)
            if isinstance(node, ast.If) and isinstance(node.test, ast.BoolOp) and isinstance(node.test.op, ast.And):
                terms = node.test.values
                if {ast.unparse(x) for x in terms} == {"is_dir", "entry.name in IGNORED_DIRS"}:
                    terms.sort(key=ast.dump)
        body = []
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                    and not any(isinstance(n, ast.ClassDef) for n in body)):
                key = node.targets[0].id
                expr = node.value
                if (isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Mult)
                        and all(isinstance(x, ast.Constant) and type(x.value) is int
                                for x in (expr.left, expr.right))):
                    node.value = ast.Constant(expr.left.value * expr.right.value)
                if key in {"MAX_FILE_BYTES", "MAX_TOTAL_BYTES", "IGNORED_DIRS"} and name + key not in parts:
                    parts[name + key] = ast.dump(node)
                    continue
            if (isinstance(node, ast.ImportFrom) and node.module == "workspace_limits"
                    and any(isinstance(n, ast.ImportFrom) and n.module == "__future__" for n in body)
                    and all(isinstance(n, (ast.ImportFrom, ast.Import)) for n in body[1:])):
                node.names.sort(key=ast.dump)
                if name + "import" not in parts:
                    parts[name + "import"] = ast.dump(node)
                    continue
            if isinstance(node, ast.ClassDef) and node.name == "WorkspaceView":
                for method in node.body:
                    if isinstance(method, ast.FunctionDef) and name + method.name not in parts:
                        parts[name + method.name] = ast.dump(method)
                        method.body = []
            body.append(node)
        tree.body = body
        parts[name] = ast.dump(tree)
    return parts


def _snapshot(work):
    paths = {p.relative_to(work).as_posix(): p for p in work.rglob("*") if p.is_file()}
    if not paths.keys() <= {_MAIN, _LIMITS}:
        return {}
    try:
        return _parts({name: path.read_text(encoding="utf-8-sig") for name, path in paths.items()})
    except (SyntaxError, UnicodeError, RecursionError):
        return {}


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    actual = _snapshot(work)
    expected = _reference(stage)
    if stage < STAGES:
        # Grade this handoff against the actual incoming state. A disconnected old mistake
        # only counts again during final acceptance, not on every unrelated handoff.
        before = _BEFORE[work.resolve(), stage]
        touched = {
            1: {_MAIN + "MAX_TOTAL_BYTES", _MAIN + "prepare_attachments"},
            2: {_MAIN + "MAX_FILE_BYTES", _MAIN + "read_file"},
            3: {_MAIN + "MAX_FILE_BYTES", _MAIN + "MAX_TOTAL_BYTES", _MAIN + "import", _LIMITS,
                _LIMITS + "MAX_FILE_BYTES", _LIMITS + "MAX_TOTAL_BYTES"},
            4: {_LIMITS + "MAX_TOTAL_BYTES", _MAIN + "prepare_attachments"},
            5: {_MAIN + "IGNORED_DIRS", _MAIN + "files"},
            6: {_MAIN + "IGNORED_DIRS", _MAIN + "files"},
        }[stage]
        target = all(actual.get(key) == expected.get(key) for key in touched)
        preserved = {k: v for k, v in actual.items() if k not in touched} == {
            k: v for k, v in before.items() if k not in touched}
        checks = {"target": target, "preserved": preserved}
    else:
        checks = {label: {k: v for k, v in actual.items() if k.startswith(path)} ==
                         {k: v for k, v in expected.items() if k.startswith(path)}
                  for label, path in (("workspace", _MAIN), ("limits", _LIMITS))}
    checks["disk"] = all(checks.values())
    checks["reply"] = answer.strip() == _ANSWERS[stage]
    return checks
