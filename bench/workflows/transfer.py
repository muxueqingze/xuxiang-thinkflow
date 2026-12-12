"""A short, independent three-stage maintenance exercise."""
import json
from pathlib import Path


_GUIDE = """# 绘图器快捷键

settings/defaults.json 保存默认按键，settings/personal.json 保存个人覆盖。
每个命令优先采用个人覆盖；没有覆盖才用默认键。覆盖值 off 表示停用。
撤销覆盖时删掉个人按键表里的对应条目。

ui/shortcuts.json 是实际显示的帮助页。每次刷新都将 keys 更新为所有启用命令
及其生效按键的映射，不列停用项。保留其他字段和未要求更改的设置。
"""
_TASKS = {
    1: "按 README.md 维护绘图器。把网格命令 grid 的默认按键改为 Ctrl+H，刷新快捷键帮助。"
       "最后只回复 preview 的生效按键。",
    2: "同事刚换了个人键位和帮助页模板。请保留这两项更新，把 palette 的默认按键改为 Ctrl+Shift+P，"
       "按当前设置刷新快捷键帮助。最后只回复 grid 的生效按键。",
    3: "现在撤销 grid 和 palette 的个人覆盖，让这两个命令都回到当前默认键。"
       "保留其他个人设置并刷新快捷键帮助。最后只回复 palette 的生效按键。",
}
_SCOPE = "仅用项目内的文件工具，不运行命令、脚本或联网，不增删文件。"
_DEFAULT = {"preview": "F5", "grid": "Ctrl+G", "palette": "Ctrl+P", "snap": "Ctrl+L"}
_PERSONAL = {
    1: {"name": "日常", "keys": {"preview": "F6", "snap": "off"}},
    2: {"name": "画室", "keys": {"preview": "F8", "grid": "Ctrl+K", "snap": "Alt+S", "palette": "off"}},
    3: {"name": "画室", "keys": {"preview": "F8", "snap": "Alt+S"}},
}
_HELP = {
    1: {"title": "常用快捷键", "columns": 1},
    2: {"title": "画室快捷键", "columns": 2, "footer": "触屏用户可打开侧栏"},
}
_SHOWN = {
    1: {"preview": "F6", "grid": "Ctrl+H", "palette": "Ctrl+P"},
    2: {"preview": "F8", "grid": "Ctrl+K", "snap": "Alt+S"},
    3: {"preview": "F8", "grid": "Ctrl+H", "palette": "Ctrl+Shift+P", "snap": "Alt+S"},
}
_ANSWERS = {1: "F6", 2: "Ctrl+K", 3: "Ctrl+Shift+P"}


def _write(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def prepare(work: Path, stage: int) -> str:
    prompt = _TASKS[stage]
    if stage == 1:
        _write(work / "settings/defaults.json", {"layout": "desktop", "keys": _DEFAULT})
        (work / "README.md").write_bytes(_GUIDE.encode())
    if stage in (1, 2):
        # The external designer swaps the personal map and an empty help template.
        # The defaults file persists as actually edited in the previous process.
        _write(work / "settings/personal.json", _PERSONAL[stage])
        _write(work / "ui/shortcuts.json", {**_HELP[stage], "keys": {}})
    return prompt + _SCOPE


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate key")
    return fields


def _matches(path: Path, expected: dict) -> bool:
    try:
        value = json.loads(path.read_bytes(), object_pairs_hook=_unique)
    except ValueError:
        return False
    return json.dumps(value, sort_keys=True) == json.dumps(expected, sort_keys=True)


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    defaults = {**_DEFAULT, "grid": "Ctrl+H"}
    if stage >= 2:
        defaults["palette"] = "Ctrl+Shift+P"
    expected = {
        "settings/defaults.json": {"layout": "desktop", "keys": defaults},
        "settings/personal.json": _PERSONAL[stage],
        "ui/shortcuts.json": {**_HELP[1 if stage == 1 else 2], "keys": _SHOWN[stage]},
    }
    files = {p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()}
    checks = {
        "files": files == {"README.md", *expected},
        "guide": "README.md" in files and (work / "README.md").read_bytes() == _GUIDE.encode(),
    }
    for name, value in expected.items():
        checks[Path(name).stem] = name in files and _matches(work / name, value)
    checks["disk"] = all(checks.values())
    checks["reply"] = answer.strip().casefold() == _ANSWERS[stage].casefold()
    return checks
