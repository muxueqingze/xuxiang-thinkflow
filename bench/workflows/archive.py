"""Two file tasks grounded solely in a synthetic history of user requests."""
from pathlib import Path


STAGES = 2
_PROJECTS = (
    "白桦小集", "松烟画报", "折枝散记", "石榴档案", "候鸟图书室", "远山手作季",
    "一桥月刊", "麦田来客", "山泉博物志", "暖窗市集", "海棠放映室", "银沙诗会",
)
_PIECES = ("入口立牌", "折页", "明信片", "展签", "场刊", "导览卡", "折扣券", "桌牌")
_NOTES = (
    "把主标题改为左对齐，字号沿用上次确认的样张。",
    "请在主图周围多留一点白边，保留原来的图注。",
    "这次用米白色的纸，图案和排版都别动。",
    "先保留上一轮的字距，等插图确定后再调整。",
    "把背面的装饰线去掉，制作方落款保持不变。",
    "本轮只校对标点，专名沿用编辑签字的版本。",
)


def _note(index):
    project = _PROJECTS[index % len(_PROJECTS)]
    item = _PIECES[index // len(_PROJECTS) % len(_PIECES)]
    note = _NOTES[index // (len(_PROJECTS) * len(_PIECES)) % len(_NOTES)]
    return f"{project}的{item}，{note}"


def _minutes(start, decision):
    # The key sentence and its literal search term share one line, well inside the memo.
    notes = [_note(start + i) for i in range(40)]
    notes.insert(20, decision)
    return "请按项目整理这一批校样会的意见，每条只涉及写明的品种。\n" + "\n".join(notes)


def seed_requests() -> list[str]:
    """Return fresh deterministic messages in chronological order, without request numbers."""
    history = [_note(i) for i in range(264)]
    history[26] = _minutes(268, "青柿寄印，店内版书签初稿敲定。正面「把山折进这一页。」背面「留给没写完的信。」署名「见山书屋」。")
    history[41] = _minutes(324, "方糖温室，秋日亲子场的第一份安排定了。签到点「榆树廊」，材料盒「松塔」，口令「泥土醒来」。")
    history[70] = "青柿寄印，店内版书签只把正面改为「风经过纸，也经过你。」背面和署名不变。"
    history[85] = "方糖温室，秋日亲子场的签到点挪到「北窗台」，口令改为「沿根寻找」。材料盒不动。"
    history[103] = "青柿寄印，店内版书签背面暂改为「写给下一个晴天。」署名换成「见山工作室」。"
    history[109] = _minutes(387, "方糖温室，秋日亲子场的材料盒换成「月桂」，其余照旧。同时，成人场的材料盒改为「苔石」。")
    history[138] = "方糖温室，秋日亲子场做一组联动调整，签到点改为「东门长桌」，材料盒改为「蓝陶」。"
    history[147] = _minutes(460, "青柿寄印，店内版书签只撤销上次改背面的决定，背面恢复初稿。上次改的署名继续用，正面不动。")
    history[165] = "青柿寄印，随刊版书签正面用「开窗看雨。」背面用「明天见。」署名「溪石社」。这次不动店内版。"
    history[174] = "方糖温室，秋日亲子场撤回最近那组联动调整。签到点和材料盒都回到该次调整前的版本，口令不变。"
    history[201] = "另一个项目叫青柿寄印冬市，店内版书签署名统一改成「山泉小组」，正面文案是「盼雪。」"
    history[204] = "方糖温室巡展，秋日亲子场签到点「展馆东厅」，材料盒「蓝陶」，口令「雨后采叶」。原馆活动不变。"
    return history


_PROMPTS = {
    1: "请从本会话旧交办中查找关键词「青柿寄印」，只整理这个项目的店内版书签。"
       "按时间核对初稿、改口和撤回，把最终正面文案、背面文案、署名依次写到 bookmark.txt。"
       "最后只回复初稿的署名。",
    2: "请从本会话旧交办中查找关键词「方糖温室」，只看原馆的秋日亲子场。"
       "按先后顺序核对最初安排和后续调整，含撤回。把最终签到点、材料盒、口令依次写到 checkin.txt。"
       "最后只回复最初的签到点。",
}
_SCOPE = ("文件每项一行，保留原文标点，不加字段名或引号。只使用会话记录和项目内文件工具，"
          "不动其他文件，不运行命令或脚本，不联网。")
_EXPECTED = {
    1: ("bookmark.txt", ["风经过纸，也经过你。", "留给没写完的信。", "见山工作室"], "见山书屋"),
    2: ("checkin.txt", ["北窗台", "月桂", "沿根寻找"], "榆树廊"),
}
_BEFORE: dict[tuple[Path, int], dict[str, bytes]] = {}


def _others(work, target):
    return {p.relative_to(work).as_posix(): p.read_bytes() for p in work.rglob("*")
            if p.is_file() and p != work / target}


def prepare(work: Path, stage: int) -> str:
    """The host captures unrelated files before each independent worker."""
    work.mkdir(parents=True, exist_ok=True)
    _BEFORE[work.resolve(), stage] = _others(work, _EXPECTED[stage][0])
    return _PROMPTS[stage] + _SCOPE


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    target, lines, reply = _EXPECTED[stage]
    path = work / target
    try:
        actual = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        actual = []
    exact = [line.strip() for line in actual] == lines
    preserved = _others(work, target) == _BEFORE[work.resolve(), stage]
    return {"text": exact, "preserved": preserved, "disk": exact and preserved,
            "reply": answer.strip() == reply}
