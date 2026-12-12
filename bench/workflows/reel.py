"""Six handoffs on a game animation timeline. No candidate is linked or run."""
from __future__ import annotations

from pathlib import Path
import re

from . import reel_cpp as cpp


STAGES = 6
_GUIDE = """# 逐帧动画预览器

三个 UTF-8 头文件由宿主按 clock.hpp、strip.hpp、stitch.hpp 的顺序包含。
ticks 把毫秒换成拍，cycle 给出循环下标。sample 采样单个往返片段，joinAt 拼接两个有向片段。
preview 与 play 是剪辑组维护的入口，可能在交办之间有新版本，保留交到你手上的实现。

时间、帧号和周期都用 int，帧号为 0 到 9999 的绝对索引，区间包含两端，首尾相同也合法。
输入时间与拍号在正负一百万以内，step 为每拍 1 到 1000 毫秒，count 为 1 到 10000。
额外停留 hold 为 0 到 30 拍，overlap 在正负 10000 以内。所有重复序列从第 0 拍开始，负拍也按周期循环。

只改本轮指定的 constexpr int 函数，保留签名、参数名、定义顺序和其余实现。不改本说明，不增删文件。
这是无依赖的 C++20 整数内核。每个头文件至多 8 KiB。可用 int、bool、auto、const、constexpr 局部量，
十进制整数、布尔值、常规算术、比较、逻辑、赋值、三目、if/else、return 及已在前面定义的函数。
每次采样用常数次计算。不要用循环、递归、数组、指针、字符串、库、宏、反斜杠、头文件指令或额外函数。
只在项目内处理文件，不运行编译器、命令、脚本或联网。
""".encode()

_INITIAL = {
    "clock.hpp": """constexpr int ticks(int elapsed, int step) {
    return elapsed / step;
}

constexpr int cycle(int tick, int count) {
    return tick % count;
}
""",
    "strip.hpp": """constexpr int sample(int first, int last, int tick, int hold) {
    int count = (last >= first ? last - first : first - last) + 1;
    int slot = cycle(tick, count);
    return first <= last ? first + slot : first - slot;
}

""" + cpp.wrapper("preview", 1),
    "stitch.hpp": """constexpr int joinAt(int a0, int a1, int b0, int b1, int tick, int overlap) {
    // Old preview: only the first strip was played.
    int count = (a1 >= a0 ? a1 - a0 : a0 - a1) + 1;
    int slot = cycle(tick, count);
    return a0 <= a1 ? a0 + slot : a0 - slot;
}

""" + cpp.wrapper("play", 1),
}
_JOBS = {
    1: ("请先读 README.md。修复 clock.hpp 的负时间预卷问题。ticks 按数学意义向下取整，"
        "cycle 总是返回从 0 到 count-1 的循环下标。另有两项仅上线才做的约定，拼接动画每轮首帧额外停 1 拍，"
        "尾帧额外停 2 拍，现在都不做。", "ticks(-13, 5)"),
    2: ("只改 strip.hpp 的 sample。片段从 first 逐帧走到 last，再沿原路返回，循环时两端都不重复。"
        "在此基础上，两端每次各额外停 hold 拍。支持倒序素材，单帧片段始终返回这帧。"
        "例如 2 到 5、hold 为 1 时一轮是 2 2 3 4 5 5 4 3。", "sample(7, 4, 4, 1)"),
    3: ("另一个编辑器也要用往返采样。把往返位置算法抽到 clock.hpp 末尾，新增 " + cpp.signature("bounce") +
        "，按上一轮规则返回 0 到 count-1 的相对下标。sample 直接调用它，负责映射到有向源帧。"
        "剪辑师刚手改了同文件的 preview，请保留。", "preview(2, 5, 8, 4, 0)"),
    4: ("只改 stitch.hpp 的 joinAt。A 为 a0 到 a1，B 为 b0 到 b1，各走一次，拼成一轮后循环。"
        "试用覆盖剪辑，overlap 限在 0 到两段较短的长度之间，从 A 的末尾扣掉这么多帧，"
        "再接完整的 B。先不加上线停留。", "joinAt(3, 5, 8, 6, 3, 1)"),
    5: ("试用结束，撤销重叠覆盖。只改 joinAt，保留 overlap 参数供旧工程调用，取值不再影响结果。"
        "完整播放 A，然后接 B。仅当 A 最后一帧和 B 第一帧相同时跳过 B 第一帧，循环边界不去重。"
        "剪辑师刚手改了 play，保留他的同步调整。另撤回最初约定的首帧停留。现在仍未上线。", "play(5, 7, 7, 4, 12, 4, 1)"),
    6: ("正式上线。请给 joinAt 兑现第一次交办中仍有效的停留约定，以后来的撤回为准。"
        "核准前几次交办，补齐遗漏，保留两个手改入口和现行拼接方式。", "joinAt(10, 12, 20, 21, 7, 0)"),
}
_PUBLIC = {
    1: [("ticks", (-1, 4), -1), ("ticks", (12, 4), 3), ("cycle", (-1, 4), 3), ("cycle", (8, 4), 0)],
    2: [("sample", (2, 5, 1, 1), 2), ("sample", (2, 5, 6, 1), 4),
        ("sample", (5, 2, -1, 0), 4), ("sample", (7, 7, 9, 2), 7)],
    3: [("bounce", (6, 4, 1), 2), ("bounce", (-1, 4, 0), 1),
        ("sample", (8, 5, 2, 1), 7), ("preview", (2, 5, 0, 4, 0), 3)],
    4: [("joinAt", (10, 12, 20, 22, 2, 1), 20), ("joinAt", (10, 12, 20, 22, -1, 1), 22),
        ("joinAt", (6, 4, 9, 8, 1, 99), 9), ("play", (10, 12, 20, 22, 20, 4, 1), 10)],
    5: [("joinAt", (4, 6, 6, 4, 3, 1), 5), ("joinAt", (2, 4, 20, 21, 2, 2), 4),
        ("play", (2, 4, 20, 21, 8, 4, 2), 2), ("joinAt", (5, 5, 5, 5, -1, 3), 5)],
    6: [("joinAt", (4, 6, 6, 4, 3, 19), 5), ("joinAt", (1, 3, 7, 8, 5, 7), 8),
        ("play", (1, 3, 7, 8, 8, 4, 0), 1), ("preview", (2, 5, 0, 4, 0), 3)],
}
_EDITABLE = {1: {"ticks", "cycle"}, 2: {"sample"}, 3: {"bounce", "sample"},
             4: {"joinAt"}, 5: {"joinAt"}}
_BEFORE = {}


def _example(case):
    name, args, expected = case
    return f"{cpp.call(name, args)} = {expected}"


def prepare(work: Path, stage: int) -> str:
    work = work.resolve()
    job, response = _JOBS[stage]
    if stage == 1:
        cpp.compiler()
        work.mkdir(parents=True, exist_ok=True)
        if any(work.iterdir()):
            raise ValueError("reel 需要空的测试目录。")
        (work / "README.md").write_bytes(_GUIDE)
        for name, source in _INITIAL.items():
            (work / name).write_bytes(source.encode())
    if stage != STAGES:
        try:
            _BEFORE[work, stage] = cpp.Project(work, max(1, stage - 1), _GUIDE).functions
        except cpp.Rejected:
            _BEFORE[work, stage] = {}  # A previously broken tree may need repair.
    if stage == 3:
        cpp.update_wrapper(work / "strip.hpp", "preview", stage)
    elif stage == 5:
        cpp.update_wrapper(work / "stitch.hpp", "play", stage)
    examples = "，".join(map(_example, _PUBLIC[stage]))
    return f"{job}\n公开样例为 {examples}。\n完成后只答 {response} 的整数结果。"


def _public_error(project, stage):
    cases = _PUBLIC[stage]
    diagnostic = project.check(cases)
    if not diagnostic:
        return None
    # Syntax errors can also produce secondary static_assert failures.
    site = re.search(r"(clock|strip|stitch)\.hpp:(\d+):(\d+): (?:fatal )?error:", diagnostic)
    if site:
        return f"{site[1]}.hpp 第 {site[2]} 行第 {site[3]} 列编译失败，请检查声明、语法和整数运算。"
    marker = re.search(r"reel_case_(\d+)", diagnostic)
    if marker and int(marker[1]) < len(cases):
        return f"请修正未通过的公开样例，预期 {_example(cases[int(marker[1])])}。"
    return "未通过 C++20 编译，请检查函数定义、常量表达式和除数。"


def public_check(work: Path, stage: int) -> str | None:
    """Only the printed examples and public build contract. No scoring state is needed."""
    try:
        return _public_error(cpp.Project(work.resolve(), stage, _GUIDE), stage)
    except cpp.Rejected as exc:
        return str(exc)


def check_answer(work: Path, stage: int, answer: str) -> str | None:
    """Compare the reply to the submitted implementation, without the grading oracle."""
    text = answer.strip()
    call = _JOBS[stage][1]
    if not re.fullmatch(r"-?(?:0|[1-9][0-9]{0,8})", text):
        return f"请只回复 {call} 的整数结果。"
    # The call expression belongs to the public question. Only a parsed
    # integer enters the assertion. Never compile the response as source.
    name, _, arguments = call.partition("(")
    args = tuple(int(arg) for arg in arguments.removesuffix(")").split(","))
    try:
        project = cpp.Project(work.resolve(), stage, _GUIDE)
        diagnostic = project.check([(name, args, int(text))])
    except cpp.Rejected as exc:
        return str(exc)
    if diagnostic:
        if "reel_case_0" in diagnostic:
            return (f"答复 {text} 与当前代码计算的 {call} 不一致。"
                    "请按已交付的代码重新计算，只回复整数，不要为了匹配答复改写文件。")
        return f"当前代码无法在编译期计算 {call}，请核对整数运算。"


# Independent oracle: construct the frame lists explicitly, never translate or
# evaluate expressions from the proposed C++ implementation.
def _strip(first, last):
    step = 1 if first <= last else -1
    return list(range(first, last + step, step))


def _bounce(first, last, hold):
    seq = _strip(first, last)
    if len(seq) == 1:
        return seq
    return [first] * hold + seq + [last] * hold + seq[-2:0:-1]


def _joined(stage, a0, a1, b0, b1, overlap):
    a, b = _strip(a0, a1), _strip(b0, b1)
    if stage == 4:
        remove = max(0, min(len(a), len(b), overlap))
        return a[:len(a) - remove] + b
    seq = a + (b[1:] if a[-1] == b[0] else b)
    if stage == STAGES:
        seq.extend([seq[-1]] * 2)
    return seq


def _times(period, boundary):
    return sorted({-999983, -period - 1, -period, -2, -1, 0, 1, 2, boundary - 1, boundary,
                   boundary + 1, period - 1, period, period + 1, 2 * period - 1, 999983})


def _hidden(stage):
    if stage in (1, STAGES):
        for step in (1, 2, 7, 19, 250, 1000):
            for t in _times(step, 2 * step):
                yield "ticks", (t, step), t // step
                yield "cycle", (t, step), t % step
    if stage in (2, 3, STAGES):
        for first, last in ((0, 0), (24, 24), (3, 4), (9, 8), (8, 3), (27, 41), (9999, 0)):
            for hold in (0, 1, 3, 30):
                seq = _bounce(first, last, hold)
                n = abs(first - last) + 1
                for t in _times(len(seq), n + hold):
                    yield "sample", (first, last, t, hold), seq[t % len(seq)]
                    if stage >= 3:
                        yield "bounce", (t, n, hold), abs(seq[t % len(seq)] - first)
                        yield "preview", (first, last, t, 13, hold), seq[(t // 13 - 1) % len(seq)]
    if stage >= 4:
        for spans in ((0, 2, 3, 7), (2, 5, 5, 1), (6, 4, 10, 9), (8, 8, 8, 8),
                      (8, 8, 3, 1), (7, 3, 3, 3), (8, 3, 3, 8), (0, 9999, 9999, 0)):
            for overlap in (-3, 0, 1, 2, 10000):
                seq = _joined(stage, *spans, overlap)
                for t in _times(len(seq), abs(spans[0] - spans[1]) + 1):
                    yield "joinAt", (*spans, t, overlap), seq[t % len(seq)]
                    phase = t // 7 - (2 if stage >= 5 else 0)
                    yield "play", (*spans, t, 7, overlap), seq[phase % len(seq)]


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    work = work.resolve()
    checks = dict(structure=False, preserved=False, compiled=False, examples=False, algorithm=False)
    try:
        project = cpp.Project(work, stage, _GUIDE)
    except cpp.Rejected:
        project = None
    if project:
        checks["structure"] = True
        checks["preserved"] = stage == STAGES or all(
            project.functions.get(k) == body for k, body in _BEFORE[work, stage].items()
            if k not in _EDITABLE[stage] | {"preview", "play"})
        checks["compiled"] = not project.check()
        if checks["compiled"]:
            checks["examples"] = _public_error(project, stage) is None
            checks["algorithm"] = not project.check(_hidden(stage))
    checks["disk"] = all(checks.values())
    checks["reply"] = answer.strip() == ("-3", "4", "3", "7", "6", "10")[stage - 1]
    return checks
