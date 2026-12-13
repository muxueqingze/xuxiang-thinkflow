"""
ThinkFlow Parser — 流式命令块解析器

逐字符扫描 thinking 流，提取 XML 格式的命令块。
状态机处理流式输入，支持不完整命令的缓冲等待。
"""

import re
from collections import OrderedDict
from dataclasses import dataclass
from html import escape
from io import StringIO
from typing import Callable, Optional

from .recall import RECALL_MAX_CHARS, RECALL_PAGE_CHARS


# 支持的工具类型。append/touch/copy 属于可预测的确定性流式工具。
SEARCH_TOOLS = ("grep", "glob", "list_files")
JSON_TOOLS = ("update_plan", *SEARCH_TOOLS, "check")
FILE_WRITES = ("write", "append", "mkdir", "touch", "copy", "edit")
TOOLS = ("read", *FILE_WRITES, "bash", "python", "recall", *JSON_TOOLS)

# 最大缓冲区大小（防止格式错误导致无限增长）
MAX_BUFFER_SIZE = 2 * 1024 * 1024  # 2MB

# id 去重窗口：戳记单调递增，只需防近期重复，长会话不让集合无限增长。
MAX_SEEN_IDS = 512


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
    glob: str | None = None
    edits: list[dict[str, str]] | None = None
    cwd: str | None = None


PARSER_ERROR_KINDS = frozenset({
    "buffer_overflow", "incomplete_tag", "unclosed_block", "missing_id",
    "invalid_id", "duplicate_id", "invalid_injected", "missing_path",
    "missing_dest", "missing_cmd", "missing_edit_sections", "missing_edit_body",
    "missing_ref", "invalid_offset", "invalid_limit", "invalid_query", "invalid_match", "mixed_tool_markup",
    "inline_thought",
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


def escape_attribute(value) -> str:
    """Double-quoted command attributes use only entities accepted by parse_attributes."""
    return escape(str(value), quote=False).replace('"', "&quot;")


def find_tag_end(text: str, start: int) -> int:
    """Locate a closing > outside quoted attributes in both execution and display."""
    quote, escaped = "", False
    for index in range(start, len(text)):
        ch = text[index]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif quote:
            if ch == quote:
                quote = ""
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ">":
            return index
    return -1


EDIT_DIVIDER_RE = re.compile(r'</old>\s*<new>')
EDIT_PAIR_RE = re.compile(r'</new>\s*<old>')


def _edit_sections(body: str, *, whole_file: bool) -> list[dict[str, str]]:
    """Split exact edit delimiters, leaving all other markup in the payload."""
    if not body.startswith('<old>') or not body.endswith('</new>'):
        return []
    inside = body[len('<old>'):-len('</new>')]
    pairs = []
    for part in ([inside] if whole_file else EDIT_PAIR_RE.split(inside)):
        pieces = EDIT_DIVIDER_RE.split(part, maxsplit=2)
        if len(pieces) != 2:
            return []
        old, new = map(_unescape_command_tags, pieces)
        pairs.append({'old_text': old, 'new_text': new})
    return pairs


MIXED_TOOL_PREFIX = "<tool_call>tf-"


def command_tag_prefixes(allow_legacy_tags: bool, plugin_tools: tuple[str, ...]) -> tuple[str, ...]:
    # Recognize the malformed wrapper on both streams so a split prefix
    # cannot leak as an answer. It is never translated into a command.
    prefixes = tuple(f"<tf-{tool}" for tool in (*TOOLS, *plugin_tools))
    prefixes += tuple(MIXED_TOOL_PREFIX + tool for tool in (*TOOLS, *plugin_tools))
    if allow_legacy_tags:
        prefixes += tuple(f"<{tool}" for tool in TOOLS)
    return prefixes


def command_tag_pattern(prefixes):
    """An incomplete prefix can end at a chunk boundary, including a split />."""
    names = "|".join(re.escape(prefix[1:]) for prefix in prefixes)
    return re.compile(r"<(?P<name>" + names + r")(?=\s|/?>|/?$)")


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
                 plugin_tools: tuple[str, ...] = (), reasoning: bool = False):
        self.buffer = ""
        self._reasoning = reasoning
        self._line_start = True
        self._check_names = ("<tf-check", "<check") if allow_legacy_tags else ("<tf-check",)
        self.errors: list[ParseError] = []
        self._seen_ids: OrderedDict[str, None] = OrderedDict()
        self._check_receipt = check_receipt
        self.allow_legacy_tags = allow_legacy_tags
        self.tools = (*TOOLS, *plugin_tools)
        self.json_tools = (*JSON_TOOLS, *plugin_tools)
        self.tag_prefixes = command_tag_prefixes(allow_legacy_tags, plugin_tools)
        self.tag_start_re = command_tag_pattern(self.tag_prefixes)

    @property
    def buffer(self) -> str:
        return self._incoming.getvalue()

    @buffer.setter
    def buffer(self, value: str):
        self._incoming = StringIO()
        self._incoming.write(value)
        self._waiting_for = ""

    def _wait_for(self, delimiter):
        self._waiting_for = delimiter
        self._overlap = self.buffer[-len(delimiter):]
        self._checking = self.buffer.startswith(self._check_names)

    @property
    def pending_check(self) -> bool:
        """Once a condition opens, other channels may not overtake its verdict."""
        return self._checking if self._waiting_for else self.buffer.startswith(self._check_names)

    def possible_check(self, suffix: str = "") -> bool:
        """A partial name is still ambiguous, e.g. <tf-c may start copy."""
        if not 0 < self._incoming.tell() < len("<tf-check"):
            return False
        fragment = self.buffer + suffix[:len("<tf-check")]
        return any(name.startswith(fragment) and name != fragment for name in self._check_names)

    def opens_check(self, suffix: str) -> bool:
        return (self.buffer + suffix[:len("<tf-check")]).startswith(self._check_names)

    def only_check_possible(self) -> bool:
        return self.possible_check() and not any(
            tag.startswith(self.buffer) and tag not in self._check_names for tag in self.tag_prefixes)

    def feed(self, text: str) -> list[Command]:
        """
        喂入一段 thinking 文本，返回这段文本中提取到的完整命令列表。

        不完整的命令块会保留在缓冲区，等待后续输入。
        """
        self._incoming.write(text)
        if self._incoming.tell() > MAX_BUFFER_SIZE:
            self.errors.append(ParseError(
                message=f"缓冲区超过上限 {MAX_BUFFER_SIZE}，可能有未闭合标签。清空缓冲区。",
                raw=self.buffer[:200],
                kind="buffer_overflow",
            ))
            self.buffer = ""
            return []

        if self._waiting_for:
            # Do not copy the accumulated file for each token. Inspect only the
            # delta and the suffix which could complete a split closing tag.
            window = self._overlap + text
            if self._waiting_for not in window:
                self._overlap = window[-len(self._waiting_for):]
                return []
            self._waiting_for = ""
        commands: list[Command] = []

        while True:
            cmd = self._extract_next()
            if cmd is None:
                break
            commands.append(cmd)

        return commands

    def flush(self) -> Optional[ParseError]:
        """
        流结束后调用。检查缓冲区中是否有残留的不完整命令块。

        返回 None 表示干净。返回 ParseError 表示有残缺命令。
        """
        self._line_start = True
        self._waiting_for = ""
        if not self.buffer.strip():
            self.buffer = ""
            return None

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
            self._consume_prose(start)

        if self.buffer in self.tag_prefixes:
            return None  # The tool name may still be growing across chunks.
        if not self._line_start:
            # A complete command may start a reasoning line or follow a real
            # command. A tag embedded in prose may just describe a future action.
            self.errors.append(ParseError(
                message="思考行内的标签未执行。讨论写法用反引号，条件成立才执行时先检查再写入。",
                kind="inline_thought",
            ))
            self.buffer = ""
            return None

        if self.buffer.startswith(MIXED_TOOL_PREFIX):
            self.errors.append(ParseError(
                message='混用了 tool_call 包装和 tf-* 命令，未执行。请直接发完整标签，例如 <tf-read id="N" path="文件名" />，用新戳记替换 N。',
                kind="mixed_tool_markup",
            ))
            self.buffer = ""
            return None

        parsed = self._parse_open_tag(0)
        if parsed is None:
            self._wait_for(">")
            return None
        tool, prefix, attrs_str, self_closing, tag_end = parsed
        content, end = None, tag_end
        if not self_closing:
            close_tag = f"</{prefix}{tool}>"
            close_pos = self.buffer.find(close_tag, tag_end)
            if close_pos < 0:
                self._wait_for(close_tag)
                return None
            content = self.buffer[tag_end:close_pos]
            end = close_pos + len(close_tag)
        raw, self.buffer = self.buffer[:end], self.buffer[end:]
        return self._build_command(tool, attrs_str, content, raw)

    def _find_open_start(self) -> Optional[int]:
        """Find the first executable ThinkFlow tag candidate in the buffer."""
        match = self.tag_start_re.search(self.buffer)
        return match.start() if match else None

    def _consume_prose(self, count: int) -> None:
        if self._reasoning:
            _, newline, last = self.buffer[:count].rpartition("\n")
            if newline or last.strip():
                self._line_start = not last.strip()
        self.buffer = self.buffer[count:]

    def _keep_possible_tag_tail(self) -> None:
        start = self.buffer.rfind("<")
        tail = self.buffer[start:]
        if start < 0 or not any(prefix.startswith(tail) for prefix in self.tag_prefixes):
            start = len(self.buffer)
        self._consume_prose(start)

    def _parse_open_tag(self, start: int) -> Optional[tuple[str, str, str, bool, int]]:
        tag_end = find_tag_end(self.buffer, start + 1)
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
        if tool not in self.tools:
            return None
        return tool, prefix, attrs_str.strip(), self_closing, tag_end + 1

    def _build_command(
        self, tool: str, attrs_str: str,
        content: Optional[str], raw: str
    ) -> Optional[Command]:
        """从提取的标签属性和正文构建 Command 对象。"""
        attrs = parse_attributes(attrs_str)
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
        if (tool == "read" or tool in FILE_WRITES) and not path:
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

        if tool == "python":
            cmd_str = _unescape_command_tags(content or "")
        if tool in ("bash", "python") and (not cmd_str or cmd_str.isspace()):
            required = "cmd 属性" if tool == "bash" else "标签之间的 Python 源码"
            self.errors.append(ParseError(
                message=f"<{tool} id={cmd_id}> 缺少 {required}",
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

        if tool == "read":
            command.glob = attrs.get("glob")
        if tool in ("bash", "python"):
            command.cwd = attrs.get("cwd")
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
                      ("limit", str(RECALL_PAGE_CHARS), 1, RECALL_MAX_CHARS,
                       f"1..{RECALL_MAX_CHARS}之间的整数")) if tool == "recall" else (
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
        if tool in ("write", "append") or tool in self.json_tools:
            command.content = _unescape_command_tags(content or "")

        elif tool == "edit":
            if content:
                pairs = _edit_sections(content.strip(), whole_file=command.match == "file")
                if not pairs:
                    self.errors.append(ParseError(
                        message=(f"edit id={cmd_id} 没有执行。先用 </old> 结束旧文本，再写 <new>。"
                                 "同文件多处修改可顺序列出多对，整文件比较限一对。格式如下。"
                                 '<tf-edit id="N" path="文件"><old>原文</old><new>新文</new></tf-edit>。'
                                 "只重发未完成的修改，保留已成功的操作。"),
                        kind="missing_edit_sections",
                        raw=raw[:200],
                    ))
                    return None
                if len(pairs) == 1:
                    command.old_text = pairs[0]['old_text']
                    command.new_text = pairs[0]['new_text']
                else:
                    command.edits = pairs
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
        if not repeated:
            self._seen_ids[cmd_id] = None
            if len(self._seen_ids) > MAX_SEEN_IDS:
                self._seen_ids.popitem(last=False)
        return command

    def reset(self):
        """重置解析器（新会话时调用）。"""
        self.buffer = ""
        self._line_start = True
        self.errors.clear()
        self._seen_ids.clear()


def _unescape_command_tags(text: str) -> str:
    r"""还原正文中按协议转义的命令标签（`<\/tf-` → `</tf-`，旧标签同理）。

    模型被要求把正文字面出现的 `</tf-write>` 写成 `<\/tf-write>`，防止被
    close-tag 扫描提前截断；解析成功后在这里还原成模型真正想落盘的内容。
    """
    return text.replace("<\\/tf-", "</tf-").replace("<\\/write>", "</write>").replace("<\\/edit>", "</edit>")


def parse_attributes(attrs: str) -> dict[str, str]:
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
