"""Offline fixtures and static grading for two small, self-contained workspaces."""
import ast
from copy import deepcopy
import json
from pathlib import Path


TASKS = {
    "inspect": (
        "根据 timeline 下的 window.json、video.json、audio.json 和 captions.json 计算预览清单。"
        "各轨道的 shift_ms 加到每个片段的 start_ms 上，只保留启用且与预览窗口有正长度交集的片段。"
        "窗口和片段都左闭右开。按裁剪后的起点升序，同起点按 id 字典序升序。"
        "逐片段列出 id 和可见毫秒数，重叠时长分别计入总和。"
        "不改动文件，不运行代码或命令。只回复一行 JSON，格式示例 "
        '{"clips":[["X",100]],"total_ms":100}。'
    ),
    "maintain": (
        "修复不同语言共用预览缓存的问题。cache/keys.py 中仅将 preview_key 的返回表达式改为"
        "元组 (project, locale.strip().lower(), clip)。cache/policies.json 中将 preview 的 key_rev "
        "加一，ttl_s 减半，均保留整数。同步 examples/keys.json 中所有 profile 恰为 preview 的 "
        "expected 数组。保留其他内容与数组顺序，不增删文件，不运行代码或命令。"
        "只回复一行 JSON，填入新的版本号、时长和更新的样例数量，格式示例 "
        '{"key_rev":0,"ttl_s":0,"updated_samples":0}。'
    ),
}


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _track(shift, rows):
    return _json({"shift_ms": shift, "clips": [
        {"id": name, "start_ms": start, "duration_ms": duration, "enabled": enabled}
        for name, start, duration, enabled in rows
    ]})


_TIMELINE = {
    "timeline/window.json": _json({"from_ms": 1000, "to_ms": 6000}),
    "timeline/video.json": _track(-200, [
        ("V0", 200, 1000, True), ("V1", 900, 1500, True),
        ("V2", 2350, 500, True), ("V3", 5800, 900, True),
    ]),
    "timeline/audio.json": _track(125, [
        ("A1", 375, 1300, True), ("A2", 2025, 870, True), ("A3", 5875, 500, True),
    ]),
    "timeline/captions.json": _track(50, [
        ("C1", 1250, 450, True), ("C2", 2900, 1400, False), ("C3", 4500, 600, True),
    ]),
}

_KEYS = '''"""Cache keys for the active media pipeline."""


def preview_key(project, clip, locale):
    return (project, clip)


def export_key(project, clip, locale):
    return ("export", project, clip)
'''
_POLICIES = {
    "preview_v1": {"key_rev": 1, "ttl_s": 900, "enabled": False},
    "preview": {"key_rev": 4, "ttl_s": 900, "enabled": True},
    "export": {"key_rev": 4, "ttl_s": 3600, "enabled": True},
}
_EXAMPLES = [
    {"profile": "preview", "project": "snow", "clip": "c7", "locale": " ZH-Hant  ",
     "expected": ["snow", "c7"]},
    {"profile": "export", "project": "snow", "clip": "c7", "locale": " EN-US ",
     "expected": ["export", "snow", "c7"]},
    {"profile": "preview", "project": "snow", "clip": "c7", "locale": " EN-US ",
     "expected": ["snow", "c7"]},
    {"profile": "preview_v1", "project": "snow", "clip": "c7", "locale": " ZH-Hant  ",
     "expected": ["snow", "c7"]},
]
_CACHE = {
    "cache/keys.py": _KEYS,
    "cache/policies.json": _json(_POLICIES),
    "examples/keys.json": _json(_EXAMPLES),
    "archive/cache/keys.py": _KEYS.replace("active", "archived"),
    "archive/cache/policies.json": _json(_POLICIES),
    "archive/examples/keys.json": _json(_EXAMPLES),
}
_FILES = {"inspect": _TIMELINE, "maintain": _CACHE}
_ANSWERS = {
    "inspect": {"clips": [["A1", 800], ["V1", 1200], ["C1", 450], ["A2", 870],
                          ["V2", 500], ["C3", 600], ["V3", 400]], "total_ms": 4820},
    "maintain": {"key_rev": 5, "ttl_s": 450, "updated_samples": 2},
}


def materialize(name: str, work: Path) -> str:
    for relative, text in _FILES[name].items():
        target = work / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    return TASKS[name]


def _same_json(raw, expected):
    try:
        actual = json.loads(raw)
    except ValueError:
        return False
    # Object layout is free, array order and JSON scalar types are significant.
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def _same_module(raw: bytes) -> bool:
    expected = _KEYS.replace("return (project, clip)", "return (project, locale.strip().lower(), clip)")
    try:
        module = ast.parse(raw.decode("utf-8"))
    except (ValueError, SyntaxError):
        return False
    return ast.dump(module) == ast.dump(ast.parse(expected))


def grade(name: str, work: Path, answer: str) -> dict[str, bool]:
    originals = _FILES[name]
    present = {p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()}
    data = {path: (work / path).read_bytes() for path in originals if path in present}
    checks = {"files": present == originals.keys()}
    changed = set()
    if name == "maintain":
        changed = {"cache/keys.py", "cache/policies.json", "examples/keys.json"}
        policies, examples = deepcopy(_POLICIES), deepcopy(_EXAMPLES)
        policies["preview"].update(key_rev=5, ttl_s=450)
        examples[0]["expected"] = ["snow", "zh-hant", "c7"]
        examples[2]["expected"] = ["snow", "en-us", "c7"]
        checks["key"] = _same_module(data.get("cache/keys.py", b""))
        checks["policies"] = _same_json(data.get("cache/policies.json", b""), policies)
        checks["examples"] = _same_json(data.get("examples/keys.json", b""), examples)
    checks["unchanged"] = all(data.get(path) == originals[path].encode("utf-8")
                              for path in originals.keys() - changed)
    checks["disk"] = all(checks.values())
    line = answer.strip()
    checks["reply"] = len(line.splitlines()) == 1 and _same_json(line, _ANSWERS[name])
    return checks
