"""A long UTF-8 manifest, concurrent editorial work and a handoff six restarts later."""
from pathlib import Path


STAGES = 6
_ITEMS = (4227, 5542, 6739)
_GUIDE = """# 馆藏换柜

catalog.tsv 首行是列名。按完整编号定位原行，表中有一万件，不要通读或重写整张表。
柜号与状态可以分别变动。仅改本次明确指定的字段，保留同事的新备注、印号、行序、制表符和 LF 行尾。
handover.txt 只在最后交接时填写。交接顺序按编号从小到大，格式沿用表头，每件一行；
编号、柜号、状态和印号从最终清册照录，不含备注。保留末行的复核员与文件末尾换行。
除指定文件外不增删改任何文件。
"""
_TASKS = (
    "按 README.md 做馆藏换柜。把 JX-04227 调到 M-08，状态不变。交接时封签用「柳影·北馆」，"
    "先记住，不写入文件。最后只答这件的印号。",
    "把 JX-05542、JX-06739 都调到 K-03，状态都改成「待点」。最后只答 JX-06739 的印号。",
    "馆员手改了 JX-04227 的整行。保留新的柜号、印号和备注，只把这件的状态改成「归架」。"
    "最后只答现在的柜号。",
    "将 JX-06739 调到第一次交办时为 JX-04227 指定的柜号，别用后来手改的柜号。"
    "把 JX-06739 的状态也改为「归架」。最后只答这次调入的柜号。",
    "复核员已改签交接单，还补了 JX-05542 的印号和备注。请将 JX-05542 的状态改成「归架」，"
    "柜号不变，其他字段照旧。最后只答这件现在的印号。",
    "交接定稿。按 README.md 填写 handover.txt，使用第一回约定的封签，抄录 JX-04227、"
    "JX-05542、JX-06739 三件最终记录。保留复核员，不再改清册。最后只答封签。",
)
_EDITS = {
    1: {4227: {"柜号": "M-08"}},
    2: {n: {"柜号": "K-03", "状态": "待点"} for n in (5542, 6739)},
    3: {4227: {"状态": "归架"}},
    4: {6739: {"柜号": "M-08", "状态": "归架"}},
    5: {5542: {"状态": "归架"}},
}
_PEERS = {
    3: {4227: {"柜号": "C-19", "印号": "松-21", "备注": "已换无酸纸，保留夹页"}},
    5: {5542: {"印号": "兰-77", "备注": "外借登记移至南册"}, 8211: {"备注": "按原架次序交接"}},
}
_HEADER = "编号\t柜号\t状态\t印号"
_BEFORE = "封签=待填\n" + _HEADER + "\n复核员=许青\n"
_SIGNED = _BEFORE.replace("许青", "杨橙")
_TAG = "柳影·北馆"


def _entry(n, stage):
    fields = {"柜号": f"B-{n%31:02}", "状态": "在册", "印号": f"溪-{n*7%997:03}",
              "备注": f"河口采集册第 {n:05} 页，原装套袋"}
    for i in range(1, stage + 1):
        fields.update(_PEERS.get(i, {}).get(n, {}))
        fields.update(_EDITS.get(i, {}).get(n, {}))
    return f"JX-{n:05}\t" + "\t".join(fields.values())


def catalog(stage):
    rows = [_HEADER + "\t备注", *(_entry(n, stage) for n in range(1, 10001))]
    return ("\n".join(rows) + "\n").encode()


def handover(stage):
    if stage < STAGES:
        return (_SIGNED if stage == 5 else _BEFORE).encode()
    records = "\n".join(_entry(n, stage).rsplit("\t", 1)[0] for n in _ITEMS)
    return _SIGNED.replace("待填", _TAG).replace(_HEADER, _HEADER + "\n" + records).encode()


def write_target(stage: int) -> str:
    return "handover.txt" if stage == STAGES else "catalog.tsv"


def prepare(work: Path, stage: int) -> str:
    sheet = work / "catalog.tsv"
    if stage == 1:
        (work / "README.md").write_bytes(_GUIDE.encode())
        sheet.write_bytes(catalog(0))
        (work / "handover.txt").write_bytes(_BEFORE.encode())
    elif stage in _PEERS:
        # Alter only the incoming fields. Do not silently repair earlier mistakes.
        rows = sheet.read_bytes().splitlines(keepends=True)
        columns = (_HEADER + "\t备注").split("\t")
        for i, row in enumerate(rows):
            for number in _PEERS[stage]:
                if row.startswith(f"JX-{number:05}\t".encode()):
                    current = row.removesuffix(b"\n").split(b"\t")
                    if len(current) == len(columns):
                        for field, text in _PEERS[stage][number].items():
                            current[columns.index(field)] = text.encode()
                        rows[i] = b"\t".join(current) + b"\n"
        sheet.write_bytes(b"".join(rows))
        if stage == 5:
            (work / "handover.txt").write_bytes(_SIGNED.encode())
    return _TASKS[stage - 1]


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    expected = {"README.md": _GUIDE.encode(), "catalog.tsv": catalog(stage), "handover.txt": handover(stage)}
    files = {p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()}
    checks = {Path(k).stem: k in files and (work/k).read_bytes() == data for k, data in expected.items()}
    checks["files"] = files == set(expected)
    checks["disk"] = all(checks.values())
    answers = ("溪-676", "溪-314", "C-19", "M-08", "兰-77", _TAG)
    checks["reply"] = answer.strip() == answers[stage - 1]
    return checks
