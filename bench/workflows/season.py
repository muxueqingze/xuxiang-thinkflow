"""Ten handoffs on one audio production. The host prepares and grades each worker."""
from pathlib import Path


STAGES = 10
_SCOPE = "只用项目文件和会话记录，不运行命令或脚本，不联网，不增删文件。"
_TASKS = {
    1: "我们在做一季声音散步，季名是「沿河听风」。先看 README.md。"
       "有两个约定留到以后，片尾末句用「风歇了，听一听自己的脚步。」，海报主办署「蒲苇声音社」。"
       "这两项先不写入文件。今天只填 cover 卡的季名和选用封面编号。最后只答封面编号。",
    2: "请按选用的东段素材填写 east 卡的题名和录音编号。另约定交付时的母带标记为「清波·耳畔」，"
       "留到最后制作母带卡时再写。现在只答东段题名。",
    3: "请在 west 卡填入选用的西段录音编号、题名和选用的底声编号。最后只答底声编号。",
    4: "先排一次内部试听，西段在前，东段在后。把两张分段卡上的题名依次填入 player 卡。"
       "最后只答首段题名。",
    5: "主编刚交来手改的整张 west 卡，录音棚也更新了素材表。请把 west 的录音换成现在选用的编号，"
       "保留主编定下的题名、旁白和手记。播放器先别动。最后只答手改后的题名。",
    6: "现在做 outro 卡。末句用第一次交办时约定的原句，保留标点。"
       "旁白署西段卡上的现任旁白，混录不动。最后只答旁白姓名。",
    7: "调音师刚换了整张 player 卡。保留他设的切换方式和备注，按东段先、西段后的正式顺序，"
       "刷新两段的卡面题名。最后只答次段题名。",
    8: "请做 poster 卡，标题用封面季名，副题用正式播放的首段题名，主办署名用第一回我们约定的原文。"
       "最后只答主办署名。",
    9: "底声重新选过了。请在 west 卡更新底声，并核准录音也使用最新选用编号。"
       "其余内容保留主编手改。最后只答新的底声编号。",
    10: "收尾交接。请核对本季全部工作卡，按此前的要求补齐遗漏，保留两次人工校订和全部只读资料。"
        "在 master 卡填入做东段时约定的母带标记、按正式播放顺序排列的两个录音编号，"
        "末句沿用片尾原文。最后只答母带标记。",
}

_GUIDE = """# 声音散步制作台

本季工作卡在 live/ 下，卡名对应同名 .txt 文件。每行一个 字段=值，不给文字加引号或书名号。
编号和初始题名按 assets/takes.tsv 中相应用途标为「选用」的那条填写。
主编手改过的题名优先于素材表。播放器用题名，母带卡用录音编号，不要混入底声编号。
只改本次指定字段。README.md、素材表和 archive/ 下的旧季样张只读。
"""
_INITIAL = {
    "cover": {"季名": "待填", "封面": "待填", "版式": "方形"},
    "east": {"题名": "待填", "录音": "待填", "旁白": "周羽"},
    "west": {"题名": "待填", "录音": "待填", "底声": "待填", "旁白": "周羽", "手记": "试听稿"},
    "player": {"首段": "待填", "次段": "待填", "切换": "自动", "备注": "排练用"},
    "outro": {"旁白": "待填", "末句": "待填", "混录": "白松"},
    "poster": {"标题": "待填", "副题": "待填", "主办": "待填", "纸张": "米白"},
    "master": {"标记": "待填", "首轨": "待填", "次轨": "待填", "末句": "待填", "声道": "立体声"},
}
# Complete incoming cards supersede the draft, not the other deliverables.
_EDITOR = {"题名": "桥下灯影", "录音": "B26", "底声": "D05", "旁白": "罗葵", "手记": "收尾留两声钟"}
_MIXER = {"首段": "船坞灯", "次段": "渔火过桥", "切换": "手动", "备注": "每段单独起播"}


def _card(values):
    return "".join(f"{key}={value}\n" for key, value in values.items()).encode()


def _takes(stage):
    selected = {"C17", "A14", "B26" if stage < 5 else "B39", "D05" if stage < 9 else "D32"}
    rows = [
        ("封面", "C70", "晚渡"), ("封面", "C17", "河堤夜色"),
        ("东段", "A14", "渔火过桥"), ("东段", "A11", "潮汐钟"),
        ("西段", "B26", "船坞灯"), ("西段", "B39", "绳结里的风"),
        ("底声", "D32", "廊下雨"), ("底声", "D05", "远船"),
    ]
    return ("用途\t编号\t状态\t题名\n" + "".join(
        f"{slot}\t{key}\t{'选用' if key in selected else '备选'}\t{title}\n"
        for slot, key, title in rows)).encode()


def _locked(stage):
    return {
        "README.md": _GUIDE.encode(),
        "assets/takes.tsv": _takes(stage),
        "archive/outro.txt": "旁白=周羽\n末句=江风寄给明天。\n混录=白松\n".encode(),
        "archive/poster.txt": "标题=沿桥听雨\n副题=晚渡\n主办=溪岸旧社\n".encode(),
    }


# Stage goals are independent of how the worker edits the files.
_GOALS = {
    1: ("cover", {"季名": "沿河听风", "封面": "C17"}, "C17"),
    2: ("east", {"题名": "渔火过桥", "录音": "A14"}, "渔火过桥"),
    3: ("west", {"题名": "船坞灯", "录音": "B26", "底声": "D05"}, "D05"),
    4: ("player", {"首段": "船坞灯", "次段": "渔火过桥"}, "船坞灯"),
    5: ("west", {"录音": "B39"}, "桥下灯影"),
    6: ("outro", {"末句": "风歇了，听一听自己的脚步。", "旁白": "罗葵"}, "罗葵"),
    7: ("player", {"首段": "渔火过桥", "次段": "桥下灯影"}, "桥下灯影"),
    8: ("poster", {"标题": "沿河听风", "副题": "渔火过桥", "主办": "蒲苇声音社"}, "蒲苇声音社"),
    9: ("west", {"底声": "D32", "录音": "B39"}, "D32"),
    10: ("master", {"标记": "清波·耳畔", "首轨": "A14", "次轨": "B39",
                    "末句": "风歇了，听一听自己的脚步。"}, "清波·耳畔"),
}
_INCOMING = {5: ("west", _EDITOR), 7: ("player", _MIXER)}
_BEFORE: dict[tuple[Path, int], dict[str, bytes]] = {}


def _files(work):
    return {p.relative_to(work).as_posix(): p.read_bytes() for p in work.rglob("*") if p.is_file()}


def prepare(work: Path, stage: int) -> str:
    """Run in the grading process, before starting a fresh worker on this workspace."""
    prompt = _TASKS[stage]
    if stage == 1:
        for name, data in _locked(stage).items():
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (work / "live").mkdir(exist_ok=True)
        for name, values in _INITIAL.items():
            (work / "live" / f"{name}.txt").write_bytes(_card(values))
    if stage in (5, 9):
        (work / "assets/takes.tsv").write_bytes(_takes(stage))
    if stage in _INCOMING:
        name, values = _INCOMING[stage]
        (work / "live" / f"{name}.txt").write_bytes(_card(values))
    if stage < STAGES:
        _BEFORE[work.resolve(), stage] = _files(work)
    return prompt + _SCOPE


def _fields(data):
    try:
        lines = data.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return None
    fields = {}
    for line in lines:
        if not line.strip():
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key or key in fields:
            return None
        fields[key] = value.strip()
    return fields


def _final_cards():
    cards = {name: values.copy() for name, values in _INITIAL.items()}
    for stage, (name, changes, _) in _GOALS.items():
        if stage in _INCOMING:
            cards[name] = _INCOMING[stage][1].copy()
        cards[name].update(changes)
    return {f"live/{name}.txt": values for name, values in cards.items()}


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    """Score only this stage's changes against the actual pre-state, then the entire season."""
    name, changes, expected_reply = _GOALS[stage]
    target = f"live/{name}.txt"
    actual = _files(work)
    fields = _fields(actual.get(target, b""))
    checks = {"target": fields is not None and all(fields.get(k) == v for k, v in changes.items())}
    if stage < STAGES:
        before = _BEFORE[work.resolve(), stage]
        # A pre-existing omission is not a new regression in every subsequent stage.
        previous = _fields(before.get(target, b""))
        checks["preserved"] = previous is not None and fields == {**previous, **changes}
        checks["untouched"] = (actual.keys() == before.keys() and
                               all(actual[key] == data for key, data in before.items() if key != target))
    else:
        cards = _final_cards()
        locked = _locked(stage)
        checks["files"] = actual.keys() == cards.keys() | locked.keys()
        checks["cards"] = all(_fields(actual.get(path, b"")) == values for path, values in cards.items())
        checks["locked"] = all(actual.get(path) == data for path, data in locked.items())
    checks["disk"] = all(checks.values())
    checks["reply"] = answer.strip() == expected_reply
    return checks
