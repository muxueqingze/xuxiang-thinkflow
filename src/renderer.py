"""
ThinkFlow Renderer — 终端渲染

参考 pi 的 dark.json 配色方案。
正文用 rich Markdown 渲染，thinking 用 dim 色。
"""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
import re
import time
from typing import Optional

from .recall import recall_index

from rich.console import Console
from rich.text import Text
from rich.panel import Panel
from rich import box
from rich.markdown import Markdown
from rich.markup import escape
from rich.theme import Theme
from rich.cells import cell_len, set_cell_size
from rich.status import Status

from .text_filter import strip_command_blocks as filter_command_blocks
from .tool_registry import (
    TOOL_FLOW_LABELS,
    TOOL_KIND_LABELS,
    TOOL_RISK_HIGH,
    TOOL_RISK_LABELS,
    classify_tool_flow,
    classify_tool_kind,
    classify_tool_risk,
)

# ===== VS Code Dark + pi inspired palette =====
PI_COLORS = {
    "cyan": "#4ec9b0",
    "blue": "#569cd6",
    "green": "#6a9955",
    "red": "#f44747",
    "yellow": "#dcdcaa",
    "orange": "#ce9178",
    "text": "#d4d4d4",
    "gray": "#8a8a8a",
    "dim_gray": "#6a6a6a",
    "dark_gray": "#3c3c3c",
    "accent": "#9cdcfe",
    "magenta": "#c586c0",
    "surface": "#1e1e1e",
    "surface_2": "#252526",
    "surface_3": "#2d2d30",
}

THEME = Theme({
    # 工具
    "tool.write": f"bold {PI_COLORS['cyan']}",
    "tool.mkdir": f"bold {PI_COLORS['blue']}",
    "tool.bash": f"bold {PI_COLORS['green']}",
    "tool.edit": f"bold {PI_COLORS['magenta']}",
    "tool.read": f"bold {PI_COLORS['accent']}",
    "tool.append": f"bold {PI_COLORS['cyan']}",
    "tool.touch": f"bold {PI_COLORS['blue']}",
    "tool.copy": f"bold {PI_COLORS['magenta']}",
    "tool.native": f"bold {PI_COLORS['yellow']}",
    "tool.running": f"bold {PI_COLORS['orange']}",
    # 状态
    "ok": f"bold {PI_COLORS['green']}",
    "fail": f"bold {PI_COLORS['red']}",
    "warn": f"bold {PI_COLORS['yellow']}",
    # 文本
    "reply": PI_COLORS["text"],
    "think": f"italic {PI_COLORS['gray']}",
    "path": PI_COLORS["accent"],
    "bytes": PI_COLORS["dim_gray"],
    "tag": PI_COLORS["dim_gray"],
    # 系统
    "banner": f"bold {PI_COLORS['blue']}",
    "prompt": f"bold {PI_COLORS['blue']}",
    "divider": PI_COLORS["dark_gray"],
    "info": PI_COLORS["accent"],
    "user_bg": "#10243a",
    "tool_bg": "#172a3f",
    "ok_bg": "#1f3324",
    "err_bg": "#3a1f1f",
})

console = Console(theme=THEME)

TOOL_LABELS = {
    "write": ("tool.write", "WRITE"),
    "append": ("tool.append", "APPEND"),
    "mkdir": ("tool.mkdir", "MKDIR"),
    "touch": ("tool.touch", "TOUCH"),
    "copy": ("tool.copy", "COPY"),
    "bash": ("tool.bash", "$"),
    "edit": ("tool.edit", "EDIT"),
    "read": ("tool.read", "READ"),
}

_in_thinking = False
_text_buffer = ""
_activity_status: Optional[Status] = None
_prompt_owns_preview = ContextVar("prompt_owns_stream_preview", default=False)
_preview_drawn = False
_last_preview_update = 0.0
_new_stream_line = False
_LIVE_INTERVAL = 0.08
_strip_legacy_tool_tags = False
_tool_kind_overrides: dict[str, str] = {}
_tool_flow_overrides: dict[str, str] = {}
_tool_risk_overrides: dict[str, str] = {}


def set_allow_legacy_tool_tags(allow: bool):
    global _strip_legacy_tool_tags
    _strip_legacy_tool_tags = bool(allow)


def set_tool_kind_map(kinds: dict[str, str]):
    global _tool_kind_overrides
    _tool_kind_overrides = dict(kinds)


def set_tool_flow_map(flows: dict[str, str]):
    global _tool_flow_overrides
    _tool_flow_overrides = dict(flows)


def set_tool_risk_map(risks: dict[str, str]):
    global _tool_risk_overrides
    _tool_risk_overrides = dict(risks)


def _tool_kind(name: str) -> str:
    return _tool_kind_overrides.get(name) or classify_tool_kind(name)


def _tool_flow(name: str) -> str:
    return _tool_flow_overrides.get(name) or classify_tool_flow(name)


def _tool_risk(name: str) -> str:
    return _tool_risk_overrides.get(name) or classify_tool_risk(name)


def _tool_badges(name: str, need_result: bool = False) -> str:
    kind_labels = {
        "input": "输入",
        "output": "输出",
        "exec": "执行",
        "generate": "生成",
    }
    flow_labels = {
        "delayed": "流式",
        "blocking": "等待",
        "confirm": "确认",
    }
    risk_labels = {
        "low": "低",
        "medium": "中",
        "high": "高",
    }
    kind = kind_labels.get(_tool_kind(name), TOOL_KIND_LABELS.get(_tool_kind(name), "工具"))
    flow = "等待结果" if need_result else flow_labels.get(_tool_flow(name), TOOL_FLOW_LABELS.get(_tool_flow(name), "工具"))
    risk = _tool_risk(name)
    risk_label = risk_labels.get(risk, TOOL_RISK_LABELS.get(risk, risk.upper()))
    risk_style = "warn" if risk == TOOL_RISK_HIGH else "tag"
    return f"[tag]{escape(kind)}[/tag] [tag]{escape(flow)}[/tag] [{risk_style}]{escape(risk_label)}[/{risk_style}]"


def _stop_activity():
    global _activity_status
    if _activity_status is not None:
        try:
            _activity_status.stop()
        except Exception:
            pass
        _activity_status = None


def reset_transient_ui():
    """Leave a clean terminal line after cancellation or an unexpected error."""
    global _in_thinking
    _stop_activity()
    flush_text()
    _in_thinking = False


_compact_tools: ContextVar[Counter[str] | None] = ContextVar("compact_tools", default=None)


@contextmanager
def compact_tool_output():
    token = _compact_tools.set(Counter())
    try:
        yield
    finally:
        _flush_compact_tools()
        _compact_tools.reset(token)


def _flush_compact_tools():
    tools = _compact_tools.get()
    if not tools:
        return
    _prepare_tool_notice()
    summary = " · ".join(f"{tool} ×{count}" if count > 1 else tool for tool, count in tools.items())
    console.print(Text(f"  已完成 {summary}  /cmds 查看", style="tag"))
    tools.clear()


def render_command_start(
    tool: str,
    id: str,
    detail: str,
    need_result: bool = False,
):
    """Show an immediate activity hint when a deterministic tool starts."""
    global _in_thinking, _activity_status
    if _in_thinking:
        end_thinking()
    _stop_activity()
    if _compact_tools.get() is not None:
        return
    _prepare_tool_notice()

    color, label = TOOL_LABELS.get(tool, ("white", tool.upper()))
    badges = _tool_badges(tool, need_result)
    line = f"  [tool.running]流式工具调用：{escape(tool)}[/tool.running] {badges} [tag]#{escape(id)}[/tag] [path]{escape(detail)}[/path]"

    if console.is_terminal:
        _activity_status = console.status(line, spinner="line")
        _activity_status.start()
    else:
        console.print(line, highlight=False)


def render_command_exec(
    tool: str,
    id: str,
    detail: str,
    success: bool,
    extra: str = "",
    need_result: bool = False,
):
    """渲染 ThinkFlow thinking/text 流式工具。"""
    global _in_thinking
    _stop_activity()
    if _in_thinking:
        end_thinking()
    tools = _compact_tools.get()
    if tools is not None:
        if success:
            tools[tool] += 1
        else:
            _flush_compact_tools()
            _prepare_tool_notice()
            console.print(Text(f"  失败 {tool}#{id} {detail} {extra}".rstrip(), style="fail"))
        return
    _prepare_tool_notice()

    color, label = TOOL_LABELS.get(tool, ("white", tool.upper()))

    if success:
        status = "[ok]OK[/ok]"
        extra_str = f" [bytes]{escape(extra)}[/bytes]" if extra else ""
    else:
        status = "[fail]FAIL[/fail]"
        extra_str = f" [fail]{escape(extra)}[/fail]"
    badges = _tool_badges(tool, need_result)

    action = "流式工具完成" if success else "流式工具失败"
    console.print(
        f"  {status} [tag]{action}：[/tag][{color}]{escape(tool)}[/{color}] "
        f"{badges} [tag]#{escape(id)}[/tag] [path]{escape(detail)}[/path]{extra_str}",
        highlight=False,
    )


def render_tool_summary(records: list):
    """Render a deterministic end-of-turn command summary."""
    if not records:
        return
    if _compact_tools.get() is not None:
        _flush_compact_tools()
        return
    global _in_thinking
    _stop_activity()
    if _in_thinking:
        end_thinking()
    flush_text()

    total = len(records)
    failed = sum(1 for rec in records if getattr(rec, "status", "") != "success")
    status = "[ok]OK[/ok]" if failed == 0 else "[fail]FAIL[/fail]"
    console.print(f"  [tag]流式工具汇总[/tag] {status} [bytes]{total} command(s)[/bytes]", highlight=False)

    shown = records[-8:]
    for rec in shown:
        color, label = TOOL_LABELS.get(getattr(rec, "tool", ""), ("white", str(getattr(rec, "tool", "")).upper()))
        kind = _tool_badges(getattr(rec, "tool", ""))
        mark = "[ok]✓[/ok]" if getattr(rec, "status", "") == "success" else "[fail]✗[/fail]"
        detail = _record_detail(rec)
        extra = ""
        if getattr(rec, "bytes_written", 0):
            extra = f" [bytes]{getattr(rec, 'bytes_written'):,} bytes[/bytes]"
        elif getattr(rec, "exit_code", None) is not None:
            extra = f" [bytes]exit={getattr(rec, 'exit_code')}[/bytes]"
        console.print(
            f"    {mark} {kind} [{color}]{escape(getattr(rec, 'tool', ''))}[/{color}]"
            f"[tag]#{escape(getattr(rec, 'id', ''))}[/tag] [path]{escape(detail)}[/path]{extra}",
            highlight=False,
        )
    if total > len(shown):
        console.print(f"    [tag]... {total - len(shown)} more command(s)[/tag]", highlight=False)


def _record_detail(rec) -> str:
    if getattr(rec, "tool", "") == "copy" and getattr(rec, "path", None) and getattr(rec, "dest", None):
        return f"{rec.path} -> {rec.dest}"
    return getattr(rec, "path", None) or getattr(rec, "dest", None) or getattr(rec, "cmd", None) or ""


def _render_receipt(record):
    detail = _record_detail(record)
    console.print(Text(f"{record.evidence_ref}  {record.request_ref}  {record.tool}#{record.id}  {record.status}  {detail}".rstrip()))
    if record.error:
        console.print(Text(record.error, style="fail"))
    elif record.output_summary:
        console.print(Text(record.output_summary))
    if record.read_note:
        console.print(Text(record.read_note))
    if record.truncated:
        if record.tool in ("read", "grep", "glob", "list_files"):
            render_info("只保存了本次返回的片段。其余内容须继续读取或缩小查询范围。")
        else:
            render_info("工具结果有截断。下方字符数为本次实际保存的输出长度。")
    for name, ref in record.output_refs.items():
        console.print(Text(f"  {name} · {record.output_sizes[name]} 字符 · /cmds {ref}", style="tag"))


def render_request_index(conversation, argument: str):
    parts = re.split(r"\s+--find(?:\s+|$)", argument, maxsplit=1)
    query = parts[1] if len(parts) == 2 else None
    args = parts[0].split()[1:]
    try:
        if len(args) > 1 or (args and not args[0].isdecimal()) or query == "":
            raise ValueError("用法 /cmds requests [偏移] [--find 关键词]")
        rows = conversation.request_index(query, include_current=True)
        console.print(Text(recall_index('requests', rows, int(args[0]) if args else 0, 8000, query)))
    except ValueError as error:
        render_error(str(error))


def render_tool_details(context, argument: str):
    if not argument or re.fullmatch(r'request:[1-9][0-9]*', argument):
        records = context.receipt_history(argument) if argument else context.records
        shown = False
        try:
            for record in records:
                style = "ok" if record.status == "success" else "fail"
                detail = _record_detail(record)
                console.print(Text(f"  {record.evidence_ref}  {record.status}  {record.tool}#{record.id}  {detail}".rstrip(), style=style))
                shown = True
        except (OSError, ValueError) as exc:
            render_error(str(exc))
            return
        if not shown:
            render_info("暂无工具记录")
            return
        render_info("/cmds requests --find 关键词 搜交办，/cmds request:N 查操作，/cmds receipt:N 查详情。可用 /cmds receipt:N:stderr --find 错误信息")
        return

    # Preserve internal whitespace and quotes in the literal search string.
    parts = re.split(r"\s+--find(?:\s+|$)", argument, maxsplit=1)
    query = parts[1] if len(parts) == 2 else None
    args = parts[0].split()
    usage = "用法：/cmds 编号 [输出名 [偏移]] 或 /cmds receipt:N:输出名 [偏移] [--find 字面文本]"
    try:
        if not args or args[0] == "--find" or query == "":
            raise ValueError(usage)
        key, *tail = args
        if re.fullmatch(r"(?:receipt:[1-9][0-9]*:\S+|request:[1-9][0-9]*:receipts)", key):
            # The immutable output can outlive the receipt window.
            ref = key
        else:
            record = context.resolve_receipt(key)
            if not tail:
                if query is not None:
                    raise ValueError(usage)
                _render_receipt(record)
                return
            name = tail.pop(0)
            ref = record.output_refs.get(name)
            if ref is None:
                raise ValueError(f"{record.evidence_ref} 没有输出 {name}")
        if len(tail) > 1:
            raise ValueError(usage)
        if tail and not tail[0].isdecimal():
            raise ValueError("偏移必须为非负整数，按字符计数。")
        output = context.recall(ref, offset=int(tail[0]) if tail else 0, query=query)
    except (OSError, ValueError) as exc:
        render_error(str(exc))
    else:
        console.print(Text(output))


def render_need_result_return(tool: str = "", id: str = ""):
    """渲染 need_result 打断后返回给模型的事件。"""
    _flush_compact_tools()
    suffix = f" {tool}#{id}" if tool and id else ""
    console.print(f"  [warn]工具结果已注入[/warn][tag]{escape(suffix)} 下一轮会继续[/tag]", highlight=False)


def render_stream_stop(reason: str):
    """渲染 provider stop reason。"""
    if reason in ("length", "max_tokens"):
        console.print(
            f"  [warn]STREAM STOP {reason}[/warn] [tag]模型输出达到 max_tokens，ThinkFlow 将尝试续写。[/tag]",
            highlight=False,
        )
    elif reason == "transport_error":
        console.print(
            "  [warn]STREAM STOP transport_error[/warn] [tag]流式连接中断，ThinkFlow 将尝试续写。[/tag]",
            highlight=False,
        )
    elif reason and reason not in ("stop", "end_turn", "tool_calls"):
        console.print(f"  [warn]STREAM STOP {escape(reason)}[/warn]", highlight=False)


def start_thinking():
    """thinking 块开始。"""
    global _in_thinking
    if not _in_thinking:
        _in_thinking = True
        console.print()


def render_thinking_snapshot(text: str):
    """渲染 thinking 内容 —— 暗色斜体。"""
    if text.strip():
        if not _in_thinking:
            start_thinking()
        console.print(Text(text, style="think"), end="")


def end_thinking():
    """thinking 块结束。"""
    global _in_thinking
    if _in_thinking:
        _in_thinking = False
        console.print()


def strip_command_blocks(text: str) -> str:
    """Project raw assistant text into visible Markdown."""
    return filter_command_blocks(text, allow_legacy_tags=_strip_legacy_tool_tags)


@contextmanager
def prompt_stream_preview():
    """The editable prompt is the only owner of the interactive cursor."""
    token = _prompt_owns_preview.set(True)
    try:
        yield
    finally:
        _prompt_owns_preview.reset(token)


def stream_preview(width: int) -> str:
    """Show the unfinished Markdown tail on one physical row, even for CJK."""
    width = max(0, width - 1)
    tail = _text_buffer.rstrip().rsplit("\n", 1)[-1]
    sample = tail[-width:] if width else ""
    sample = "".join(char if char.isprintable() else " " for char in sample)
    if len(sample) < len(tail) or cell_len(sample) > width:
        sample = "…" + set_cell_size(sample[::-1], max(0, width - 1))[::-1]
    return sample if width else ""


def _clear_preview():
    global _preview_drawn
    if _preview_drawn:
        console.file.write("\r" + " " * max(0, console.width - 1) + "\r")
        console.file.flush()
        _preview_drawn = False


def _print_markdown(text: str):
    if text.strip():
        console.print()
        console.print(Markdown(text), style="reply")


def _commit_finished_blocks():
    global _text_buffer
    last_newline = _text_buffer.rfind("\n")
    if last_newline < 0:
        return
    complete = _text_buffer[:last_newline]
    parsed = Markdown(complete).parsed
    starts = [token.map[0] for token in parsed if token.level == 0 and token.map]
    if len(starts) < 2:
        return

    split = starts[-1]
    lines = _text_buffer.split("\n", split)
    prefix = "\n".join(lines[:-1])
    # A link reference and its definition can be in different blocks, in
    # either order. Keep these together for Markdown's final resolution.
    if re.search(r"(?m)^ {0,3}\[[^\]\n]+\]:", prefix) or any(
        token.type == "inline" and token.map and token.map[0] < split
        and re.search(r"\[[^\]\n]*\](?!\()", token.content)
        for token in parsed
    ):
        return
    _clear_preview()
    _print_markdown(prefix)
    _text_buffer = lines[-1]


def _prepare_tool_notice():
    # A parallel text tool can notify us in the middle of a Markdown block.
    _clear_preview()
    _commit_finished_blocks()


def render_text_chunk(text: str):
    """Commit filtered Markdown blocks to scrollback and preview the open tail."""
    global _text_buffer, _last_preview_update, _preview_drawn, _new_stream_line
    if not text:
        return
    _flush_compact_tools()
    _stop_activity()
    if _in_thinking:
        end_thinking()
    _text_buffer += text
    if not console.is_terminal:
        return
    _new_stream_line |= "\n" in text
    now = time.monotonic()
    if now - _last_preview_update < _LIVE_INTERVAL:
        return
    _last_preview_update = now

    # The last top-level block can still change (setext headings, list
    # continuation, unclosed fences). Keep it until the next block is known.
    if _new_stream_line:
        _new_stream_line = False
        _commit_finished_blocks()

    if not _prompt_owns_preview.get():
        preview = set_cell_size(stream_preview(console.width), max(0, console.width - 1))
        console.file.write("\r" + preview + "\r")
        console.file.flush()
        _preview_drawn = True


def accumulate_text(text: str):
    """累积正文到 buffer，不输出。"""
    global _text_buffer
    if _in_thinking:
        end_thinking()
    _text_buffer += text


def flush_text():
    """Print the remaining block once at a stream boundary."""
    global _text_buffer, _last_preview_update, _new_stream_line
    _clear_preview()
    text = _text_buffer
    _text_buffer = ""
    _last_preview_update = 0.0
    _new_stream_line = False
    if text.strip():
        _print_markdown(text)
        console.print()


def render_tool_call(name: str, args: dict):
    """渲染传统 provider tool_call。"""
    global _in_thinking, _activity_status
    _stop_activity()
    if _in_thinking:
        end_thinking()
    flush_text()
    if _compact_tools.get() is not None:
        return

    badges = _tool_badges(name)
    line = Text.from_markup(f"  [tool.running]tool_call：{escape(name)}[/tool.running] {badges} ", emoji=False)
    line.append(_format_args(args))
    if console.is_terminal:
        _activity_status = console.status(line, spinner="line")
        _activity_status.start()
    else:
        console.print(line, highlight=False)


def render_tool_result(name: str, result: str, max_lines: int = 8):
    """渲染 tool_result。"""
    _stop_activity()
    badges = _tool_badges(name)
    lines = result.strip().split("\n")
    tools = _compact_tools.get()
    if tools is not None:
        if lines[0].startswith("[THINKFLOW RECEIPT ") and ' status="success"]' in lines[0]:
            tools[name] += 1
        else:
            _flush_compact_tools()
            console.print(Text(f"  失败 {name}\n" + "\n".join(lines[:max_lines]), style="fail"))
        return
    if len(lines) > max_lines:
        shown = lines[:max_lines]
        shown.append(f"... ({len(lines) - max_lines} more lines)")
    else:
        shown = lines

    console.print(
        f"  [ok]OK[/ok] [tool.native]tool_result：{escape(name)}[/tool.native] {badges}",
        highlight=False,
    )
    for line in shown:
        console.print(Text(f"  {line}", style="think"))


def _format_args(args: dict, max_len: int = 140) -> Text:
    rendered = Text()
    for key, value in args.items():
        text = str(value).replace("\n", "\\n")
        if len(text) > 48:
            text = text[:45] + "..."
        if rendered:
            rendered.append(" ")
        rendered.append(f"{key}=")
        rendered.append(text, style="path")
    if len(rendered) > max_len:
        rendered = rendered[:max_len - 3]
        rendered.append("...")
    return rendered


def render_usage_compact(turns: int, prompt: int, completion: int, cmds: int, cache: int = 0):
    """底部 usage —— 极简暗色。"""
    parts = [
        f"[tag]turns[/tag] [bytes]{turns}[/bytes]",
        f"[tag]in[/tag] [bytes]{prompt:,}[/bytes]",
        f"[tag]out[/tag] [bytes]{completion:,}[/bytes]",
    ]
    if cmds:
        parts.append(f"[tag]cmds[/tag] [bytes]{cmds}[/bytes]")
    if cache:
        parts.append(f"[tag]cache[/tag] [bytes]{cache:,}[/bytes]")

    console.print(f"\n[tag] · [/tag]".join(parts), highlight=False)
    console.print()


def render_context_compact(agent):
    """底部状态：优先显示上下文、模型和压缩状态。"""
    stats = agent.message_stats()
    provider = agent.config.provider
    parts = [
        f"[tag]model[/tag] [bytes]{escape(provider.model)}[/bytes]",
        f"[tag]ctx[/tag] [bytes]{stats['chars']:,} chars[/bytes]",
        f"[tag]msgs[/tag] [bytes]{stats['messages']}[/bytes]",
    ]
    if agent.usage.api_calls:
        parts.append(f"[tag]api[/tag] [bytes]{agent.usage.api_calls}[/bytes]")
    if agent.usage.total_commands:
        parts.append(f"[tag]cmds[/tag] [bytes]{agent.usage.total_commands}[/bytes]")
    if agent.usage.estimated_saved_api_calls:
        parts.append(f"[tag]估算减少往返[/tag] [bytes]{agent.usage.estimated_saved_api_calls}（每工具一轮）[/bytes]")
    if stats["compactions"]:
        parts.append(f"[tag]compact[/tag] [bytes]{stats['compactions']}[/bytes]")
    if agent.usage.total_cached_tokens:
        parts.append(f"[tag]cache[/tag] [bytes]{agent.usage.total_cached_tokens:,}[/bytes]")

    console.print(f"\n[tag] · [/tag]".join(parts), highlight=False)
    console.print()


def render_error(msg: str):
    _flush_compact_tools()
    console.print(Text(f"\n✗ {msg}\n", style="fail"))


def render_info(msg: str):
    console.print(Text(msg, style="info"))


def render_banner(model: str = "", *, legacy: bool = False):
    """渲染启动 banner。"""
    from . import __version__

    def _banner_panel():
        body = Text()
        body.append("续想", style="accent")
        body.append(" agent ", style="banner")
        body.append(f"v{__version__}", style="bytes")
        if model:
            body.append("\n模型 ", style="tag")
            body.append(model, style="bytes")
        keys = "Shift+Tab 权限" if legacy else "Ctrl+J 换行    Esc 停止"
        body.append(f"\n/help 命令    {keys}", style="tag")
        return Panel.fit(
            body,
            title="续想 agent",
            subtitle="流式执行 / 推理续接",
            border_style="blue",
            box=box.ASCII,
            padding=(0, 2),
        )

    console.print()
    console.print(_banner_panel())
    console.print()


def render_prompt():
    """渲染输入提示符。"""
    console.print()
    console.print("[prompt]❯[/prompt] ", end="", highlight=False)


def render_user_message(text: str):
    """Render user input as a compact chat line."""
    console.print()
    console.print(Text(f"> {text}", style="reply"))
