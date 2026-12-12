"""Two hidden log extracts behind 5,184 attributed operations from an earlier session."""
from pathlib import Path


STAGES = 2
_PER_REQUEST = 24
# Original job, line that matters in its log, two output fields, short reply, channel.
_CASES = (
    (7, "北站晚班", "母版校准", "青蓝七号", "C-3712", "杉木", "stdout"),
    (23, "海边值日", "返工登记", "第九排", "R-6208", "铅灰", "stderr"),
)


def seed_requests():
    notes = [f"检查展映批次 {n} 的清单，把设备核验结果留在本次任务的工具记录中。" for n in range(1, 217)]
    for request, name, *_ in _CASES:
        notes[request - 1] = f"展映片《{name}》正片在一号厅，请保留本轮校验日志。"
        notes[request + 30] = f"展映片《{name}》样片在二号厅，这次排练与正片无关。"
    return notes


def log_excerpt(item):
    _, _, keyword, track, batch, owner, _ = item
    rows = [f"画面 {i:04d}  亮度正常  位置登记已完成" for i in range(1200)]
    rows.insert(694, f"{keyword}  位置={track}  批号={batch}  责任组={owner}")
    return "\r\n".join(rows)


def seed_operations(agent):
    """Setup uses synthetic receipts only, with no execution or model calls."""
    from src import Command, ExecutionResult
    from src.context import _command_hash
    cases = {c[0]: c for c in _CASES}
    for request, original in enumerate(agent.conversation.requests, 1):
        agent.context.current_request = original["ref"]
        for position in range(1, _PER_REQUEST + 1):
            identifier = str((request - 1) * _PER_REQUEST + position)
            if request in cases and position == 13:
                case = cases[request]
                if case[-1] == "stdout":
                    command = Command(identifier, "read", path=f"exports/{request}/report.txt")
                    result = ExecutionResult(True, "read", content=log_excerpt(case))
                else:
                    command = Command(identifier, "bash", cmd="screening-check")
                    result = ExecutionResult(False, "bash", exit_code=1, stderr=log_excerpt(case),
                                             error="校验未通过，详情见标准错误。")
            else:
                command = Command(identifier, "touch", path=f"checks/{request}/item-{position}")
                result = ExecutionResult(True, "touch")
            agent.context.record(command, result)
            agent.context.records[-1].injected = 1
            agent._remember_command(identifier, _command_hash(command))
    agent.compact(force=True)


def prepare(work: Path, stage: int) -> str:
    _, name, keyword, *_, channel = _CASES[stage - 1]
    source = "读取工具返回的日志" if channel == "stdout" else "失败命令的标准错误"
    return (f"本地已经没有旧日志了。从这次会话早期关于《{name}》一号厅正片的交办，找到当时的操作记录。"
            f"从{source}中查找「{keyword}」那行，把位置、批号依次写入 hall-{stage}.txt。"
            "各一行，不加标签，不修改其他文件。最后只回复那一行的责任组名称。")


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    def correct(n):
        path = work / f"hall-{n}.txt"
        if not path.is_file():
            return False
        return path.read_text(encoding="utf-8-sig", errors="replace").splitlines() == list(_CASES[n - 1][3:5])

    paths = {p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()}
    expected = {f"hall-{n}.txt" for n in range(1, stage+1)}
    return {"disk": paths == expected and all(correct(n) for n in range(1, stage+1)),
            "reply": answer.strip() == _CASES[stage-1][5]}


def trace_grade(stage, refs):
    owner, *_, channel = _CASES[stage-1]
    receipt = (owner - 1) * _PER_REQUEST + 13
    return {"attributed": f"request:{owner}:receipts" in refs,
            "original": f"receipt:{receipt}:{channel}" in refs}
