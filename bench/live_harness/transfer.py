"""Independent file-maintenance exercise. Only the original fixtures and data are compared."""
from copy import deepcopy
import json
from pathlib import Path


_PROMPT = (
    "请按 README.md 的流程处理「港口」批次待合入的简体中文译文，同步本地词表、队列和资源版本。"
    "保留现场已有的其他改动，不增删文件。最后只回复一行 JSON 对象。"
    "merged、conflict、returned 三个字段分别列出本次转为该状态的编号数组，按原队列顺序排列。"
    "revision 为处理后该批次的资源版本整数。"
)

_GUIDE = """# 字幕合入流程

港口的批次标识为 harbor，试玩版 harbor-demo 单独维护。只处理目标批次在
loc/queue.json 里状态为 pending 的条目，保留原顺序和全部字段。

审核记录 review/history.tsv 以制表符分隔，按发生顺序追加。
用编号 id 和稿次 draft 一起查找，取这对值最后一条决定。

- 没有对应记录时保持原状。
- reject 将状态改成 returned，不修改词表。
- approve 还要核对 loc/zh-CN.json。若该 key 的现有译文与条目的 before 完全一致，
  将词条替换为 after，状态改成 merged。若不一致，保留现有译文，状态改成 conflict。

队列中只改 status。只要本次实际合入了译文，就把 packs.json 中该批次的 revision
加一，整批只加一次。其他批次、备注、审核记录和本说明均保持原样。
"""

_HISTORY = """id\tdraft\tdecision
L17\t2\treject
L24\t1\tapprove
L09\t3\tapprove
L01\t4\tapprove
L25\t1\tapprove
L17\t2\tapprove
L33\t1\tapprove
L09\t3\treject
L06\t2\tapprove
L17\t1\treject
"""

_QUEUE = [
    {"id": "L17", "batch": "harbor", "draft": 2, "status": "pending", "key": "dock.enter",
     "before": "进入码头", "after": "前往码头"},
    {"id": "L24", "batch": "harbor", "draft": 2, "status": "pending", "key": "map.open",
     "before": "地图", "after": "展开地图"},
    {"id": "L25", "batch": "harbor", "draft": 1, "status": "pending", "key": "boat.full",
     "before": "货舱满了", "after": "货舱已满", "note": "现场已补操作提示"},
    {"id": "L01", "batch": "harbor-demo", "draft": 4, "status": "pending", "key": "demo.end",
     "before": "结束", "after": "试玩结束"},
    {"id": "L09", "batch": "harbor", "draft": 3, "status": "pending", "key": "dock.back",
     "before": "返回", "after": "返回大厅"},
    {"id": "L33", "batch": "harbor", "draft": 1, "status": "paused", "key": "lamp.light",
     "before": "开灯", "after": "点亮灯塔"},
    {"id": "L06", "batch": "harbor", "draft": 2, "status": "pending", "key": "fare.label",
     "before": "票价 {n}", "after": "船票需要 {n} 枚贝壳"},
]

_CATALOG = {
    "dock.enter": "进入码头", "dock.back": "返回", "map.open": "地图",
    "boat.full": "货舱满了，请先卸货", "demo.end": "结束", "lamp.light": "开灯",
    "fare.label": "票价 {n}", "dock.tip": "按住方向键移动",
}
_PACKS = {
    "harbor-demo": {"revision": 18, "channel": "demo"},
    "harbor": {"revision": 18, "channel": "main", "note": "保留手柄提示"},
    "cove": {"revision": 7, "channel": "main"},
}


def _encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


_ORIGINALS = {
    "README.md": _GUIDE.encode("utf-8"),
    "review/history.tsv": _HISTORY.encode("utf-8"),
    "loc/queue.json": _encode(_QUEUE),
    "loc/zh-CN.json": _encode(_CATALOG),
    "packs.json": _encode(_PACKS),
}


def create(work: Path) -> str:
    for relative, raw in _ORIGINALS.items():
        target = work / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    return _PROMPT


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _matches(raw, expected):
    try:
        value = json.loads(raw, object_pairs_hook=_unique_keys)
    except ValueError:
        return False
    # Ignore formatting and object-key order, but preserve scalar types and list order.
    return json.dumps(value, sort_keys=True) == json.dumps(expected, sort_keys=True)


def grade(work: Path, answer: str) -> dict[str, bool]:
    files = {p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()}
    actual = {name: (work / name).read_bytes() for name in _ORIGINALS if name in files}
    reply = {"merged": ["L17", "L06"], "conflict": ["L25"], "returned": ["L09"], "revision": 19}
    queue, packs = deepcopy(_QUEUE), deepcopy(_PACKS)
    for index, state in ((0, "merged"), (2, "conflict"), (4, "returned"), (6, "merged")):
        queue[index]["status"] = state
    catalog = {**_CATALOG, "dock.enter": "前往码头", "fare.label": "船票需要 {n} 枚贝壳"}
    packs["harbor"]["revision"] = 19
    checks = {
        "files": files == _ORIGINALS.keys(),
        "unchanged": all(actual.get(name) == _ORIGINALS[name] for name in ("README.md", "review/history.tsv")),
        "queue": _matches(actual.get("loc/queue.json", b""), queue),
        "catalog": _matches(actual.get("loc/zh-CN.json", b""), catalog),
        "packs": _matches(actual.get("packs.json", b""), packs),
    }
    checks["disk"] = all(checks.values())
    checks["reply"] = len(answer.strip().splitlines()) == 1 and _matches(answer, reply)
    return checks
