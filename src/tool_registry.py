"""Dynamic tool registry for ThinkFlow.

The registry keeps provider schemas and execution handlers together. It lets
ThinkFlow expose more interfaces without turning the agent loop into a long
if/elif chain.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
import os
from typing import Awaitable, Callable, NamedTuple
import uuid

from .executor import ExecutionResult
from .recall import RECALL_MAX_CHARS, RECALL_PAGE_CHARS


def integer_argument(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def clipped_text(text: str, limit: int, note: str, *, truncated=False) -> str:
    if not truncated and len(text) <= limit:
        return text
    return f"{text[:limit]}\n\n[THINKFLOW TRUNCATED] {note}"


class ToolResult(str):
    """Text-compatible tool output with explicit execution status."""

    def __new__(cls, content: str, *, success: bool = True):
        result = super().__new__(cls, content)
        result.success = success
        result.error = "" if success else content
        return result

    @classmethod
    def failure(cls, error: str) -> "ToolResult":
        return cls(error, success=False)


ToolHandler = Callable[..., Awaitable[str | ToolResult | ExecutionResult]]

TOOL_KIND_INPUT = "input"
TOOL_KIND_OUTPUT = "output"
TOOL_KIND_EXEC = "exec"
TOOL_KIND_GENERATE = "generate"
TOOL_KIND_STATE = "state"

TOOL_FLOW_DELAYED = "delayed"
TOOL_FLOW_BLOCKING = "blocking"
TOOL_FLOW_CONFIRM = "confirm"

TOOL_RISK_LOW = "low"
TOOL_RISK_MEDIUM = "medium"
TOOL_RISK_HIGH = "high"

@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str | Callable[[], str]
    parameters: dict
    kind: str = TOOL_KIND_INPUT
    flow: str = TOOL_FLOW_BLOCKING
    risk: str = TOOL_RISK_LOW
    handler: ToolHandler | None = None
    pass_call_id: bool = False
    available: Callable[[], bool] | None = None
    write_target: str | None = None  # Path argument for task-scoped file conditions.
    unavailable_reason: str = ""

    def without_handler(self) -> dict:
        return {
            "name": self.name,
            "description": self.description() if callable(self.description) else self.description,
            # Resolve the current instance schema on each export. A provider may
            # adapt its own copy without changing dispatch or another agent.
            "parameters": deepcopy(self.parameters),
        }


class ToolRegistry:
    """Provider-neutral tool registry."""

    def __init__(self):
        self._tools: dict[str, ToolSpec] = {}
        self._overrides: set[str] = set()

    def register(self, spec: ToolSpec, handler: ToolHandler, *, pass_call_id: bool | None = None) -> None:
        if spec.write_target is not None:
            if not spec.write_target or spec.write_target not in spec.parameters.get("properties", {}):
                raise ValueError(f"{spec.name} needs a declared write_target argument")
            # A file-producing extension must participate in effect ordering,
            # approval, reply confirmation and failure barriers even by default.
            if spec.kind in (TOOL_KIND_INPUT, TOOL_KIND_STATE):
                spec = replace(spec, kind=TOOL_KIND_OUTPUT)
        if spec.name in self._tools:
            self._overrides.add(spec.name)
        self._tools[spec.name] = replace(spec, handler=handler,
                                         pass_call_id=spec.pass_call_id if pass_call_id is None else pass_call_id)

    def has(self, name: str) -> bool:
        return name in self._tools

    def registration(self, name: str) -> ToolSpec | None:
        """Read-only registration identity. Compare with 'is' across an awaited approval."""
        return self._tools.get(name)

    def is_override(self, name: str) -> bool:
        """A replacement handler owns its contract, even under a built-in name."""
        return name in self._overrides

    def availability_error(self, name: str) -> str:
        spec = self._tools.get(name)
        if spec is None:
            return f"未知工具: {name}"
        if spec.available is not None and not spec.available():
            return spec.unavailable_reason or f"Tool is currently unavailable: {name}"
        return ""

    def is_available(self, name: str) -> bool:
        return not self.availability_error(name)

    def available_names(self, *, allow=(), deny=()) -> set[str]:
        return {name for name in self._tools
                if (not allow or name in allow) and name not in deny and self.is_available(name)}

    def schemas(self, *, names=None, exclude=()) -> list[dict]:
        return [tool.without_handler() for name, tool in self._tools.items()
                if (names is None or name in names) and name not in exclude]

    def _metadata(self, name: str):
        """An installed registration always wins, including a replaced built-in."""
        if spec := self._tools.get(name) or BUILTINS_BY_NAME.get(name):
            return spec
        return _CUSTOM if name.startswith("custom_") else _HISTORY.get(name, _DEFAULT)

    def kind(self, name: str) -> str:
        return self._metadata(name).kind

    def kind_map(self) -> dict[str, str]:
        return {name: spec.kind for name, spec in self._tools.items()}

    def write_target(self, name: str) -> str | None:
        spec = self._tools.get(name)
        return spec.write_target if spec else None

    def information_only(self, name: str) -> bool:
        # A historical label cannot authorize an optimistic reply about a missing extension.
        spec = self._tools.get(name)
        return spec is not None and spec.kind == TOOL_KIND_INPUT and spec.flow == TOOL_FLOW_BLOCKING

    def affects_workspace(self, name: str) -> bool:
        return self.kind(name) in (TOOL_KIND_OUTPUT, TOOL_KIND_EXEC, TOOL_KIND_GENERATE)

    def flow(self, name: str, *, native: bool = False) -> str:
        flow = self._metadata(name).flow
        return TOOL_FLOW_BLOCKING if native and flow == TOOL_FLOW_DELAYED else flow

    def flow_map(self) -> dict[str, str]:
        return {name: spec.flow for name, spec in self._tools.items()}

    def risk(self, name: str) -> str:
        return self._metadata(name).risk

    def risk_map(self) -> dict[str, str]:
        return {name: spec.risk for name, spec in self._tools.items()}

    def openai_tools(self, *, names=None) -> list[dict]:
        return [{"type": "function", "function": schema} for schema in self.schemas(names=names)]

    def anthropic_tools(self, *, names=None) -> list[dict]:
        return [
            {
                "name": schema["name"],
                "description": schema["description"],
                "input_schema": schema["parameters"],
            }
            for schema in self.schemas(names=names)
        ]

    async def execute(self, name: str, tool_input: dict, *, call_id: str = "") -> ToolResult | ExecutionResult:
        if error := self.availability_error(name):
            return ToolResult.failure(error)
        spec = self._tools[name]
        try:
            # Keep the original arguments intact for provider history and replay.
            arguments = deepcopy(tool_input)
            result = (await spec.handler(arguments, call_id=call_id or uuid.uuid4().hex)
                      if spec.pass_call_id else await spec.handler(arguments))
        except Exception as exc:
            return ToolResult.failure(f"{name} failed: {exc}")
        if isinstance(result, ExecutionResult):
            # Recording redacts text and assigns receipt-local output references.
            return replace(result, output_refs=result.output_refs.copy(), output_sizes=result.output_sizes.copy())
        if isinstance(result, ToolResult):
            return result
        if isinstance(result, str):
            return ToolResult(result)
        return ToolResult.failure(f"{name} returned an unsupported result type: {type(result).__name__}")


BUILTIN_TOOL_SPECS = [
    ToolSpec(
        name="read",
        description="读取文件。offset 从第 1 行起，limit 为行数。给出 glob 时，path 为搜索根目录，只读唯一匹配文件。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径"},
                "glob": {"type": "string", "minLength": 1, "description": "可选，查找并读取唯一匹配的文件"},
                "offset": {"type": "integer", "minimum": 1, "description": "起始行号，从1开始"},
                "limit": {"type": "integer", "minimum": 1, "description": "读取行数"},
            },
            "required": ["path"],
        },
    ),
    ToolSpec(
        name="recall",
        description="用 requests 加 query 从新到旧检索较早用户原话，按引用读取原文、操作记录或已保存工具输出。",
        parameters={
            "type": "object",
            "properties": {
                "ref": {"type": "string", "minLength": 1, "description": "requests、request:1、request:1:input、request:1:receipts、receipt:3（优先错误）或 receipt:3:stdout"},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": RECALL_MAX_CHARS, "default": RECALL_PAGE_CHARS},
                "query": {"type": "string", "minLength": 1,
                          "description": "可选字面关键词；从offset找首个匹配，返回匹配行片段"},
            },
            "required": ["ref"],
        },
    ),
    ToolSpec(
        name="pwd",
        description="显示当前工作目录。用于确认相对路径会从哪里解析。",
        parameters={
            "type": "object",
            "properties": {},
        },
    ),
    ToolSpec(
        name="list_files",
        description="列出目录内容，适合快速了解项目结构。遵守工作区 .gitignore。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目录路径，默认当前工作区"},
                "recursive": {"type": "boolean", "description": "是否递归列出"},
                "max_entries": {"type": "integer", "description": "最多返回多少条"},
            },
        },
    ),
    ToolSpec(
        name="glob",
        description="按 glob 模式查找文件路径，遵守工作区 .gitignore。",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "glob 模式，如 src/**/*.py"},
                "path": {"type": "string", "description": "搜索根目录，默认当前工作区"},
                "max_results": {"type": "integer", "description": "最多返回多少条"},
            },
            "required": ["pattern"],
        },
    ),
    ToolSpec(
        name="grep",
        description="用 Python 正则搜索文本，返回路径、行号和命中行。目录搜索遵守工作区 .gitignore，也可直接指定文件。",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "正则表达式"},
                "path": {"type": "string", "description": "文件或目录路径"},
                "file_glob": {"type": "string", "description": "文件过滤，如 *.py"},
                "case_sensitive": {"type": "boolean", "description": "是否大小写敏感"},
                "max_results": {"type": "integer", "description": "最多返回多少条"},
            },
            "required": ["pattern"],
        },
    ),
    ToolSpec(
        name="bash",
        description="执行 shell 命令并返回 stdout/stderr/exit_code。" + (
            "当前平台使用Windows cmd.exe；用&&依次执行命令，分号不是命令分隔符。不支持Bash heredoc (<<)、tail或单引号引用。"
            "多行Python直接调用python工具传code；已有脚本可在此运行，保留真实退出码。"
            if os.name == "nt" else "当前执行器使用/bin/sh。"),
        kind=TOOL_KIND_EXEC,
        flow=TOOL_FLOW_BLOCKING,
        risk=TOOL_RISK_HIGH,
        parameters={
            "type": "object",
            "properties": {
                "cmd": {"type": "string", "minLength": 1, "description": "要执行的命令"},
                "cwd": {"type": "string", "description": "可选，本次命令的工作目录。相对路径从工作区解析。"},
            },
            "required": ["cmd"],
        },
    ),
    ToolSpec(
        name="python",
        description="直接执行多行Python代码，返回stdout/stderr/exit_code。适合数据变换和集中检查；产物修改使用文件工具以保留版本记录。一段代码可完成多个已知步骤，无须shell转义、heredoc或临时脚本。每次调用是新的Python进程，工作目录与bash相同。",
        kind=TOOL_KIND_EXEC,
        flow=TOOL_FLOW_BLOCKING,
        risk=TOOL_RISK_HIGH,
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "minLength": 1, "description": "多行Python源代码；print需要反馈的结果"},
                "cwd": {"type": "string", "description": "可选，本次执行的工作目录。相对路径从工作区解析。"},
                "ref": {"type": "string", "description": "可选，向 stdin 提供完整用户原文 request:N 或冻结附件输入 request:N:input"},
            },
            "required": ["code"],
        },
    ),
    ToolSpec(
        name="write",
        write_target="path",
        description="新建或完整覆盖文件，创建空文件请用 touch。已有文件须先读取全文。content 中的标签按原文写入。",
        kind=TOOL_KIND_OUTPUT,
        flow=TOOL_FLOW_DELAYED,
        risk=TOOL_RISK_LOW,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径"},
                "content": {"type": "string", "description": "完整文件内容"},
            },
            "required": ["path", "content"],
        },
    ),
    ToolSpec(
        name="append",
        write_target="path",
        description="向文件末尾追加原文，不自动换行。已有文件须先读取全文。",
        kind=TOOL_KIND_OUTPUT,
        flow=TOOL_FLOW_DELAYED,
        risk=TOOL_RISK_LOW,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径"},
                "content": {"type": "string", "description": "要追加的内容"},
            },
            "required": ["path", "content"],
        },
    ),
    ToolSpec(
        name="edit",
        write_target="path",
        description="单处使用 old_text 和 new_text，整文件逐字节比较可加 match=file。多处只传 edits，按同一原文中已读、唯一且互不重叠的片段一次替换。",
        kind=TOOL_KIND_OUTPUT,
        flow=TOOL_FLOW_DELAYED,
        risk=TOOL_RISK_MEDIUM,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径"},
                "old_text": {"type": "string", "description": "要替换的唯一旧文本"},
                "match": {"type": "string", "enum": ["file"], "description": "已知完整旧正文时可指定 file，逐字节相同才替换整份文件"},
                "new_text": {"type": "string", "description": "替换后的新文本"},
                "edits": {"type": "array", "minItems": 1, "items": {
                    "type": "object", "properties": {
                        "old_text": {"type": "string", "minLength": 1},
                        "new_text": {"type": "string"},
                    }, "required": ["old_text", "new_text"], "additionalProperties": False}},
            },
            "required": ["path"],
        },
    ),
    ToolSpec(
        name="mkdir",
        write_target="path",
        description="创建目录，包括父目录。",
        kind=TOOL_KIND_OUTPUT,
        flow=TOOL_FLOW_DELAYED,
        risk=TOOL_RISK_LOW,
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "目录路径"}},
            "required": ["path"],
        },
    ),
    ToolSpec(
        name="touch",
        write_target="path",
        description="创建空文件或更新文件时间戳。",
        kind=TOOL_KIND_OUTPUT,
        flow=TOOL_FLOW_DELAYED,
        risk=TOOL_RISK_LOW,
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "文件路径"}},
            "required": ["path"],
        },
    ),
    ToolSpec(
        name="copy",
        write_target="dest",
        description="复制文件到目标路径。",
        kind=TOOL_KIND_OUTPUT,
        flow=TOOL_FLOW_DELAYED,
        risk=TOOL_RISK_LOW,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "源文件路径"},
                "dest": {"type": "string", "description": "目标文件路径"},
            },
            "required": ["path", "dest"],
        },
    ),
]


BUILTINS_BY_NAME = {spec.name: spec for spec in BUILTIN_TOOL_SPECS}


class _Labels(NamedTuple):
    """Labels for a historical receipt when no live registration exists."""
    kind: str = TOOL_KIND_INPUT
    flow: str = TOOL_FLOW_BLOCKING
    risk: str = TOOL_RISK_LOW


_DEFAULT = _Labels()
_CUSTOM = _Labels(TOOL_KIND_EXEC, TOOL_FLOW_CONFIRM, TOOL_RISK_HIGH)
_HISTORY = {
    "check": _Labels(flow=TOOL_FLOW_DELAYED),
    "update_plan": _Labels(TOOL_KIND_STATE, TOOL_FLOW_DELAYED),
    "load_tools": _Labels(TOOL_KIND_STATE),
    "image_generate": _Labels(TOOL_KIND_GENERATE, risk=TOOL_RISK_MEDIUM),
}
