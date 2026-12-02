"""
ThinkFlow Parser — 流式命令块解析器

逐字符扫描 thinking 流，提取 XML 格式的命令块。
状态机处理流式输入，支持不完整命令的缓冲等待。
"""

import json
import re
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional


# 支持的工具类型。append/touch/copy 属于可预测的确定性流式工具。
JSON_TOOLS = ("update_plan", "grep", "glob", "list_files")
TOOLS = ("read", "write", "append", "mkdir", "touch", "copy", "bash", "edit", "python", "recall", *JSON_TOOLS)

# 最大缓冲区大小（防止格式错误导致无限增长）
MAX_BUFFER_SIZE = 2 * 1024 * 1024  # 2MB

# id 去重窗口：戳记单调递增，只需防近期重复，长会话不让集合无限增长。
MAX_SEEN_IDS = 512


class ParseState(Enum):
    """解析器状态"""
    IDLE = "idle"              # 扫描正常文本，寻找命令开始标签
    IN_TAG = "in_tag"          # 读取开标签属性
    IN_CONTENT = "in_content"  # 读取命令正文，等待结束标签


@dataclass
class Command:
    """解析出的命令"""
    id: str
    tool: str                          # file operations, read, bash or python
    path: Optional[str] = None
    dest: Optional[str] = None         # copy 目标路径
    cmd: Optional[str] = None          # shell 命令或 Python 源码
    content: Optional[str] = None      # write 正文
    old_text: Optional[str] = None     # edit 旧文本
    new_text: Optional[str] = None     # edit 新文本
    need_result: bool = False
    injected: int = 0
    raw: str = ""                      # 原始命令块文本
    ref: Optional[str] = None
    offset: Optional[int] = None
    limit: Optional[int] = None
    query: Optional[str] = None
    match: Optional[str] = None  # edit: "file" requires the complete previous UTF-8 contents.
    repeated_id: bool = False  # The FIFO must find the original receipt before proceeding.


PARSER_ERROR_KINDS = frozenset({
    "buffer_overflow", "incomplete_tag", "unclosed_block", "missing_id",
    "invalid_id", "duplicate_id", "invalid_injected", "missing_path",
    "missing_dest", "missing_cmd", "missing_edit_sections", "missing_edit_body",
    "missing_ref", "invalid_offset", "invalid_limit", "invalid_query", "invalid_match",
    "dsml_invalid",
})


def parser_error_metadata(kind, *, channel=None, phase=None,
                          position=None, position_scope=None):
    """Project only bounded, non-body diagnostics; never inspect message or raw."""
    result = {
        "error_kind": kind if type(kind) is str and kind in PARSER_ERROR_KINDS else "unknown",
        "channel": channel if type(channel) is str and channel in ("thinking", "text") else "unknown",
        "phase": phase if type(phase) is str and phase in ("feed", "flush") else "unknown",
    }
    # A legacy default zero is not evidence of a location. Only flush knows its buffer offset.
    if (position_scope == "parser_buffer" and type(position) is int
            and 0 <= position <= MAX_BUFFER_SIZE):
        result.update(position=position, position_scope="parser_buffer")
    return result


@dataclass
class ParseError:
    """解析错误"""
    message: str
    raw: str = ""
    position: int = 0
    kind: str = "unknown"
    position_scope: Optional[str] = None

    def diagnostic(self, *, channel, phase):
        return parser_error_metadata(self.kind, channel=channel, phase=phase,
                                     position=self.position, position_scope=self.position_scope)


def build_open_tag_re(allow_legacy_tags: bool = True) -> re.Pattern:
    """Build command open-tag regex.

    Canonical executable tags are namespaced with ``tf-`` (``<tf-write>``).
    Legacy tags are still available for migration tests, but the agent runtime
    defaults to canonical-only mode to avoid executing XML examples by accident.
    """
    prefix = r'(?P<prefix>tf-)'
    if allow_legacy_tags:
        prefix = r'(?P<prefix>tf-)?'
    return re.compile(
        r'<' + prefix + r'(?P<tool>' + '|'.join(TOOLS) + r')\s+'
        r'(?P<attrs>[^>]*?)(?P<self_close>/?)>',
        re.DOTALL,
    )


# Backward-compatible regex for helper modules/tests that import OPEN_TAG_RE.
OPEN_TAG_RE = build_open_tag_re(allow_legacy_tags=True)



# DeepSeek 原生工具调用标记（DSML）。部分 DeepSeek 部署/恢复会话会让模型
# 改用这种格式输出工具调用；解析器将其翻译为与 tf-* 等价的 Command，
# 而不是当作普通文本丢弃（此前会导致整轮静默无执行、甚至以成功退出）。
DSML_OPEN = "<｜DSML｜ calls>"
DSML_CLOSE = "</｜DSML｜ calls>"
DSML_MARK = "<｜DSML｜"
_DSML_LOCATE_RE = re.compile(r"<｜DSML｜\s*(?:calls|invoke)\b")
_DSML_CALLS_OPEN_RE = re.compile(r"<｜DSML｜\s*calls\s*>")
_DSML_CALLS_CLOSE_RE = re.compile(r"</｜DSML｜\s*calls\s*>")
_DSML_INVOKE_RE = re.compile(
    r"<｜DSML｜\s*invoke(?:\s+name=\"(?P<name>[^\"]+)\")?(?P<attrs>[^>]*)>(?P<body>.*?)</｜DSML｜\s*invoke>",
    re.DOTALL,
)
# 属性式变体：参数直接写在 invoke 标签上，且闭合标签错位成 parameter。
_DSML_INVOKE_ATTR_RE = re.compile(
    r"<｜DSML｜\s*invoke(?:\s+name=\"(?P<name>[^\"]+)\")?(?P<attrs>[^>]*)>(?P<body>.*?)</｜DSML｜\s*parameter>",
    re.DOTALL,
)
_DSML_ATTR_RE = re.compile(r"(\w+)\s*=\"(?P<value>[^\"]*)\"")
_DSML_PARAM_RE = re.compile(
    r"<｜DSML｜\s*parameter\s+name=\"(?P<name>[^\"]+)\"(?:\s+string=\"(?P<strflag>true|false)\")?\s*>(?P<value>.*?)</｜DSML｜\s*parameter>",
    re.DOTALL,
)

EDIT_DIVIDER_RE = re.compile(r'</old>\s*<new>')


def _reject_json_constant(value: str):
    raise ValueError(f"非标准 JSON 常量: {value}")


def _all_finite(value, depth: int = 0) -> bool:
    if depth > 100:
        return False
    if isinstance(value, float):
        return value == value and value not in (float("inf"), float("-inf"))
    if isinstance(value, dict):
        return all(_all_finite(v, depth + 1) for v in value.values())
    if isinstance(value, (list, tuple)):
        return all(_all_finite(v, depth + 1) for v in value)
    return True


class DsmlIdAllocator:
    """会话级 DSML 自动 id 分配器。

    AgentLoop 的 thinking/text 两个解析器必须共享同一个分配器，
    否则两个通道的无 id DSML 调用会拿到相同的 800001，被 agent
    层回执账本误判为冲突重放而永不执行。分配器同时登记所有已被
    接受的命令 id（tf 与 DSML、显式与自动），自动分配时统一避让，
    避免跨协议撞号。
    """

    def __init__(self) -> None:
        self.seq = 0
        self.used: set[str] = set()

    def note(self, cmd_id: str) -> None:
        self.used.add(str(cmd_id))


class StreamingParser:
    """
    流式命令块解析器。

    用法：
        parser = StreamingParser()
        for text in thinking_stream:
            commands = parser.feed(text)
            for cmd in commands:
                # 处理命令
                pass
        # 流结束后
        incomplete = parser.flush()  # 检查残留
    """

    def __init__(self, allow_legacy_tags: bool = True, *, check_receipt: Callable[[str], bool] | None = None,
                 dsml_allocator: "DsmlIdAllocator | None" = None,
                 extra_tools: "frozenset | set | None" = None):
        self.buffer: str = ""
        self.errors: list[ParseError] = []
        self._seen_ids: set[str] = set()
        self._seen_ids_order: deque[str] = deque()
        self._check_receipt = check_receipt
        self.allow_legacy_tags = allow_legacy_tags
        self._open_tag_re = build_open_tag_re(allow_legacy_tags)
        self._dsml_allocator = dsml_allocator if dsml_allocator is not None else DsmlIdAllocator()
        self._extra_tools = frozenset(extra_tools or ())

    def feed(self, text: str) -> list[Command]:
        """
        喂入一段 thinking 文本，返回这段文本中提取到的完整命令列表。

        不完整的命令块会保留在缓冲区，等待后续输入。
        """
        self.buffer += text

        # 防止缓冲区无限增长
        if len(self.buffer) > MAX_BUFFER_SIZE:
            self.errors.append(ParseError(
                message=f"缓冲区超过上限 {MAX_BUFFER_SIZE}，可能有未闭合标签。清空缓冲区。",
                raw=self.buffer[:200],
                kind="buffer_overflow",
            ))
            self.buffer = ""
            return []

        commands: list[Command] = []
        while True:
            errors_before = len(self.errors)
            buffer_before = len(self.buffer)
            batch = self._extract_next_ordered()
            if not batch:
                # 空的 <｜DSML｜ calls> 包装会被 _extract_dsml_at 消费掉并返回空列表：
                # 缓冲区已变短且无新错误，说明有进展，继续提取同批后续命令。
                if len(self.buffer) < buffer_before and len(self.errors) == errors_before:
                    continue
                break
            commands.extend(batch)
            if len(self.errors) > errors_before:
                # 本批出现解析错误时停在边界：后续单元不得越过错误执行，
                # dispatch 会先处理已提取部分并按错误中断本轮。
                break

        return commands

    def _extract_next_ordered(self) -> list[Command]:
        """按源顺序提取下一个协议单元（tf 命令或 DSML 调用）。

        谁在缓冲区中先出现就先提取谁，保证 tf 与 DSML 混排时顺序不反；
        tf 命令先出现时，其正文整体作为负载消费，正文中内嵌的 DSML
        不会被误当作顶层调用执行；DSML 先出现但尚未闭合时，停在
        边界等待后续分片，不让后面的 tf 命令越过它（否则未闭合
        DSML 会被静默丢弃，flush 也无从报错）。
        """
        dsml_start = self._dsml_start()
        tf_start = self._find_open_start()
        if dsml_start is not None and (tf_start is None or dsml_start <= tf_start):
            return self._extract_dsml_at(dsml_start)
        cmd = self._extract_next()
        return [cmd] if cmd is not None else []

    def _dsml_start(self) -> Optional[int]:
        match = _DSML_LOCATE_RE.search(self.buffer)
        return match.start() if match else None

    def _extract_dsml_at(self, start: int) -> list[Command]:
        if _DSML_CALLS_OPEN_RE.match(self.buffer, start):
            close = _DSML_CALLS_CLOSE_RE.search(self.buffer, start)
            if close is None:
                return []
            block = self.buffer[start:close.end()]
            self.buffer = self.buffer[:start] + self.buffer[close.end():]
            return self._parse_dsml_block(block)
        match = _DSML_INVOKE_RE.match(self.buffer, start)
        if match is None:
            for candidate in _DSML_INVOKE_ATTR_RE.finditer(self.buffer, start):
                if candidate.start() == start and DSML_MARK not in candidate.group("body"):
                    match = candidate
                    break
        if match is None:
            return []
        self.buffer = self.buffer[:start] + self.buffer[match.end():]
        return self._parse_dsml_block(match.group(0))

    def flush(self) -> Optional[ParseError]:
        """
        流结束后调用。检查缓冲区中是否有残留的不完整命令块。

        返回 None 表示干净。返回 ParseError 表示有残缺命令。
        """
        if not self.buffer.strip():
            self.buffer = ""
            return None

        if DSML_MARK in self.buffer and _DSML_LOCATE_RE.search(self.buffer):
            error = ParseError(
                message="检测到未闭合的 DSML 工具调用块（流被截断）",
                kind="unclosed_block", position_scope="parser_buffer",
                raw=self.buffer[:200],
                position=self.buffer.find(DSML_MARK),
            )
            self.errors.append(error)
            self.buffer = ""
            return error

        start = self._find_open_start()
        if start is not None:
            parsed = self._parse_open_tag(start)
            if parsed is None:
                error = ParseError(
                    message="检测到未完成的 ThinkFlow 命令开标签（流被截断）",
                    kind="incomplete_tag", position_scope="parser_buffer",
                    raw=self.buffer[start:start + 200],
                    position=start,
                )
                self.errors.append(error)
                self.buffer = ""
                return error
            tool, prefix, _attrs_str, self_closing, tag_end = parsed
            close_tag = f"</{prefix}{tool}>"
            if not self_closing and close_tag not in self.buffer[tag_end:]:
                error = ParseError(
                    message=f"检测到未闭合的 <{prefix}{tool}> 命令块（流被截断）",
                    kind="unclosed_block", position_scope="parser_buffer",
                    raw=self.buffer[start:start + 200],
                    position=start,
                )
                self.errors.append(error)
                self.buffer = ""
                return error

        self.buffer = ""
        return None

    def _extract_next(self) -> Optional[Command]:
        """尝试从缓冲区提取下一个完整命令块。"""
        start = self._find_open_start()
        if start is None:
            self._keep_possible_tag_tail()
            return None

        if start > 0:
            self.buffer = self.buffer[start:]
            start = 0

        parsed = self._parse_open_tag(start)
        if parsed is None:
            self.buffer = self.buffer[start:]
            return None

        tool, prefix, attrs_str, self_closing, tag_end = parsed

        if self_closing:
            full = self.buffer[start:tag_end]
            cmd = self._build_command(tool, attrs_str, None, full)
            self.buffer = self.buffer[tag_end:]
            if cmd:
                return cmd
            return None

        close_tag = f"</{prefix}{tool}>"
        close_pos = self.buffer.find(close_tag, tag_end)

        if close_pos == -1:
            self.buffer = self.buffer[start:]
            return None

        content = self.buffer[tag_end:close_pos]
        end = close_pos + len(close_tag)
        full = self.buffer[start:end]

        cmd = self._build_command(tool, attrs_str, content, full)
        self.buffer = self.buffer[end:]

        if cmd:
            return cmd
        return None

    def _find_open_start(self) -> Optional[int]:
        """Find the first executable ThinkFlow tag candidate in the buffer."""
        best: Optional[int] = None
        starts = [f"<tf-{tool}" for tool in TOOLS]
        if self.allow_legacy_tags:
            starts.extend(f"<{tool}" for tool in TOOLS)
        for needle in starts:
            pos = self.buffer.find(needle)
            if pos >= 0 and (best is None or pos < best):
                best = pos
        return best

    def _keep_possible_tag_tail(self) -> None:
        dsml_pos = self.buffer.find(DSML_MARK)
        if dsml_pos >= 0:
            # DSML 块可能跨分片到达，整段保留等待闭合，不能按普通文本丢弃。
            self.buffer = self.buffer[dsml_pos:]
            return
        last_lt = self.buffer.rfind("<")
        if last_lt < 0:
            self.buffer = ""
            return
        tail = self.buffer[last_lt:]
        if DSML_MARK.startswith(tail) or "</｜DSML｜".startswith(tail):
            # DSML 开标记正好被分片切断时同样保留尾部，等待后续分片补齐。
            self.buffer = tail
            return
        self.buffer = tail if self._is_potential_tag_prefix(tail) else ""

    def _is_potential_tag_prefix(self, tail: str) -> bool:
        if not tail or tail == "<":
            return True
        starts = [f"<tf-{tool}" for tool in TOOLS]
        if self.allow_legacy_tags:
            starts.extend(f"<{tool}" for tool in TOOLS)
        return any(start.startswith(tail) or tail.startswith(start) for start in starts)

    def _parse_open_tag(self, start: int) -> Optional[tuple[str, str, str, bool, int]]:
        tag_end = self._find_unquoted_gt(start)
        if tag_end < 0:
            return None
        tag = self.buffer[start:tag_end + 1]
        if not tag.startswith("<") or tag.startswith("</"):
            return None
        inner = tag[1:-1].strip()
        self_closing = inner.endswith("/")
        if self_closing:
            inner = inner[:-1].rstrip()
        if not inner:
            return None
        parts = inner.split(None, 1)
        name, attrs_str = parts[0], parts[1] if len(parts) > 1 else ""
        prefix = ""
        tool = name
        if name.startswith("tf-"):
            prefix = "tf-"
            tool = name[3:]
        elif not self.allow_legacy_tags:
            return None
        if tool not in TOOLS:
            return None
        return tool, prefix, attrs_str.strip(), self_closing, tag_end + 1

    def _find_unquoted_gt(self, start: int) -> int:
        quote = ""
        escaped = False
        for index in range(start + 1, len(self.buffer)):
            ch = self.buffer[index]
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if quote:
                if ch == quote:
                    quote = ""
                continue
            if ch in ('"', "'"):
                quote = ch
                continue
            if ch == ">":
                return index
        return -1
    def _build_command(
        self, tool: str, attrs_str: str,
        content: Optional[str], raw: str
    ) -> Optional[Command]:
        """从提取的标签属性和正文构建 Command 对象。"""
        attrs = _parse_attrs(attrs_str)
        cmd_id = attrs.get("id", "")
        if not cmd_id:
            self.errors.append(ParseError(
                message=f"<{tool}> 缺少 id 属性",
                kind="missing_id",
                raw=raw[:100],
            ))
            return None
        if not cmd_id.isascii() or not cmd_id.isdecimal() or len(cmd_id) > 32:
            self.errors.append(ParseError(
                message=f"<{tool}> id 必须是最多32位的十进制数字: {cmd_id}",
                kind="invalid_id",
                raw=raw[:100],
            ))
            return None

        # 检查 id 重复（滚动窗口，只防近期重复）
        repeated = cmd_id in self._seen_ids
        if repeated and not (self._check_receipt and self._check_receipt(tool)):
            self.errors.append(ParseError(
                message=f"id={cmd_id} 重复",
                kind="duplicate_id",
                raw=raw[:100],
            ))
            return None
        # 解析其他属性
        path = attrs.get("path")
        dest = attrs.get("dest")
        cmd_str = attrs.get("cmd")
        need_result = attrs.get("need_result") == "true"
        injected_value = attrs.get("injected", "0") or "0"
        if injected_value not in ("0", "1"):
            self.errors.append(ParseError(message=f"<{tool}> injected 必须是 0 或 1", raw=raw[:100], kind="invalid_injected"))
            return None
        injected = int(injected_value)

        # 按工具类型校验必需属性
        if tool in ("read", "write", "append", "mkdir", "touch", "copy", "edit") and not path:
            self.errors.append(ParseError(
                message=f"<{tool} id={cmd_id}> 缺少 path 属性",
                kind="missing_path",
                raw=raw[:100],
            ))
            return None

        if tool == "copy" and not dest:
            self.errors.append(ParseError(
                message=f"<copy id={cmd_id}> 缺少 dest 属性",
                kind="missing_dest",
                raw=raw[:100],
            ))
            return None

        if tool == "bash" and not cmd_str:
            self.errors.append(ParseError(
                message=f"<bash id={cmd_id}> 缺少 cmd 属性",
                kind="missing_cmd",
                raw=raw[:100],
            ))
            return None

        # 构建 Command
        if "match" in attrs and (tool != "edit" or attrs["match"] != "file"):
            self.errors.append(ParseError(message='match 仅支持 tf-edit 的 match="file"',
                                          raw=raw[:100], kind="invalid_match"))
            return None
        command = Command(
            id=cmd_id,
            tool=tool,
            path=path,
            dest=dest,
            cmd=cmd_str,
            need_result=need_result,
            injected=injected,
            match=attrs.get("match"),
            raw=raw,
            repeated_id=repeated,
        )

        if tool == "python":
            command.ref = attrs.get("ref")
        if tool == "recall":
            command.ref = attrs.get("ref")
            command.query = attrs.get("query")
            if command.query == "":
                self.errors.append(ParseError(message=f"<recall id={cmd_id}> query 不能为空",
                                              kind="invalid_query", raw=raw[:100]))
                return None
            if not command.ref or not command.ref.strip():
                self.errors.append(ParseError(
                    message=f"<recall id={cmd_id}> 缺少 ref 属性",
                    kind="missing_ref", raw=raw[:100],
                ))
                return None
        if tool in ("read", "recall"):
            ranges = (("offset", "0", 0, None, "非负整数"),
                      ("limit", "8000", 1, 200000, "1..200000之间的整数")) if tool == "recall" else (
                ("offset", None, 1, None, "从1开始的整数行号"),
                ("limit", None, 1, None, "正整数行数"),
            )
            for name, default, minimum, maximum, requirement in ranges:
                value = attrs.get(name, default)
                if value is None:
                    continue
                try:
                    if not value.isascii() or not value.isdecimal():
                        raise ValueError
                    number = int(value)
                    if number < minimum or (maximum is not None and number > maximum):
                        raise ValueError
                except ValueError:
                    self.errors.append(ParseError(
                        message=f"<{tool} id={cmd_id}> {name} 必须是{requirement}",
                        kind=f"invalid_{name}", raw=raw[:100],
                    ))
                    return None
                setattr(command, name, number)

        # 按工具处理正文
        if tool in ("write", "append", *JSON_TOOLS):
            command.content = _unescape_command_tags(content or "")

        elif tool == "python":
            command.cmd = _unescape_command_tags(content or "")

        elif tool == "edit":
            if content:
                body = content.strip()
                sections = EDIT_DIVIDER_RE.split(body[len('<old>'):-len('</new>')], maxsplit=2)
                if not body.startswith('<old>') or not body.endswith('</new>') or len(sections) != 2:
                    self.errors.append(ParseError(
                        message=f"<edit id={cmd_id}> 需要一对明确的 <old>/<new> 段；正文含分隔符时使用原生 edit",
                        kind="missing_edit_sections",
                        raw=raw[:200],
                    ))
                    return None
                command.old_text, command.new_text = map(_unescape_command_tags, sections)
            else:
                self.errors.append(ParseError(
                    message=f"<edit id={cmd_id}> 缺少正文（<old>/<new>）",
                    kind="missing_edit_body",
                    raw=raw[:100],
                ))
                return None

        # mkdir / touch / copy / bash / recall 自闭合，无正文

        # Only accepted commands own an ID. A malformed command has no effect
        # and may be corrected using the same ID on the next response.
        if repeated:
            return command
        self._dsml_allocator.note(cmd_id)
        self._seen_ids.add(cmd_id)
        self._seen_ids_order.append(cmd_id)
        if len(self._seen_ids_order) > MAX_SEEN_IDS:
            oldest = self._seen_ids_order.popleft()
            self._seen_ids.discard(oldest)

        return command


    def _parse_dsml_block(self, block: str) -> list[Command]:
        errors_at_entry = len(self.errors)
        commands: list[Command] = []
        # 两种 DSML 语法按出现位置合并：第 8 轮之前只取其一，同一个
        # calls 块里标准 invoke 与属性式 bare invoke 混用时后者会被丢弃。
        # 属性式正则可能截到标准 invoke 的前缀（止于首个 </parameter>），
        # 其正文含 DSML 标记，用老条件排除；起始相同取较短者（第 9 轮）。
        # 注意：finditer 是不重叠扫描，标准正则一旦从属性式 opener
        # 跨接到后一个 invoke 的 closer，就会吞掉后一个 invoke 的
        # 起始位置；所以按起始位置 +1 步进重叠收集，否则排序再优
        # 也找不回被跨接吞掉的第二个调用。
        def _overlapping(regex):
            found = []
            pos = 0
            while True:
                m = regex.search(block, pos)
                if m is None:
                    break
                found.append(m)
                pos = m.start() + 1
            return found

        candidates = [(m.start(), 0, m) for m in _overlapping(_DSML_INVOKE_RE)]
        candidates += [(m.start(), 1, m) for m in _overlapping(_DSML_INVOKE_ATTR_RE)
                       if DSML_MARK not in m.group("body")]
        candidates.sort(key=lambda item: (item[0], item[2].end()))
        matches: list = []
        last_end = -1
        for start, _kind, match in candidates:
            if start < last_end:
                continue
            matches.append(match)
            last_end = match.end()
        if not matches and ("<｜DSML｜" in block and "invoke" in block):
            self.errors.append(ParseError(
                message="DSML calls 块中未解析出任何可执行的 invoke",
                kind="dsml_invalid", raw=block[:200]))
            return commands
        for match in matches:
            errors_before = len(self.errors)
            tool = (match.group("name") or "").strip()
            if tool.startswith("tf-"):
                tool = tool[3:]
            params = {m.group(1): m.group("value")
                      for m in _DSML_ATTR_RE.finditer(match.group("attrs") or "")}
            envelope_id = params.get("id")
            typed: dict = {}
            param_matches = list(_DSML_PARAM_RE.finditer(match.group("body")))
            # 参数标记覆盖校验（第 9 轮）：body 里的 parameter opener
            # 多于已匹配的完整 parameter 元素时，必有未闭合的 parameter
            # （如 content 缺 closer）；此时 finditer 只返回了已闭合的
            # 部分，若直接建命令会以空值派发一次成功的空写/空命令。
            # 必须报 dsml_invalid 并停批，不得用 continue 跳过。
            param_openers = len(re.findall(r"<｜DSML｜\s*parameter\b",
                                           match.group("body")))
            if param_openers > len(param_matches):
                self.errors.append(ParseError(
                    message="DSML invoke 中存在未闭合的 parameter 标记",
                    kind="dsml_invalid", raw=match.group("body")[:200]))
                break
            invalid_param = False
            for m in param_matches:
                params[m.group("name")] = m.group("value")
                if m.group("strflag") == "false":
                    try:
                        decoded = json.loads(m.group("value"),
                                             parse_constant=_reject_json_constant)
                        if not _all_finite(decoded):
                            raise ValueError("non-finite number")
                        typed[m.group("name")] = decoded
                    except (ValueError, TypeError, RecursionError):
                        self.errors.append(ParseError(
                            message=f"DSML 参数 {m.group('name')} 声明 string=\"false\" 但正文不是合法 JSON",
                            kind="dsml_invalid", raw=m.group("value")[:200]))
                        invalid_param = True
                        break
            if invalid_param:
                # 参数解码失败：不构建这条 invoke，并停下本批后续
                # 提取（与下方首错停批同一语义，不能用 continue
                # 跳过检查、让下一条越过错误被构建）。
                break
            body_attr_names: set = set()
            if not param_matches:
                # 属性式变体把参数直接写在 invoke 标签的 > 之后、正文位置。
                # 这些属性名同样属于工具参数，需并入 param_names，否则注册表
                # 分支会把业务 id 误当信封元数据剔掉（第 9 轮）。
                body_attrs = {m.group(1): m.group("value")
                              for m in _DSML_ATTR_RE.finditer(match.group("body"))}
                params.update(body_attrs)
                body_attr_names = set(body_attrs)
            if not tool:
                self.errors.append(ParseError(
                    message="DSML invoke 缺少 name 属性，无法确定工具",
                    kind="dsml_invalid", raw=block[:200]))
                break
            cmd = self._build_dsml_command(tool, params, block, typed,
                                           envelope_id=envelope_id,
                                           param_names={m.group("name") for m in param_matches} | body_attr_names)
            if cmd is not None:
                commands.append(cmd)
            if len(self.errors) > errors_before:
                # 批次内首错即停：前一条调用已畸形时，后续调用不得越过它执行。
                break
        markers = len(re.findall(r"<｜DSML｜\s*invoke\b", block))
        if markers > len(matches) and len(self.errors) == errors_at_entry:
            # 块内有 invoke 标记未被任何一种形式匹配到（自闭合/残缺），
            # 不能静默吞掉，按 dsml_invalid 报错。
            self.errors.append(ParseError(
                message="DSML 块中存在无法解析的 invoke 标记",
                kind="dsml_invalid", raw=block[:200]))
        return commands

    def set_extra_tools(self, names) -> None:
        """刷新 DSML 可接受的注册表工具名（随 load_tools 等动态变化）。"""
        self._extra_tools = frozenset(names or ())

    def note_executed_ids(self, ids) -> None:
        """恢复会话时把 DSML 自动 id 计数器推过已执行区段。

        只推进计数器，不动 _seen_ids：已执行 id 的重放/冲突判定由
        agent 层的回执账本负责，解析器层重复登记会把合法重放
        误判为 id 重复。
        """
        for value in ids:
            text = str(value)
            self._dsml_allocator.note(text)
            if text.isascii() and text.isdecimal() and int(text) > 800000:
                self._dsml_allocator.seq = max(self._dsml_allocator.seq, int(text) - 800000)

    def _dsml_auto_id(self) -> str:
        while True:
            self._dsml_allocator.seq += 1
            candidate = str(800000 + self._dsml_allocator.seq)
            if candidate not in self._seen_ids and candidate not in self._dsml_allocator.used:
                return candidate

    def _build_dsml_command(self, tool: str, params: dict, raw: str,
                            typed: Optional[dict] = None,
                            envelope_id: Optional[str] = None,
                            param_names: "frozenset | set | None" = None) -> Optional[Command]:
        if tool not in TOOLS and tool not in self._extra_tools:
            self.errors.append(ParseError(
                message=f"DSML 调用了未知工具: {tool}", kind="dsml_invalid", raw=raw[:200]))
            return None
        # 回执 id 优先取 invoke 标签属性上的信封 id；参数元素里的
        # id 可能是工具 schema 自带参数（注册表/自定义工具），不能
        # 一律按回执 id 消费或校验。无信封 id 时：内置工具沿用参数 id，
        # 注册表工具则自动分配回执 id、参数 id 留在负载里（第 8 轮）。
        if envelope_id is None and tool in self._extra_tools:
            raw_id = None
        else:
            raw_id = envelope_id if envelope_id is not None else params.get("id")
        if raw_id is not None and raw_id.strip():
            cmd_id = raw_id.strip()
            if not cmd_id.isascii() or not cmd_id.isdecimal() or len(cmd_id) > 32:
                # 显式给出的畸形 id 必须报错，不能悄悄换成自动 id：
                # 否则同一调用重试时会绕过防重复执行的回执校验。
                self.errors.append(ParseError(
                    message=f"DSML id={cmd_id!r} 不是合法的十进制 id",
                    kind="invalid_id", raw=raw[:100]))
                return None
        else:
            cmd_id = self._dsml_auto_id()
        repeated = cmd_id in self._seen_ids
        if repeated and not (self._check_receipt and self._check_receipt(tool)):
            self.errors.append(ParseError(
                message=f"id={cmd_id} 重复", kind="duplicate_id", raw=raw[:100]))
            return None
        # match="file" 只约束内置 edit 协议；注册表工具的 match 是其
        # schema 自带参数（如 match="exact"），不得被全局守卫拦截（第 8 轮）。
        if (tool not in self._extra_tools and "match" in params
                and (tool != "edit" or params["match"] != "file")):
            self.errors.append(ParseError(
                message='match 仅支持 tf-edit 的 match="file"',
                kind="invalid_match", raw=raw[:100]))
            return None
        if tool == "recall":
            ref = params.get("ref")
            if ref is None or not ref.strip():
                self.errors.append(ParseError(
                    message=f"<recall id={cmd_id}> 缺少 ref 属性",
                    kind="missing_ref", raw=raw[:100]))
                return None
            if params.get("query") == "":
                self.errors.append(ParseError(
                    message=f"<recall id={cmd_id}> query 不能为空",
                    kind="invalid_query", raw=raw[:100]))
                return None
        path = params.get("path")
        dest = params.get("dest") or params.get("destination")
        if tool in ("read", "write", "append", "mkdir", "touch", "copy", "edit") and not path:
            self.errors.append(ParseError(
                message=f"<{tool} id={cmd_id}> 缺少 path 属性", kind="missing_path", raw=raw[:100]))
            return None
        if tool == "copy" and not dest:
            self.errors.append(ParseError(
                message=f"<copy id={cmd_id}> 缺少 dest 属性", kind="missing_dest", raw=raw[:100]))
            return None
        command = Command(
            id=cmd_id, tool=tool, path=path, dest=dest,
            need_result=params.get("need_result") == "true",
            raw=raw,
            repeated_id=repeated,
        )
        if tool == "bash":
            command.cmd = params.get("cmd") or params.get("command")
            if not command.cmd:
                self.errors.append(ParseError(
                    message=f"<bash id={cmd_id}> 缺少 cmd 属性", kind="missing_cmd", raw=raw[:100]))
                return None
        elif tool == "python":
            command.cmd = _unescape_command_tags(params.get("code") or params.get("cmd") or params.get("content") or "")
            command.ref = params.get("ref")
        elif tool in ("write", "append"):
            command.content = _unescape_command_tags(params.get("content") or params.get("text") or "")
        elif tool == "edit":
            old = params["old_text"] if "old_text" in params else params.get("old")
            new = params["new_text"] if "new_text" in params else params.get("new")
            if old is None or new is None:
                self.errors.append(ParseError(
                    message=f"<edit id={cmd_id}> DSML 形式需要 old/new 参数",
                    kind="missing_edit_sections", raw=raw[:200]))
                return None
            command.old_text, command.new_text = _unescape_command_tags(old), _unescape_command_tags(new)
            if params.get("match") == "file":
                command.match = "file"
        elif tool in JSON_TOOLS or tool in self._extra_tools:
            # DSML 信封的 id 属性只标识调用，不进入工具参数。内置 JSON 工具的
            # schema 不接受多余键（update_plan 的 validate_plan 会拒绝），维持
            # 剔除；注册表/自定义工具可能自带 id 参数，需原样保留以忠实执行，
            # 只剔除来自信封而非参数元素的 id（第 8 轮）。
            if tool in JSON_TOOLS:
                envelope_keys = ("id", "need_result")
            elif envelope_id is not None and "id" not in (param_names or ()):
                envelope_keys = ("id", "need_result")
            else:
                envelope_keys = ("need_result",)
            payload = {k: (typed or {}).get(k, v) for k, v in params.items()
                       if k not in envelope_keys}
            command.content = json.dumps(payload, ensure_ascii=False)
        elif tool == "recall":
            command.ref = params.get("ref")
            command.query = params.get("query")
        if tool in ("read", "recall"):
            ranges = ((("offset", "0", 0, None, "非负整数"),
                       ("limit", "8000", 1, 200000, "1..200000之间的整数")) if tool == "recall" else
                      (("offset", None, 1, None, "从1开始的整数行号"),
                       ("limit", None, 1, None, "正整数行数")))
            for name, default, minimum, maximum, requirement in ranges:
                value = params.get(name, default)
                if value is None:
                    continue
                if not value.isascii() or not value.isdecimal():
                    self.errors.append(ParseError(
                        message=f"<{tool} id={cmd_id}> {name} 必须是{requirement}",
                        kind=f"invalid_{name}", raw=raw[:100]))
                    return None
                number = int(value)
                if number < minimum or (maximum is not None and number > maximum):
                    self.errors.append(ParseError(
                        message=f"<{tool} id={cmd_id}> {name} 必须是{requirement}",
                        kind=f"invalid_{name}", raw=raw[:100]))
                    return None
                setattr(command, name, number)
        if repeated:
            return command
        self._dsml_allocator.note(cmd_id)
        self._seen_ids.add(cmd_id)
        self._seen_ids_order.append(cmd_id)
        if len(self._seen_ids_order) > MAX_SEEN_IDS:
            oldest = self._seen_ids_order.popleft()
            self._seen_ids.discard(oldest)
        return command

    def reset(self):
        """重置解析器（新会话时调用）。"""
        self.buffer = ""
        self.errors.clear()
        self._seen_ids.clear()
        self._seen_ids_order.clear()


def _unescape_command_tags(text: str) -> str:
    r"""还原正文中按协议转义的命令标签（`<\/tf-` → `</tf-`，旧标签同理）。

    模型被要求把正文字面出现的 `</tf-write>` 写成 `<\/tf-write>`，防止被
    close-tag 扫描提前截断；解析成功后在这里还原成模型真正想落盘的内容。
    """
    return text.replace("<\\/tf-", "</tf-").replace("<\\/write>", "</write>").replace("<\\/edit>", "</edit>")


def _parse_attrs(attrs: str) -> dict[str, str]:
    """Parse quoted XML-like attributes without treating escaped quotes as terminators."""
    result: dict[str, str] = {}
    i = 0
    n = len(attrs or "")
    while i < n:
        while i < n and attrs[i].isspace():
            i += 1
        name_start = i
        if i >= n or not (attrs[i].isalpha() or attrs[i] == "_"):
            i += 1
            continue
        i += 1
        while i < n and (attrs[i].isalnum() or attrs[i] in "_-"):
            i += 1
        name = attrs[name_start:i]
        while i < n and attrs[i].isspace():
            i += 1
        if i >= n or attrs[i] != "=":
            continue
        i += 1
        while i < n and attrs[i].isspace():
            i += 1
        if i >= n or attrs[i] not in ('"', "'"):
            continue
        quote = attrs[i]
        i += 1
        value_chars: list[str] = []
        escaped = False
        while i < n:
            ch = attrs[i]
            i += 1
            if escaped:
                if ch == quote:
                    # The scanner treats this as an escaped delimiter. Deliver
                    # its literal quote, retaining ordinary Windows backslashes.
                    value_chars.pop()
                value_chars.append(ch)
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                value_chars.append(ch)
                continue
            if ch == quote:
                break
            value_chars.append(ch)
        entities = {'quot': '"', 'apos': "'", 'lt': '<', 'gt': '>', 'amp': '&'}
        result[name] = re.sub(r'&(quot|apos|lt|gt|amp);',
                              lambda match: entities[match.group(1)], ''.join(value_chars))
    return result
