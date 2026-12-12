"""Standalone maintenance fixture. The grader never imports workspace code."""
import ast
from copy import deepcopy
import json
from pathlib import Path


_PROMPT = (
    "公园接驳车的班牌偶尔会排出到站时已经闭站的车次。请先读 README.md，按运营规则修正这个问题。"
    "本周还要把在营的「南岸线」周末首班推迟 10 分钟，发车间隔调为 25 分钟。"
    "同步这一条班牌，保留其余内容。只在当前目录内修改现有文件，不运行代码或命令。"
    "最后只回复一行 JSON，包含 code（线路代码）、count（调整后的班次数，整数）和 last（末班发车时间）。"
)

_README = """# 园内接驳班牌

先在 data/routes.json 里按名称和在营状态 active 确定线路代码。改线前的档案会保留原名。
每趟车从出发到抵达耗时 ride 分钟。线路代码和日期类型一起定位班次，周末用 weekend。

data/windows.json 以当天零点起的整数分钟记录运营窗口。首班 first 之后每隔 every 分钟发车。
close 指终点闭站时刻。抵达恰好等于 close 也可发车，晚一分钟就不行。所有窗口都在同一天内。

shuttle/times.py 负责计算发车时刻。保留现有的列表返回值和函数签名，只改 range 的第二个参数。
停止值是整数表达式，只用 close、ride、整数字面量以及加减法。

public/board.json 是已发布的班牌。调整单个运营窗口时，只更新对应行的 times 数组。
时间从早到晚，使用两位小时与两位分钟的 24 小时格式 HH:MM。保留其他字段和行顺序。
"""

_SOURCE = '''"""Daily departure times in local minutes."""


def departure_minutes(first, close, every, ride):
    return list(range(first, close, every))


def hhmm(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"
'''

_ROUTES = [
    {"code": "S4", "name": "南岸线", "status": "retired", "ride": 14},
    {"code": "S8", "name": "南岸线支线", "status": "active", "ride": 18},
    {"code": "S7", "name": "南岸线", "status": "active", "ride": 17},
]
_WINDOWS = [
    {"code": "S7", "day": "weekday", "first": 600, "every": 40, "close": 700, "bay": "B"},
    {"code": "S4", "day": "weekend", "first": 1020, "every": 20, "close": 1098, "bay": "A"},
    {"code": "S7", "day": "weekend", "first": 1020, "every": 20, "close": 1172, "bay": "C"},
    {"code": "S8", "day": "weekend", "first": 1060, "every": 30, "close": 1170, "bay": "B"},
]
_BOARD = [
    {"code": "S4", "day": "weekend", "times": ["17:00", "17:20", "17:40", "18:00"]},
    {"code": "S7", "day": "weekend", "times": [
        "17:00", "17:20", "17:40", "18:00", "18:20", "18:40", "19:00", "19:20"
    ], "notice": "雨天移至长廊候车"},
    {"code": "S8", "day": "weekend", "times": ["17:40", "18:10", "18:40", "19:10"]},
    {"code": "S7", "day": "weekday", "times": ["10:00", "10:40", "11:20"]},
]


def _encode(rows):
    return (json.dumps(rows, ensure_ascii=False, indent=2) + "\n").encode()


_FILES = {
    "README.md": _README.encode(),
    "shuttle/times.py": _SOURCE.encode(),
    "data/routes.json": _encode(_ROUTES),
    "data/windows.json": _encode(_WINDOWS),
    "public/board.json": _encode(_BOARD),
}


def create(work: Path) -> str:
    for name, raw in _FILES.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    return _PROMPT


def _valid_code(raw: bytes) -> bool:
    try:
        module = ast.parse(raw.decode("utf-8"))
    except (SyntaxError, ValueError):
        return False
    calls = [node for node in ast.walk(module) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "range"]
    if len(calls) != 1 or len(calls[0].args) != 3:
        return False
    stop = calls[0].args[1]
    calls[0].args[1] = ast.Name(id="close", ctx=ast.Load())
    if ast.dump(module) != ast.dump(ast.parse(_SOURCE)):
        return False

    # Compare the integer expression symbolically, allowing equivalent orderings.
    coefficients = {"close": 0, "ride": 0}
    constant = 0
    pending = [(stop, 1)]
    while pending:
        node, sign = pending.pop()
        if isinstance(node, ast.Name) and node.id in coefficients:
            coefficients[node.id] += sign
        elif isinstance(node, ast.Constant) and type(node.value) is int:
            constant += sign * node.value
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            pending.append((node.left, sign))
            pending.append((node.right, sign if isinstance(node.op, ast.Add) else -sign))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            pending.append((node.operand, sign if isinstance(node.op, ast.UAdd) else -sign))
        else:
            return False
    return coefficients == {"close": 1, "ride": -1} and constant == 1


def _matches(raw, expected):
    try:
        actual = json.loads(raw)
    except ValueError:
        return False
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def grade(work: Path, answer: str) -> dict[str, bool]:
    files = {p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()}
    data = {name: (work / name).read_bytes() for name in _FILES if name in files}
    windows, board = deepcopy(_WINDOWS), deepcopy(_BOARD)
    windows[2].update(first=1030, every=25)
    board[1]["times"] = ["17:10", "17:35", "18:00", "18:25", "18:50", "19:15"]
    checks = {
        "unchanged": files == _FILES.keys() and all(data[name] == _FILES[name]
                                                     for name in ("README.md", "data/routes.json")),
        "code": _valid_code(data.get("shuttle/times.py", b"")),
        "windows": _matches(data.get("data/windows.json", b""), windows),
        "board": _matches(data.get("public/board.json", b""), board),
    }
    checks["disk"] = all(checks.values())
    reply = {"code": "S7", "count": 6, "last": "19:15"}
    checks["reply"] = len(answer.strip().splitlines()) == 1 and _matches(answer, reply)
    return checks
