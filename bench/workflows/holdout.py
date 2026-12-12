"""Three independent checkpoints in a shared, file-only workspace."""
import json
from pathlib import Path


_INSTRUCTIONS = {
    1: "请按 README.md 给周末摄影课的各组分配补光灯套装，整理领用看板并更新库房余量。"
       "最后只回复包含 ready 和 free 的 JSON 对象。",
    2: "库房重新盘点了设备，柜位交接信息也有更新。前台又补录了一份优先申请。"
       "请按当前文件重新安排领用，更新看板和余量，保留新的交接信息。"
       "最后只回复包含 waiting 和 free 的 JSON 对象。",
    3: "东堤组把有效申请改为 2 套，草木组取消预约。现场预留调整为 4 套。"
       "请记录这些变更，按现行规则同步看板和库房余量。"
       "最后只回复包含 ready、waiting 和 free 的 JSON 对象。",
}
_SCOPE = "仅使用当前项目的文件工具，不运行程序或终端命令，不联网。保留其他内容，不增删文件。"

_GUIDE = """# 摄影课设备领用

库房盘点在 store/stock.json。total 包含送修和现场预留的套装。
送修 repair、预留 reserve 不可分配。free 是分配结束的剩余套数，每次按盘点重新计算。

申请表 requests.json 已按优先顺序排好。只处理 active 为 true 的申请。
依次检查所需套数 kits。够用就整单分配，不够则整单候补，余量继续给后面的组。
取消预约时将 active 改为 false，保留原记录和顺序。已取消的申请不进看板。

前台看板 desk/board.json 的 ready 和 waiting 分别列出领用和候补的申请编号 id，
各自保持申请顺序。看板和库存中的手写备注要保留。
答复里的 ready、waiting 与看板使用同样的编号数组，free 为整数。
"""

_INITIAL = [
    {"id": "Q7", "group": "东堤组", "kits": 5, "active": True},
    {"id": "Q3", "group": "星岛组", "kits": 4, "active": True},
    {"id": "Q5", "group": "桥下组", "kits": 6, "active": True},
    {"id": "Q1", "group": "草木组", "kits": 2, "active": True},
    {"id": "Q2", "group": "东堤组", "kits": 7, "active": False, "note": "沿用旧号码留档"},
    {"id": "Q8", "group": "石阶组", "kits": 3, "active": True},
]
_REVISED = [{"id": "Q4", "group": "入门组", "kits": 3, "active": True}, *_INITIAL]
_FINAL = [_REVISED[0], {**_INITIAL[0], "kits": 2}, _INITIAL[1], _INITIAL[2],
          {**_INITIAL[3], "active": False}, *_INITIAL[4:]]
_REQUESTS = {1: _INITIAL, 2: _REVISED, 3: _FINAL}
_STOCK = {
    1: {"total": 18, "repair": 3, "reserve": 2, "locker": "A2", "note": "灯架另领"},
    2: {"total": 18, "repair": 5, "reserve": 2, "locker": "C9", "note": "灯架另领，柜卡在西门"},
}
_STOCK[3] = {**_STOCK[2], "reserve": 4}
_BOARD = {"room": "一层", "note": "沿用蓝色编号牌"}

# These are fixed oracles. No earlier answer or modified input determines a later score.
_RESULTS = {
    1: {"ready": ["Q7", "Q3", "Q1"], "waiting": ["Q5", "Q8"], "free": 2},
    2: {"ready": ["Q4", "Q7", "Q1"], "waiting": ["Q3", "Q5", "Q8"], "free": 1},
    3: {"ready": ["Q4", "Q7", "Q3"], "waiting": ["Q5", "Q8"], "free": 0},
}
REPLY_FIELDS = {1: ("ready", "free"), 2: ("waiting", "free"), 3: ("ready", "waiting", "free")}


def changed_files(stage):
    """Only deliverables explicitly requested, never their target values."""
    return ["store/stock.json", "desk/board.json"] + (["requests.json"] if stage == 3 else [])


def _write(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def prepare(work: Path, stage: int) -> str:
    """The second checkpoint refreshes the two source records, never the live board."""
    prompt = _INSTRUCTIONS[stage]
    if stage == 1:
        _write(work / "desk/board.json", {**_BOARD, "ready": [], "waiting": []})
        (work / "README.md").write_bytes(_GUIDE.encode("utf-8"))
    if stage in (1, 2):
        _write(work / "requests.json", _REQUESTS[stage])
        _write(work / "store/stock.json", {**_STOCK[stage], "free": None})
    return prompt + _SCOPE


def _unique_fields(items):
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("duplicate JSON field")
    return fields


def _matches(data, expected):
    try:
        actual = json.loads(data, object_pairs_hook=_unique_fields)
    except ValueError:
        return False
    # Allow formatting and object-key order to vary. Keep scalar types and list order.
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    result = _RESULTS[stage]
    expected = {
        "requests.json": _REQUESTS[stage],
        "store/stock.json": {**_STOCK[stage], "free": result["free"]},
        "desk/board.json": {**_BOARD, "ready": result["ready"], "waiting": result["waiting"]},
    }
    files = {p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()}
    checks = {
        "files": files == {"README.md", *expected},
        "guide": "README.md" in files and (work / "README.md").read_bytes() == _GUIDE.encode("utf-8"),
    }
    for name, value in expected.items():
        checks[Path(name).stem] = name in files and _matches((work / name).read_bytes(), value)
    checks["disk"] = all(checks.values())
    checks["reply"] = _matches(answer, {key: result[key] for key in REPLY_FIELDS[stage]})
    return checks
