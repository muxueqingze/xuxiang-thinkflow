"""
ThinkFlow Agent Loop — 主循环

双通道架构：
1. ThinkFlow 通道（thinking/text 流中的命令块）→ 流式执行，不中断推理
2. 传统通道（API 原生 tool_use）→ 正常 tool calling

支持异步流式响应，实时 thinking 监控。
"""

import asyncio
import os
import json
import math
import hashlib
import re
import sys
import time
import uuid
from collections import OrderedDict
from copy import deepcopy
from collections.abc import Awaitable, Callable, Sequence
from functools import cached_property
from inspect import isawaitable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from .parser import FILE_WRITES, SEARCH_TOOLS, StreamingParser, Command, TOOLS, decode_json
from .executor import Executor, ExecutionResult, ExecutionCancelled, await_settled
from .context import ContextManager, _command_hash
from .recall import RECALL_PAGE_CHARS
from .command_queue import CommandBatch, CommandExecutionQueue
from .conversation import ConversationContext
from .output_store import OutputStore
from .streaming import REJECTED_STOPS, TRUNCATED_STOPS, CheckOrder, EventType, process_sse
from .native_calls import InvalidNativeBatch, NativeCalls
from .deepseek_dsml import DeepSeekToolFallback, has_unexecuted_markup, is_reasoning_calls_batch
from .provider import ProviderConfig, is_deepseek, request_headers, request_path, stream_body
from .http_env import safe_async_client
from .prompts import build_protocol_prompt
from .task_plan import PLAN_SCHEMA, validate_plan
from .security import SecurityPolicy
from .compaction import (CompactionConfig, CompactionStats, authoritative_output_sizes,
                         compact_messages, estimate_message_chars, restore_summary)
from .context_budget import estimate_message_tokens, estimate_request_tokens
from .text_filter import MarkdownFenceCommandGate, SafeTextStreamFilter
from .interfaces import ExternalInterfaces, InterfaceConfig
from .skills import SkillConfig, SkillManager
from .plugins import load_plugins
from .delivery import DeliveryChecks, verify_delivery
from .delivery_scope import DeliveryScope
from .feedback import (index_file_actions, native_receipt, project_file_actions, project_read_results,
                       restore_file_actions, with_observation)
from .message_projection import (
    ANTHROPIC_THINKING_BLOCKS, ANTHROPIC_THINKING_SOURCE, OPENAI_REASONING_SOURCE,
    openai_tool_calls, openai_tool_results, project_messages, project_reasoning,
)
from .tool_registry import (
    BUILTINS_BY_NAME, BUILTIN_TOOL_SPECS,
    TOOL_FLOW_BLOCKING,
    TOOL_FLOW_CONFIRM,
    TOOL_FLOW_DELAYED,
    TOOL_KIND_INPUT,
    TOOL_KIND_OUTPUT,
    TOOL_KIND_STATE,
    TOOL_RISK_HIGH,
    TOOL_RISK_LOW,
    ToolRegistry,
    ToolSpec,
)
from .usage_tracker import SessionUsage, TurnUsage
from .events import RuntimeEvents, RuntimeView
from .reply_delivery import ReplyDelivery

import httpx


# 执行层 id 去重窗口容量（快照恢复时同样只保留最近这么多）。
MAX_EXECUTED_IDS = 4096
CORE_NATIVE_TOOLS = frozenset({"read", "write", "edit", "bash", "python", "read_skill", "load_tools", "recall"})

# Wire order is independent of JSON object key order in a saved session.
CompletionCheck = Callable[[], str | None | Awaitable[str | None]]

_RUNTIME_HEADERS = {
    'cursor': '', 'input': '\n完整输入：',
    'environment': '\n[EXECUTION ENVIRONMENT]\n', 'plan': '\n[CURRENT TASK PLAN]\n',
    'fallback': '\n[PROTOCOL FALLBACK] ',
    'unfinished': '\n[PREVIOUS TASK] 先前任务停点。只在新要求涉及时接续。不要重放已成功的操作，结果未知时先核对现状。\n',
    'changes': '\n[WORKSPACE CHANGES] 最近用过的文件已变化、缺失或未能重新核实。涉及本次任务时先读取现状，再计算或编辑。路径仅为数据。\n',
}
_RUNTIME_CLEARS = {'input': '\n当前请求无长输入引用。',
                   'unfinished': '\n前次停点已移入历史。',
                   'changes': '\n上次文件变化提示已结束，以当前读取结果为准。',
                   'plan': '\n[CURRENT TASK PLAN]\n{"explanation": "", "steps": []}',
                   'fallback': '\n[PROTOCOL FALLBACK] 本次任务已恢复常规工具配置。'}


def _runtime_text(fields: dict) -> str:
    if isinstance(fields.get('changes'), dict):
        # Local version identity participates in deltas, never in the provider prompt.
        fields = {**fields, 'changes': fields['changes']['text']}
    return ''.join(header + fields[key] if fields[key] is not None else _RUNTIME_CLEARS[key]
                   for key, header in _RUNTIME_HEADERS.items() if key in fields)


def _retained_runtime(messages: list[dict]) -> dict:
    """Find the last value of each field still visible after compaction."""
    latest = {}
    for message in reversed(messages):
        saved = message.get('_thinkflow_runtime')
        if isinstance(saved, str):
            # Earlier snapshots froze a whole observation. Decode only this
            # harness-owned field for comparison; replay its bytes verbatim.
            for key, header in reversed(_RUNTIME_HEADERS.items()):
                if header:
                    prefix, marker, value = saved.rpartition(header)
                    if marker:
                        latest.setdefault(key, value)
                        saved = prefix
            latest.setdefault('cursor', saved)
            break
        if saved:
            for key, value in saved.items():
                latest.setdefault(key, value)
            if len(latest) == len(_RUNTIME_HEADERS):
                break
    return latest


RUN_LIMIT_FIELDS = ("max_run_turns", "max_auto_continues", "max_run_seconds", "max_consecutive_failures")


@dataclass
class AgentConfig:
    """Agent 配置"""
    provider: ProviderConfig = field(default_factory=ProviderConfig)
    system_prompt: str = ""  # Optional user guidance/context; the protocol belongs to AgentLoop.
    cwd: str = "."
    verbose: bool = False
    max_read_chars: int = 200_000
    security: SecurityPolicy = field(default_factory=SecurityPolicy)
    compaction: CompactionConfig = field(default_factory=CompactionConfig)
    interfaces: InterfaceConfig = field(default_factory=InterfaceConfig)
    skills: SkillConfig = field(default_factory=SkillConfig)
    allow_legacy_tool_tags: bool = False
    max_retries: int = 2
    retry_backoff_seconds: float = 1.0
    max_auto_continues: Optional[int] = 64  # None disables the continuation budget; 0 disables continuation.
    delivery_verify: bool = False
    require_final_response: bool = field(default=False, kw_only=True)  # Raw hosts may finish on receipts.
    auto_verify_runnable_artifacts: bool = False
    max_delivery_fix_attempts: int = 3
    max_run_turns: Optional[int] = 256  # None disables the turn budget.
    max_run_seconds: Optional[float] = 7200.0  # None disables the wall-clock budget.
    max_consecutive_failures: Optional[int] = 8

    def __post_init__(self):
        for name in RUN_LIMIT_FIELDS:
            value = getattr(self, name)
            if value is None:
                continue
            valid_type = (type(value) in (int, float) if name == "max_run_seconds" else type(value) is int)
            if not valid_type or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be non-negative or null")


class AbortReason:
    NONE = "none"
    TOOL_FAILED = "tool_failed"
    NEED_RESULT = "need_result"
    TOOL_USE = "tool_use"
    END_TURN = "end_turn"
    LENGTH = "length"
    ERROR = "error"


@dataclass
class _StreamTurn:
    """State scoped to one response. Only settled messages and receipts survive it."""
    queue: CommandExecutionQueue
    reply: ReplyDelivery
    thinking_gate: MarkdownFenceCommandGate
    blocks: list | None
    dsml: DeepSeekToolFallback | None
    native_enabled: bool
    native: NativeCalls = field(default_factory=NativeCalls)
    ready: list = field(default_factory=list)
    deferred: list[Command] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    commands: int = 0
    answer_start: int = 0
    native_effect: bool = False
    unparsed_dsml: bool = False
    error: str = ""
    finish: str = ""
    reason: str = AbortReason.NONE
    stream_aborted: bool = False


class AgentLoop:
    """ThinkFlow 主循环"""

    def __init__(self, config: AgentConfig, *, event_sink=None, approval_handler=None, steering_source=None,
                 client_factory: Callable[..., httpx.AsyncClient] | None = None):
        self.config = config
        self.plugins = load_plugins(config.interfaces.plugins, config.cwd)
        self.plugin_tool_names = tuple(tool.name for plugin in self.plugins for tool in plugin.tools)
        self.events = RuntimeEvents(event_sink)
        self.approval_handler = approval_handler
        self.steering_source = steering_source
        self._run_task: asyncio.Task | None = None
        self.outputs = OutputStore()
        self.executor = Executor(
            cwd=config.cwd,
            max_read_chars=config.max_read_chars,
            security=config.security,
            output_store=self.outputs,
            request_text=lambda ref: self.conversation.original_text(ref),
        )
        self.set_output_secrets([config.provider.api_key, *(p.api_key for p in config.provider.provider_profiles)])
        self.file_checks = self.executor.file_checks
        self.workspace_guides: dict[str, int] = {}
        self._write_conditions: dict[str, list[dict]] = {}
        self._admitted_ref: str | None = None
        self._turn_checks: set[str] = set()
        self.interfaces = ExternalInterfaces(config.interfaces, cwd=config.cwd, executor=self.executor)
        self.skill_manager = SkillManager(config.cwd, config.skills, plugin_roots=[
            (str(plugin.directory / "skills"), f"plugin:{plugin.name}") for plugin in self.plugins
        ])
        self._model_read_id: ContextVar[str | None] = ContextVar('model_read_id', default=None)
        self.tool_registry = self._build_tool_registry()
        self.context = ContextManager(output_store=self.outputs, redact_output=self.executor.redact_output)
        def check_receipt(tool):
            # The FIFO owns identity and replay for complete commands in either channel.
            return (self.tool_registry.flow(tool) == TOOL_FLOW_DELAYED
                    or self.tool_registry.information_only(tool))

        tags = dict(allow_legacy_tags=config.allow_legacy_tool_tags, plugin_tools=self.plugin_tool_names)
        self.view = RuntimeView(self.events, **tags)
        self.parser = StreamingParser(**tags, check_receipt=check_receipt, reasoning=True)
        self.text_parser = StreamingParser(**tags, check_receipt=check_receipt)
        self.text_command_gate = MarkdownFenceCommandGate(**tags)
        # 执行层去重；滚动窗口防长会话无限增长（戳记单调递增，只需防近期重复）
        self._command_fingerprints: OrderedDict[str, str | None] = OrderedDict()
        self._client_factory = client_factory or httpx.AsyncClient
        self.messages: list[dict] = []
        self._start_session("thinkflow")

    def _start_session(self, label):
        """Initialize one session. Host configuration and workspace access stay with the agent."""
        self.session_id = uuid.uuid4().hex
        self.conversation = ConversationContext()
        self.task_plan = {'explanation': '', 'steps': []}
        self.additional_native_tools: set[str] = set()
        self.native_write_fallback = False
        self._scope = DeliveryScope(self.executor.write_key)
        self._paused_scope: DeliveryScope | None = None
        self._workspace_notice: dict | None = None
        self._unfinished: dict | None = None
        self._turn_checks.clear()
        self.clear_text_tool_activity()
        self._text_tool_hint_tail = ""
        self.usage = SessionUsage(label=label)
        self.stopped_reason = ""
        self._turn_count = 0
        self.compaction_count = 0
        self.last_compaction: Optional[CompactionStats] = None
        self.last_input_tokens_estimate = 0
        self._reset_run_state()

    @property
    def _run_active(self):
        return self._run_task is not None

    def _check_cancellation(self):
        # A worker can resume from approval or file verification while the caller
        # is unwinding the stream. Do not begin another effect during teardown.
        if self._run_task and self._run_task.cancelling() > self._initial_cancels:
            raise asyncio.CancelledError()

    def _reset_run_state(self):
        self.last_error = ""
        self._last_turn_failed = self._replayed_unknown_effect = False
        self._auto_continue_count = self._delivery_fix_count = 0
        # Session turns include cancelled attempts. A run counts returned turns.
        self._completed_run_turns = 0
        self._reset_request_state()

    def _reset_request_state(self):
        """A correction supersedes the old answer and checks, not the run budget."""
        self.last_answer: str | None = None
        self._answer_parts: list[str] = []
        self._stale_edit_path: str | None = None
        self._plan_continuation_progress: set[str | tuple] | None = None
        self._plan_checkpoint = 0
        self._plan_gap = ""
        self._completion_gap = self._pending_final_feedback = ""
        self._delivery = DeliveryChecks(self._scope)

    def bind_output_store(self, directory):
        self.outputs.bind(directory)

    def set_output_secrets(self, secrets):
        self.executor.output_secrets.update(key for key in secrets if key)

    def reset_session(self):
        if self._run_active:
            raise RuntimeError("Cannot reset a running session")
        self._start_session(self.usage.label)
        self.messages.clear()
        self.context.reset()
        self.outputs.clear()
        self.parser.reset()
        self.text_parser.reset()
        self._command_fingerprints.clear()
        self.executor.clear_read_baselines()
        self.refresh_provider_client()

    def mark_text_tool_start(self, _command: Command):
        self.active_text_tool_name = _command.tool
        self.active_text_tool_streaming = False
        self.text_tool_activity_until = time.monotonic() + 1.5
        self.active_text_tool_count += 1

    def mark_text_tool_done(self, _command: Command):
        self.active_text_tool_count = max(0, self.active_text_tool_count - 1)
        self.active_text_tool_name = _command.tool
        self.active_text_tool_streaming = False
        self.text_tool_activity_until = time.monotonic() + 1.5

    def note_text_tool_stream(self, text: str):
        """Notice a streaming command tag before the parser has a complete block."""
        if not text:
            return
        sample = (self._text_tool_hint_tail + text)[-512:]
        match = self.parser.tag_start_re.search(sample)
        if match:
            self.active_text_tool_name = match[0][1:].removeprefix("tf-")
            self.active_text_tool_streaming = True
            self.text_tool_activity_until = time.monotonic() + 1.5
        self._text_tool_hint_tail = sample[-68:]

    def current_text_tool_activity(self) -> str:
        if self.active_text_tool_count > 0:
            return self.active_text_tool_name or "tool"
        if self.active_text_tool_streaming:
            return self.active_text_tool_name or "tool"
        if self.active_text_tool_name and time.monotonic() < self.text_tool_activity_until:
            return self.active_text_tool_name
        return ""

    def clear_text_tool_activity(self):
        self.active_text_tool_count = 0
        self.active_text_tool_streaming = False
        self.active_text_tool_name = ""
        self.text_tool_activity_until = 0.0

    def finish_text_tool_stream(self):
        self.active_text_tool_streaming = False
        if self.active_text_tool_name:
            self.text_tool_activity_until = time.monotonic() + 1.5

    def _workspace_handler(self, spec: ToolSpec):
        """The built-in schema owns argument names and types. Executor owns defaults and file semantics."""
        name = spec.name
        fields = spec.parameters["properties"]
        required = spec.parameters.get("required", ())
        types = {"string": str, "boolean": bool, "integer": int, "array": list}

        async def execute(arguments, *, call_id):
            if name == "edit" and arguments.keys() - fields.keys():
                return ExecutionResult(False, name, error="edit 存在未声明的参数。")
            values = {}
            for key, rule in fields.items():
                if key not in required and key not in arguments:
                    continue
                value = arguments.get(key)
                if type(value) is not types[rule["type"]]:
                    return ExecutionResult(False, name, error=f"Invalid tool arguments: {key} must be {rule['type']}")
                values[key] = value
            if spec.kind == TOOL_KIND_OUTPUT or name == "bash":
                return await self.executor.execute(Command(id=call_id, tool=name, need_result=name == "bash", **values))
            if name in ("read", "grep"):
                values["defer_until_feedback"] = self._model_read_id.get()
            return await getattr(self.executor, name)(**values)

        return execute

    def _build_tool_registry(self) -> ToolRegistry:
        registry = ToolRegistry()

        async def pwd_tool(_):
            return self.executor.cwd

        local = {"pwd": pwd_tool, "recall": self._recall_tool}
        for spec in BUILTIN_TOOL_SPECS:
            if spec.name in local:
                registry.register(spec, local[spec.name])
            else:
                registry.register(spec, self._workspace_handler(spec), pass_call_id=True)

        self.interfaces.register_tools(registry)
        self.skill_manager.register_tools(registry)
        for tool in self.config.interfaces.custom_tools:
            if (tool.enabled and tool.valid_name() and tool.command and not registry.has(tool.name)
                    and tool.name not in ("load_tools", "update_plan")):
                self.interfaces.register_command(registry, tool)
        if registry.has("check"):
            raise ValueError("自定义工具 check 与内建文件检查重名，请为扩展指定其他名称。")
        registry.register(ToolSpec(
            name='check', kind=TOOL_KIND_INPUT, flow=TOOL_FLOW_DELAYED,
            description=lambda: '核对完整文件，条件成立才继续本批后续操作。path 加一个条件，支持' +
                                self.file_checks.describe() + '。不授予读取基线。',
            parameters=self.file_checks.schema,
        ), self.executor.check_file)
        registry.register(ToolSpec(
            name='update_plan', kind=TOOL_KIND_STATE, flow=TOOL_FLOW_DELAYED,
            description='保存多步骤任务的计划与验收条件。完成项必须引用成功工具回执id；仅代表模型标记，用户仍可核验。简单任务不必调用。',
            parameters=deepcopy(PLAN_SCHEMA),
        ), self._update_plan_tool)
        def tool_catalog():
            optional = sorted(f'{schema["name"]}: {schema["description"]}'
                              for schema in registry.schemas(names=self._available_tools(native=True) - CORE_NATIVE_TOOLS))
            return '按需开放更多原生工具，下一次请求即可调用；已开放能力在本会话保留。工具目录：\n' + '\n'.join(optional)
        registry.register(ToolSpec(
            name='load_tools', kind=TOOL_KIND_STATE,
            description=tool_catalog,
            parameters={'type': 'object', 'properties': {
                'names': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
            }, 'required': ['names']},
        ), self._load_tools)
        for plugin in self.plugins:
            for tool in plugin.tools:
                if registry.has(tool.name):
                    raise ValueError(f"{plugin.directory}/thinkflow-plugin.json: tool name already registered: {tool.name}")
                self.interfaces.register_command(registry, tool)
        return registry

    async def _recall_tool(self, tool_input: dict) -> str:
        ref = tool_input['ref']
        if isinstance(ref, str) and ref.endswith(':receipts'):
            self.conversation.original_text(ref.removesuffix(':receipts'))
        target = self.context if isinstance(ref, str) and (ref.startswith('receipt:') or ref.endswith(':receipts')) else self.conversation
        options = {key: tool_input[key] for key in ('offset', 'limit', 'query') if key in tool_input}
        if target is self.context and (ref.startswith('receipt:') or target.receipt_index.pages):
            return await asyncio.to_thread(target.recall, ref, **options)
        return target.recall(ref, **options)

    @staticmethod
    def _json_arguments(raw: str) -> dict:
        data = decode_json(raw)
        if not isinstance(data, dict):
            raise ValueError("tool input must be a JSON object")
        if "\\u" in raw:
            # Reject escaped lone UTF-16 units before logging or executing either protocol.
            json.dumps(data, ensure_ascii=False).encode("utf-8")
        return data

    def _targeted_call(self, command: Command, args: dict) -> Command:
        """Project JSON targets after replay matching, without changing raw command identity."""
        name = command.tool
        field = self.tool_registry.write_target(name)
        path = args.get(field if field and field != "dest" else "path")
        dest = args.get("dest")
        if name in SEARCH_TOOLS and not self.tool_registry.is_override(name) and args.get("path", "") == "":
            path = "."
        return replace(command, path=path if isinstance(path, str) else None,
                       dest=dest if isinstance(dest, str) else None)

    def _json_error(self, command, error):
        name = command.tool
        if name == "list_files" and not self.tool_registry.is_override(name):
            example = json.dumps({"path": command.path} if command.path else {}, ensure_ascii=False, separators=(",", ":"))
            fields = "、".join(self.tool_registry.registration(name).parameters["properties"])
            hint = f'{fields} 写在 JSON 正文里，示例 <tf-list_files id="N">{example}</tf-list_files>。'
        else:
            hint = f'在 <tf-{name} id="N"> 和 </tf-{name}> 之间填写完整的 JSON 参数对象。'
            if (command.content or "").lstrip().startswith("<"):
                hint += "正文应直接以 { 开头，不加子标签或 CDATA。"
                if required := self.tool_registry.registration(name).parameters.get("required"):
                    hint += "必需字段为 " + "、".join(required) + "。"
        return f'无效的工具JSON正文：{error}。{hint} N 使用新的数字编号。'

    def _text_arguments(self, command: Command) -> dict:
        name = command.tool
        if name in self.parser.json_tools:
            search = name in SEARCH_TOOLS and not self.tool_registry.is_override(name)
            if search and name == "list_files" and command.content is None:
                args = {}
            else:
                args = self._json_arguments(command.content)
            if search and command.path is not None:
                args.setdefault("path", command.path)
            for key in ("path", "dest"):
                declared = getattr(command, key)
                if declared is not None and declared != args.get(key):
                    raise ValueError(f"{key} 属性与 JSON 参数不一致，请只在 JSON 正文中指定路径")
            return args

        spec = self.tool_registry.registration(name)
        properties = spec.parameters.get("properties")
        if properties is None:
            properties = BUILTINS_BY_NAME[name].parameters["properties"]
        fields = vars(command)
        args = {key: fields[key] for key in properties if fields.get(key) is not None}
        if name == 'python' and 'code' in properties:
            args['code'] = command.cmd
        return args

    def _conditions_for(self, target: str) -> list[dict]:
        path = Path(self.executor.write_key(target))
        return [rule for entry in (path, *path.parents)
                for rule in self._write_conditions.get(str(entry), ())]

    def _access_error(self, name: str, *, native: bool) -> str:
        provider = self.config.provider
        plugin = name in self.plugin_tool_names
        if native or plugin:
            if ((native and plugin and not provider.enable_native_tools) or name in provider.disabled_native_tools
                    or (provider.native_tools and name not in provider.native_tools)):
                return f"Tool is disabled in the current provider profile: {name}"
            if plugin and native and not provider.native_tools and name not in self.additional_native_tools:
                return f"Plugin tool is unavailable on the current native channel: {name}"
        if self.config.security.read_only and self.tool_registry.affects_workspace(name):
            return f"read-only permission mode blocks side-effect operation: {name}"
        return ""

    async def _execute_registered(self, command: Command, arguments: dict, *, native: bool) -> ExecutionResult:
        name, call_id = command.tool, command.id
        spec = self.tool_registry.registration(name)
        field = self.tool_registry.write_target(name)
        target = arguments.get(field) if field else None
        if field and (not isinstance(target, str) or not target):
            return ExecutionResult(False, name, error=f"Invalid write target: {field}")
        denial = (self._access_error(name, native=native) or self.tool_registry.availability_error(name)
                  or self._scope.conflict(target)
                  or await self._authorize_tool(command, arguments))
        if denial:
            if target:
                self._delivery.required.discard(self.executor.write_key(target))
            return ExecutionResult.refusal(name, denial, command.path or "")
        if self._write_conditions and target:
            checks = self._conditions_for(target)
            if checks:
                with self.file_checks.scope():
                    for check in checks:
                        verdict = await self.executor.check_file(check)
                        self.events.emit("write_condition_checked", id=call_id, tool=name, path=target,
                                         source=check["path"], status=verdict.status_str,
                                         revision=verdict.revision)
                        if not verdict.success:
                            return ExecutionResult(False, name, path=target, status=verdict.status_str,
                                                   error="write_condition: " + verdict.error)
                    result = await self._invoke_registered(name, arguments, call_id, spec, native=native)
                    if result.success:
                        self._turn_checks.add(call_id)
                    return result
        return await self._invoke_registered(name, arguments, call_id, spec, native=native)

    async def _invoke_registered(self, name: str, arguments: dict, call_id: str,
                                 spec: ToolSpec | None, *, native: bool) -> ExecutionResult:
        effect = self.tool_registry.affects_workspace(name)
        external = name not in FILE_WRITES or self.tool_registry.is_override(name)
        if self.file_checks.active and effect:
            try:
                await asyncio.to_thread(self.file_checks.verify)
            except (ValueError, OSError) as exc:
                return ExecutionResult(False, name, status="conflict", error=str(exc))
        if effect and external:
            paths = self._scope.protected() - self._scope.frozen.keys()
            if paths:
                self._scope.frozen.update(await asyncio.to_thread(self.executor.capture_revisions, paths))
        # A generator may have replaced many of our own outputs. Only an
        # approved, freshly requested project check can attest to those bytes.
        check = script = None
        if name == "bash" and not self.tool_registry.is_override(name):
            if self._delivery.commands or self._delivery.revisions:
                check = await self._delivery.before_check(self.executor, arguments)
            if self.config.auto_verify_runnable_artifacts and self._scope.script_runs:
                script = await self._delivery.before_script(self.executor, arguments)
        before = None
        if not check and name in ("python", "bash") and not self.tool_registry.is_override(name):
            if created := self._delivery.possible_renames(arguments.get("cmd") if name == "bash" else None):
                before = await asyncio.to_thread(self.executor.sibling_names, created)
        self._check_cancellation()
        # Approval and file checks may have yielded to a host reconfiguration.
        if self.tool_registry.registration(name) is not spec:
            return ExecutionResult(False, name, status="conflict", error=f"Tool registration changed: {name}")
        if denial := self._access_error(name, native=native):
            return ExecutionResult.refusal(name, denial)
        # The executor checks built-in destinations under the write lock. For
        # extensions, check the declared destination before handing over control.
        target = arguments[spec.write_target] if external and spec.write_target else None
        if target and self.config.security.write_roots is not None:
            try:
                self.executor.resolve_write_target(target)
            except (ValueError, OSError) as exc:
                return ExecutionResult(False, name, path=target, error=str(exc))
        # A direct SDK registry caller receives its result immediately. Only a
        # model-issued read must wait for the next accepted request.
        token = self._model_read_id.set(call_id) if name in ("read", "grep") else None
        try:
            result = await self.tool_registry.execute(name, arguments, call_id=call_id)
        finally:
            if token is not None:
                self._model_read_id.reset(token)
        if isinstance(result, ExecutionResult):
            if result.success and result.exit_code == 0:
                if check:
                    result.tested_outputs = self._delivery.checked(
                        call_id, check, result, self.context.records, self.conversation)
                if script:
                    path, revision = script
                    self._delivery.note_present(path)
                    self._scope.revisions[path] = self._scope.script_runs[path] = revision
            if name == "edit" and result.stale_edit:
                self._stale_edit_path = arguments["path"]
            if not self.tool_registry.is_override(name):
                self._delivery.observe(name, arguments, result,
                                       builds=self.config.delivery_verify, scripts=self.config.auto_verify_runnable_artifacts)
                if before and result.success and result.exit_code == 0:
                    pending = asyncio.create_task(asyncio.to_thread(self.executor.renamed_outputs, before))
                    moves, cancelled = await await_settled(pending)
                    self._delivery.observe_renames(moves, self.context.next_receipt_ref,
                                                   builds=self.config.delivery_verify,
                                                   scripts=self.config.auto_verify_runnable_artifacts)
                    if cancelled:
                        raise ExecutionCancelled(result)
        else:
            result = ExecutionResult(success=result.success, tool=name,
                                     content=str(result) if result.success else '', error=result.error)
        if target:
            result.path = target
        return result

    async def _load_tools(self, tool_input):
        names = set(tool_input['names'])
        available = self._available_tools(native=True)
        unavailable = names - available
        if unavailable:
            raise ValueError('工具不存在或未在当前配置开放：' + ', '.join(sorted(unavailable)))
        self.additional_native_tools.update(names)
        return '已开放：' + ', '.join(sorted(names)) + '。下一轮可直接调用，无需重复加载。'

    async def _update_plan_tool(self, tool_input):
        previous = self.task_plan
        plan = validate_plan(tool_input, records=self.context.records, previous=previous)
        # Equivalent JSON objects can arrive in different key orders.
        self.task_plan = previous if plan == previous else plan
        try:
            self.events.emit('plan_updated', plan=deepcopy(self.task_plan))
        except Exception:
            self.task_plan = previous
            raise
        if self._plan_continuation_progress is None:
            self._plan_continuation_progress = set()
        return '任务计划已保存。完成标记附有执行回执，但不代替用户对验收条件的核对。'

    def _build_headers(self, session_id=None) -> dict:
        """构建请求头。"""
        from . import __version__
        p = self.config.provider
        headers = request_headers(p.format, p.api_key)
        headers["User-Agent"] = f"ThinkFlow/{__version__}"
        if urlparse(p.base_url).hostname == 'opencode.ai':
            headers['x-opencode-session'] = self.session_id if session_id is None else session_id
        return headers

    @cached_property
    def client(self) -> httpx.AsyncClient:
        """Opening a workspace or restoring a session needs no HTTP connection."""
        options = dict(
            base_url=self.config.provider.base_url,
            headers=self._build_headers(),
            timeout=httpx.Timeout(600.0, connect=30.0),
        )
        if self._client_factory is httpx.AsyncClient:
            return safe_async_client(**options)
        return self._client_factory(**options)

    def refresh_provider_client(self):
        self.set_output_secrets([self.config.provider.api_key,
                                 *(p.api_key for p in self.config.provider.provider_profiles)])
        old_client = vars(self).pop("client", None)
        if old_client is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(old_client.aclose())
        else:
            loop.create_task(old_client.aclose())

    def build_system_prompt(self) -> str:
        """Build the stable system prompt.

        Runtime state must not be appended to the system prompt, because changing
        the first message every turn prevents provider-side prompt cache hits.
        """
        names = self._enabled_native_tool_names()
        text_tools = self._available_tools(native=False)
        protocol = build_protocol_prompt(names, file_checks=self.file_checks.describe(), text_tools=text_tools)
        if self.plugin_tool_names and 'load_tools' not in names:
            text_only = text_tools.intersection(self.plugin_tool_names) - names
            if text_only:
                protocol += '\n本地插件用 <tf-工具名 id="…">JSON参数对象</tf-工具名>，等待结果。'
                for schema in self.tool_registry.schemas(names=text_only):
                    parameters = json.dumps(schema['parameters'], ensure_ascii=False, separators=(',', ':'))
                    protocol += f'\n{schema["name"]} — {schema["description"]} {parameters}'
        if self.config.require_final_response:
            protocol += '\n最后一步是确定的操作时，闭合标签后在同一次生成中直接接上答复，无需另等回执。框架确认成功后才会显示答复。'
        return "\n\n".join(part for part in (protocol, self.config.system_prompt) if part)

    def _run_checkpoint(self, reason: str) -> dict:
        pending = {"request_ref": self.conversation.current_ref, "reason": reason}
        if self.conversation.active_refs:
            # Steering requests are consecutive. Two references describe the
            # whole run without copying its instructions into every checkpoint.
            pending["first_request_ref"] = self.conversation.active_refs[0]
        if self._completion_gap:
            pending["missing"] = self._completion_gap
        return pending

    def _write_refs(self, records) -> list[str]:
        return [r.evidence_ref for r in records if r.status == "success" and self.tool_registry.write_target(r.tool)]

    def unfinished_request(self) -> dict | None:
        """A handoff for the latest unsettled run. No callback or permission is carried over."""
        if not self._unfinished:
            return None
        ref = self._unfinished["request_ref"]
        first = self._unfinished.get("first_request_ref")
        if first:
            start, stop = int(first.split(":")[1]) - 1, int(ref.split(":")[1])
            refs = {r["ref"] for r in self.conversation.requests[start:stop]}
            records = [r for r in self.context.records if r.request_ref in refs]
        else:
            records = self.context.receipts_for_request(ref)
        writes = self._write_refs(records)
        unknown = [r.evidence_ref for r in records if r.status == "unknown"]
        return {**self._unfinished, "recent_writes": writes[-6:], "unknown": unknown[-6:],
                "receipts": ref + ":receipts"}

    def _runtime_fields(self) -> dict:
        cursor = self.context.build_system_prompt_suffix()
        reference = self.conversation.current_ref
        if reference and (self.conversation.summary or len(self.conversation.requests) > 1):
            records = self.context.receipts_for_request(reference)
            effects = self._write_refs(records)
            cursor += f'\n{reference}:'
            if not records:
                cursor += f' 新操作从 id="{self.context.start_stamp}" 开始。'
            if any(r.status == "unknown" for r in records):
                cursor += ' 有操作结果未知，先核对实际文件，不要重放。'
            elif effects:
                cursor += f' 本次请求保留了 {len(effects)} 条成功写入回执，最近为 {effects[-1]}。'
            elif self.context.archived_records:
                cursor += ' 会话中部分记录已归档。本次保留的回执里未见成功写入，先核对现状。'
            else:
                cursor += ' 本次请求尚无成功的文件写入回执。'
        fields = {'cursor': cursor}
        if self.conversation.requests and len(self.conversation.current_input) > RECALL_PAGE_CHARS:
            ref = self.conversation.current_ref
            if 'execution_input' in self.conversation.requests[-1]:
                ref += ':input'
            fields['input'] = f'原文引用 {ref}。'
            if not self.tool_registry.is_override('python') and 'python' in self._available_tools(native=False):
                fields['input'] = f'tf-python 加 ref="{ref}"，用 sys.stdin.read() 读取原文，无需把数据抄进代码。'
        shell = os.path.basename(os.environ.get('COMSPEC', 'cmd.exe')) if os.name == 'nt' else '/bin/sh'
        fields['environment'] = json.dumps({
            'platform': 'Windows' if os.name == 'nt' else sys.platform,
            'cwd': self.executor.cwd, 'shell': shell,
        }, ensure_ascii=False)
        if self.task_plan['steps'] or self.task_plan.get('context'):
            fields['plan'] = json.dumps(self.task_plan, ensure_ascii=False)
        if self._workspace_notice:
            fields['changes'] = self._workspace_notice
        if self._unfinished and self._unfinished["request_ref"] != self.conversation.current_ref:
            # A host's unsent validation message is local to its run. Later
            # instructions can use receipt references, not inherited callbacks.
            handoff = self.unfinished_request()
            handoff.pop("missing", None)
            fields["unfinished"] = json.dumps(handoff, ensure_ascii=False, separators=(',', ':'))
        if self.native_write_fallback and self._enabled_native_tool_names():
            fields['fallback'] = '本次任务出现流式协议错误。按当前工具清单填写原生函数名，先核对回执，不重放已成功的操作。'
        return fields

    def build_runtime_status_message(self) -> dict:
        """Build a standalone full observation."""
        return {"role": "user", "content": _runtime_text(self._runtime_fields())}

    def _messages_with_runtime_status(self) -> list[dict]:
        """Freeze each state change at its original place in the conversation."""
        messages = self.messages
        if self._pending_final_feedback:
            messages = [*messages, {"role":"user", "content":self._pending_final_feedback}]
        current = self._runtime_fields()
        previous = _retained_runtime(self.messages)
        delta = {key: value for key, value in current.items() if previous.get(key) != value}
        delta.update({key: None for key in previous if key not in current and previous[key] is not None})
        if not delta:
            return messages
        # A preview or retry can see the same tail again. Keep the sent state
        # and place the new one after it when no new history has arrived.
        if not messages or '_thinkflow_runtime' in messages[-1]:
            return [*messages, {'role': 'user', 'content': '', '_thinkflow_runtime': delta}]
        return [*messages[:-1], {**messages[-1], '_thinkflow_runtime': delta}]

    def _redact_action(self, text):
        return self.config.security.redact_text(self.executor.redact_output(text))

    def _projected_history(self, messages, reasoning_source, *, report: bool = True) -> list[dict]:
        complete_reads = {
            record.id: (record.output_chars,
                        hashlib.sha1(record.stdout.encode("utf-8")).hexdigest())
            for record in self.context.records
            if record.tool == 'read' and record.status == 'success' and not record.truncated}
        history = self._attachment_view(messages)
        # Strip foreign reasoning before deciding whether it can stand in for
        # a file body. Only content actually sent can justify deduplication.
        history = project_reasoning(history, reasoning_source if self.config.provider.format == 'openai' else None)
        include_reasoning = bool(self.config.provider.format == 'openai' and is_deepseek(self.config.provider)
                                 and self._enabled_native_tool_names())
        actions = project_file_actions(
            history, self.context.records, self._redact_action,
            include_reasoning=include_reasoning)
        counts = {"read_results": 0, "write_results": 0}
        request_messages = project_read_results(actions, complete_reads, counts=counts,
                                                include_reasoning=include_reasoning)
        replaced = [(a.get('content'), b.get('content')) for a, b in zip(history, request_messages)
                    if a is not b and a.get('content') != b.get('content')]
        if replaced and report:
            net = sum(len(json.dumps(original, ensure_ascii=False)) - len(json.dumps(projected, ensure_ascii=False))
                      for original, projected in replaced)
            self.events.emit('context_projection', **counts, saved_chars=max(0, net), added_chars=max(0, -net))
        return request_messages

    @staticmethod
    def _attach_saved_runtime(message: dict) -> list[dict]:
        if '_thinkflow_runtime' not in message:
            return [message]
        message = message.copy()
        status = message.pop('_thinkflow_runtime')
        return with_observation([message], status if isinstance(status, str) else _runtime_text(status))

    def _project_request(self, system, delivered_reads, reasoning_source):
        """Keep raw history, per-message costs and wire content on the same runtime revision."""
        p = self.config.provider
        history = self._messages_with_runtime_status()
        projected = self._projected_history(history, reasoning_source)
        messages = [item for message in projected for item in self._attach_saved_runtime(message)]
        wire = project_messages(messages, p.format, delivered_reads=delivered_reads,
                                anthropic_source=reasoning_source if p.format == 'anthropic' else None)
        tools = self._anthropic_provider_tools() if p.format == "anthropic" else self._openai_provider_tools()
        return stream_body(p, p.format, wire, system, tools), history, projected

    def build_request_body(self, system: str, *, delivered_reads: set[str] | None = None) -> dict:
        """Build the provider request body without committing its history."""
        return self._project_request(system, delivered_reads, self._reasoning_source())[0]

    def get_request_path(self) -> str:
        return request_path(self.config.provider)

    def _reasoning_source(self) -> str | None:
        p = self.config.provider
        if not p.model:
            return None
        url = self.client.build_request('POST', self.get_request_path()).url
        if not url.host:
            return None
        # Resolve relative API paths exactly as the HTTP client does. Persist
        # only a fingerprint, with no URL userinfo or configured credentials.
        identity = (p.format, url.scheme, url.host, url.port, url.raw_path.decode('ascii'), p.model, p.profile_name)
        return hashlib.sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()

    def _available_tools(self, *, native: bool) -> set[str]:
        """Describe callable tools before on-demand loading. Execution still checks the live policy."""
        p = self.config.provider
        registry = self.tool_registry
        names = registry.available_names(allow=p.native_tools if native else self.parser.tools,
                                         deny=p.disabled_native_tools if native else ())
        policy = self.config.security
        if policy.write_roots is not None and not policy.write_roots:
            names = {name for name in names if not registry.write_target(name)}
        if policy.bash_policy == "off":
            names.difference_update(name for name in ("bash", "python") if not registry.is_override(name))
        return {name for name in names if not self._access_error(name, native=False)}

    def _enabled_native_tool_names(self) -> set[str]:
        p = self.config.provider
        if not p.enable_native_tools:
            return set()

        available = self._available_tools(native=True)
        if p.native_tools:
            return available
        names = set(CORE_NATIVE_TOOLS)
        names.update(self.additional_native_tools)
        if self.native_write_fallback:
            names.update(FILE_WRITES)
        return names & available

    def _openai_provider_tools(self) -> list[dict]:
        return self.tool_registry.openai_tools(names=self._enabled_native_tool_names())

    def _anthropic_provider_tools(self) -> list[dict]:
        return self.tool_registry.anthropic_tools(names=self._enabled_native_tool_names())

    def _record_request(self, prompt, text, attachments, *, continuation=False):
        history = self.conversation
        stalled = False
        interrupted = self._unfinished or self._paused_scope
        question = bool(not continuation and interrupted and self._scope.question(text))
        if question:
            # Answer a status query independently. Keep the interrupted work
            # available for an explicit resumption, including across a restart.
            self._paused_scope = self._paused_scope or self._scope
            self._scope = self._paused_scope.for_question()
            self._delivery = DeliveryChecks(self._scope)
            continuation = True
        elif (not continuation or self._paused_scope) and self._scope.resumes(text, history, interrupted):
            if self._paused_scope:
                self._scope = self._paused_scope
                self._delivery = DeliveryChecks(self._scope)
                self._paused_scope = None
            refs = set(history.assignment_refs)
            plan = self._delivery.latest_plan(self.context.records, refs)
            if plan:
                self._plan_continuation_progress = set()
            unfinished_plan = plan and any(s["status"] in ("pending", "in_progress") for s in self.task_plan["steps"])
            stalled = (self._unfinished and self._unfinished["reason"] in ("incomplete_plan", "incomplete_response")
                       and self._scope.revisions and (self._scope.commands or unfinished_plan or self._scope.report_requested))
            continuation = True
        elif not continuation:
            self._paused_scope = None
        self._admitted_ref = history.record_request(
            len(self.messages), text, prompt, continuation=continuation, attachment_paths=attachments)
        self._scope.admit(text, continuation=continuation, ref=self._admitted_ref)
        self.messages.append({"role": "user", "content": prompt})
        if stalled:
            self._refocus_assignment()

    async def run(self, user_input: str, *, user_request: Optional[str] = None, attachment_paths=(),
                  check_completion: CompletionCheck | Sequence[CompletionCheck] | None = None,
                  write_conditions: dict[str, list[dict[str, str]]] | None = None):
        """Run a task with optional per-target file conditions and a final acceptance check."""
        if self._run_active:
            raise RuntimeError("This agent already has an active run")
        self.last_answer = None
        if check_completion is None:
            checks = ()
        else:
            checks = (check_completion,) if callable(check_completion) else tuple(check_completion)
        if not all(callable(check) for check in checks):
            raise TypeError("check_completion expects a callable or a sequence of callables")
        self._write_conditions = self.executor.prepare_write_conditions(write_conditions)
        self._run_task = asyncio.current_task()
        self._initial_cancels = self._run_task.cancelling()
        self._reset_run_state()
        self.native_write_fallback = False
        self.stopped_reason = "completed"
        cancelled = False
        budget = asyncio.timeout(self.config.max_run_seconds)
        self.usage.start_run()
        try:
            # Delayed receipts describe the previous request. Freeze them before
            # the new instruction so its inputs and acceptance stay unambiguous.
            self._append_pending_injection()
            self._record_request(user_input, user_input if user_request is None else user_request, attachment_paths)
            try:
                async with budget:
                    try:
                        await self._run_turns(checks, budget.when())
                    except ExecutionCancelled as exc:
                        # In Python 3.12 asyncio.timeout only translates the
                        # exact CancelledError type. The tool receipt is saved.
                        if not budget.expired():
                            raise
                        raise asyncio.CancelledError() from exc
            except TimeoutError:
                if not budget.expired():
                    raise
                self.stopped_reason = "max_run_seconds"
            if self.stopped_reason.startswith("max_"):
                self.last_error = f"Run stopped at configured limit: {self.stopped_reason}"
                self.view.render_error(self.last_error)
            if self.last_answer is not None and self.stopped_reason == 'completed' and not self.last_error:
                self.conversation.finish_attachments()
            self.compact(force=False, request_size=self._current_request_size())
        except asyncio.CancelledError:
            cancelled = True
            self.stopped_reason = "cancelled"
            raise
        except Exception as exc:
            self.stopped_reason = "error"
            self.last_error = str(exc)
            raise
        finally:
            self._write_conditions = {}
            self._admitted_ref = None
            self._answer_parts.clear()
            self._reject_pending()
            self._unfinished = None
            if self.stopped_reason != 'completed' or self.last_error:
                self.last_answer = None
                self._unfinished = self._run_checkpoint(self.stopped_reason)
            self._pending_final_feedback = self._completion_gap = ""
            self._run_task = None
            self.usage.finish_run()
            self.events.emit("run_finished", cancelled=cancelled, error=self.last_error,
                             stopped_reason=self.stopped_reason, turns=self._completed_run_turns,
                             auto_continues=self._auto_continue_count)

    async def _admit_steering(self) -> bool:
        """Incorporate user input only after a whole batch or an awaited host check."""
        if not self.steering_source or not (incoming := await self.steering_source()):
            return False
        self._reject_pending()
        self._reset_request_state()
        self.stopped_reason = "completed"
        self._append_pending_injection()
        for item in incoming:
            text = item['prompt']
            self._record_request(text, item.get('user_request', text), item.get('attachment_paths', ()),
                                 continuation=True)
        self.events.emit('steering_applied', messages=incoming)
        return True

    def _can_continue(self) -> bool:
        limit = self.config.max_auto_continues
        return limit is None or self._auto_continue_count < limit

    def _continue_with(self, feedback: str):
        self._auto_continue_count += 1
        self._pending_final_feedback = feedback

    async def _run_turns(self, checks, deadline):
        clock = asyncio.get_running_loop().time
        failures = 0
        while self.config.max_run_turns is None or self._completed_run_turns < self.config.max_run_turns:
            # Synchronous hosts can consume the remaining budget without yielding.
            if deadline is not None and clock() >= deadline:
                self.stopped_reason = "max_run_seconds"
                return
            should_continue = await self._run_one_turn()
            self._completed_run_turns += 1
            if self.stopped_reason == 'unconfirmed_side_effect':
                return
            failures = failures + 1 if self._last_turn_failed else 0
            if (self.config.max_consecutive_failures is not None
                    and failures >= max(1, self.config.max_consecutive_failures)):
                self.stopped_reason = "max_consecutive_failures"
                return

            turns_left = self.config.max_run_turns is None or self._completed_run_turns < self.config.max_run_turns
            if (turns_left and (should_continue or not self.last_error)
                    and (deadline is None or clock() < deadline) and await self._admit_steering()):
                checks = ()
                continue
            if should_continue:
                continue
            if self.last_error and self.stopped_reason == 'completed':
                self.stopped_reason = "error"
            if self.stopped_reason != 'completed':
                return
            if self._plan_continuation_progress is not None and any(
                    step['status'] == 'blocked' for step in self.task_plan['steps']):
                self._publish_pending()
                self.stopped_reason = 'awaiting_input'
                return

            # A build is a new operation. A user correction already waiting at
            # the model boundary takes precedence over starting that operation.
            if not self._plan_gap and (self.config.delivery_verify or self.config.auto_verify_runnable_artifacts):
                decision = await self._check_delivery(turns_left=turns_left)
                if decision is False:
                    return
                if decision is True:
                    self._reject_pending()
                    if self._admitted_ref:
                        checks = ()
                    continue

            for index, check in self._acceptance_checks(checks):
                missing = check()
                if isawaitable(missing):
                    missing = await missing
                    if turns_left and await self._admit_steering():
                        checks = ()
                        break
                if missing:
                    missing = self.config.security.redact_text(self.executor.redact_output(missing))
                self._completion_gap = missing[:1000] if missing else ""
                if deadline is not None and clock() >= deadline:
                    self.stopped_reason = 'max_run_seconds'
                    return
                if missing:
                    break
            else:
                self._publish_pending()
                return
            if self._admitted_ref:
                continue
            self.last_answer = None
            self._reject_pending()
            if not await self._can_repair(index, turns_left):
                if self.stopped_reason == 'completed':
                    self.stopped_reason = 'incomplete_plan' if index == "plan" else 'incomplete_response'
                    if not self._can_continue() and isinstance(index, str):
                        missing = f"已达到自动续写上限 max_auto_continues={self.config.max_auto_continues}。{missing}"
                self.last_error = missing
                self.view.render_error(missing)
                return
            if self._admitted_ref:
                checks = ()
                continue
            if not turns_left:
                break
            self._append_pending_injection()
            self._continue_with(f'[THINKFLOW CONTINUE] 任务验收仍缺：{missing}\n根据已有回执继续。')
        self.stopped_reason = "max_run_turns"

    async def _can_repair(self, index, turns_left):
        if self.stopped_reason != 'completed' or not self._can_continue():
            return False
        proof = self._delivery
        advancing = index != "plan" and proof.accept_repair(index, self.context, self.conversation)
        stalled = not advancing and self.conversation.summary
        # Before the first edit, a completed survey can bridge a stall even
        # when a missing file or command takes precedence over the open plan.
        survey = ()
        if self._plan_gap and stalled and not proof.revisions and not self.tool_registry.is_override("read"):
            survey = {ref for step in self.task_plan["steps"] if step["status"] == "completed"
                      for ref in step["evidence"]}
        test_stall = index == "test_claim" and self._scope.tests_requested and stalled
        refocus = (survey or test_stall or index == "plan" or (index == "commands" and (self._plan_gap or stalled))
                   or (index == "reply" and self._scope.report_requested and stalled))
        if (refocus and not self.tool_registry.is_override("recall")
                and "recall" in self._available_tools(native=False)):
            refs = set(self.conversation.assignment_refs)
            diagnostic = proof.unconfirmed_check if test_stall else None
            if pages := proof.evidence_pages(self.context.records, refs, self.tool_registry.write_target, survey, diagnostic):
                if not turns_left:
                    return True
                for ref, offset, limit in pages:
                    command = Command(id=f"delivery-{uuid.uuid4().hex}", tool="recall",
                                      ref=ref, offset=offset, limit=limit)
                    result = await self._execute_command(command, channel="delivery")
                    if await self._admit_steering():
                        return True
                    if not result.success:
                        break
                else:
                    self._append_pending_injection()
                    self._refocus_assignment()
                    return True
        if (not turns_left or index != "files" or self.tool_registry.is_override("read")
                or "read" not in self._available_tools(native=False)):
            return advancing

        supplied = set()
        for gap, path in proof.next_inputs(self.context, advancing=advancing, budget=RECALL_PAGE_CHARS):
            command = Command(id=f"delivery-{uuid.uuid4().hex}", tool="read", path=path)
            result = await self._execute_command(command, channel="delivery")
            if await self._admit_steering():
                return True
            if not result.success:
                break
            supplied.add(gap)
        if supplied:
            proof.supplied = supplied
        return advancing or bool(supplied)

    def _acceptance_checks(self, checks):
        """Identify missing inputs to a project check before running it, then verify final bytes."""
        proof = self._delivery
        proof.gaps, proof.gap_kind = frozenset(), ""
        if proof.batch or proof.cohort or proof.required:
            yield "files", lambda: self._verify_outputs(prerequisites=True)
        if proof.commands:
            yield "commands", self._verify_commands
        if self._plan_gap:
            yield "plan", lambda: self._plan_gap
            return
        def test_claim():
            return proof.test_claim_gap(self.last_answer, self.context.records, self.conversation, self.executor)

        # A progress note before the requested test must not spend a host's
        # only correction. File versions are still checked after the callback.
        prerequisite = checks and self._scope.tests_requested
        if prerequisite and self.last_answer:
            yield "test_claim", test_claim
        yield from enumerate(checks)
        if proof.revisions or self._scope.frozen or (checks and proof.verify_files):
            yield "versions", self._verify_outputs
        if not prerequisite and (proof.revisions or self._scope.tests_requested) and self.last_answer:
            yield "test_claim", test_claim
        if self._scope.reply:
            yield "reply", lambda: proof.reply_gap(self.last_answer)

    async def _verify_commands(self):
        refs = set(self.conversation.assignment_refs)
        missing, denied = await self._delivery.command_gaps(
            self.executor, self.context, refs, self.tool_registry.affects_workspace)
        if missing:
            if denied or "bash" not in self._available_tools(native=False):
                self.stopped_reason = "delivery_verification_failed"
                return "当前权限未允许指定的验收命令。" + "、".join(missing)
            return "工作目录缺少最后一次修改后的成功验收回执。" + "、".join(missing)

    async def _verify_outputs(self, *, prerequisites=False):
        proof = self._delivery
        try:
            changes = await proof.changed_outputs(self.executor, self.context.records,
                                                  prerequisites=prerequisites, answer=self.last_answer)
        except (OSError, ValueError) as exc:
            self.stopped_reason = "delivery_verification_failed"
            return "无法核对批量交付的来源目录：" + str(exc)
        if not prerequisites and not changes:
            return proof.tested_version_gap()
        if changes:
            status = [{"path": item["path"], "status": item["status"]} for item in changes]
            self.events.emit("workspace_changed", changes=status)
            proof.gaps = frozenset(item["path"] for item in changes)
            detail = json.dumps(status[:8], ensure_ascii=False, separators=(',', ':'))
            if any(self.executor.write_key(item["path"]) in self._scope.frozen for item in changes):
                self.stopped_reason = "delivery_verification_failed"
                return "要求保留的文件在运行期间发生变化或无法核实，未自动回滚。请核对现场。" + detail
            if any(item["status"] == "unverified" for item in changes):
                self.stopped_reason = "delivery_verification_failed"
                return "无法核对交付文件的当前版本，请检查读取权限和文件状态。" + detail
            if any(item["status"] == "extra" for item in changes):
                proof.gap_kind = "extra"
                return "限定交付目录外仍有本次新建的文件，尚未满足交付要求。保留已有文件和他人的改动。" + detail
            if all(item["status"] == "missing" for item in changes):
                proof.gap_kind = proof.gap_kind or "missing"
                coverage = ""
                if proof.cohort:
                    total = len(proof.cohort)
                    matched = total - len(changes) if proof.gap_kind == "batch" else total
                    coverage = f"同名文件已落盘 {matched}/{total} 份。"
                return coverage + f"仍缺 {len(changes)} 份文件。保留已交付文件，继续处理当前缺项：" + detail
            proof.gap_kind = "changed"
            if not prerequisites and proof.announce_changes(changes, self.context.next_receipt_ref):
                return (f"有 {len(changes)} 份已写文件发生变化。保留他人修改，先核对现状。"
                        "若这些改动符合预期，请在当前版本上重新执行指定验收，或重读文件后修正。" + detail)
            return "交付文件缺失、发生变化或无法核实。先核对现状，保留他人修改，再据实交付。" + detail

    def _publish_pending(self):
        if self._delivery.pending_text:
            self.view.render_text_chunk("".join(self._delivery.pending_text))
            self.view.flush_text()
            self._delivery.pending_text.clear()

    def _reject_pending(self):
        if self._delivery.pending_text:
            # Keep the attempted answer for provider correction, but not as
            # a delivered claim in the restored transcript or future summary.
            for message in reversed(self.messages):
                if message["role"] == "assistant":
                    message["_thinkflow_rejected"] = True
                    break
            self._delivery.pending_text.clear()

    def _attachment_view(self, messages):
        config = self.config.compaction
        return self.conversation.project_attachments(messages, config.prior_attachment_chars) if config.enabled else messages

    def _append_feedback(self, text: str, *, read_spans=(), write_spans=()):
        """Keep model feedback intact until a request actually carries it."""
        self.messages.extend(with_observation([], text, read_spans=read_spans, write_spans=write_spans))
        self.conversation.hold_feedback(len(self.messages) - 1)

    def _append_pending_injection(self):
        """把未注入的 ThinkFlow 工具日志补进消息历史。"""
        read_spans, write_spans = [], []
        injection = self.context.build_injection(read_spans=read_spans, write_spans=write_spans)
        if injection:
            self.messages = with_observation(self.messages, injection, read_spans=read_spans, write_spans=write_spans)
            self.conversation.hold_feedback(len(self.messages) - 1)

    def compact(self, *, force: bool = False, request_size: tuple[int, list[int]] | None = None) -> CompactionStats:
        """Run deterministic compaction and keep stats for status output."""
        return self._compact_history(self.config.compaction, force=force, request_size=request_size)

    def _current_request_size(self) -> tuple[int, list[int]]:
        """Estimate current messages for boundary compaction calls."""
        reasoning_source = self._reasoning_source()
        request_format = self.config.provider.format
        anthropic_source = reasoning_source if request_format == 'anthropic' else None
        history = self._messages_with_runtime_status()
        projected = self._projected_history(history, reasoning_source, report=False)
        costs = [sum(estimate_message_tokens(item) for item in project_messages(
                     self._attach_saved_runtime(message), request_format,
                     anthropic_source=anthropic_source))
                 for message in projected[:len(self.messages)]]
        return sum(costs), costs

    def _refocus_assignment(self):
        # A compacted task can accumulate a tail of rejected progress claims.
        # Pin the original requests and the fresh index instead of replaying that tail.
        config = self.config.compaction
        if config.enabled and self.conversation.summary and not self.executor.has_pending_reads:
            self._compact_history(replace(config, keep_recent_messages=1, keep_recent_tokens=0), force=True)

    def _compact_history(self, config, *, force, request_size=None):
        compacted, stats = compact_messages(
            self.messages,
            config,
            force=force,
            history=self.conversation,
            request_size=request_size,
            authoritative_outputs=authoritative_output_sizes(self.context.records),
        )
        if stats.changed:
            self.messages = compacted
            self.compaction_count += 1
            self.last_compaction = stats
        protected = {ref for step in self.task_plan['steps'] for ref in step['evidence']}
        if len(self.context.records) > MAX_EXECUTED_IDS:
            checks = DeliveryChecks(self._paused_scope) if self._paused_scope else self._delivery
            protected.update(checks.retained_ids(self.context, self.conversation, self.tool_registry.affects_workspace))
        self.context.compact_history(keep_records=MAX_EXECUTED_IDS, protected_ids=protected)
        return stats

    def message_stats(self) -> dict:
        return {
            "messages": len(self.messages),
            "chars": estimate_message_chars(self.messages),
            "compactions": self.compaction_count,
            "last_input_tokens_estimate": self.last_input_tokens_estimate,
        }

    async def _run_one_turn(self) -> bool:
        self.last_answer = None
        recovering = self._last_turn_failed
        self._last_turn_failed = False
        self._replayed_unknown_effect = False
        self.events.turn = self._turn_count + 1
        self.context.current_request = self.conversation.current_ref
        self._delivery.recent.clear()
        self.events.emit("turn_started", request_ref=self._admitted_ref)
        try:
            with self.file_checks.scope():
                more = await self._run_one_turn_impl(recovering)
            # Progress belongs to this turn. Keep length continuations together,
            # and never publish an intermediate claim contradicted by the disk.
            proof = self._delivery
            if more and proof.pending_text and self.usage.turns[-1].abort_reason != AbortReason.LENGTH:
                if (self._last_turn_failed or self._scope.reply
                        or await self.executor.changed_outputs({**proof.recent, **self._scope.frozen})):
                    self._reject_pending()
                else:
                    self._publish_pending()
            return more
        finally:
            self.context.clear_flags()
            if self.usage.turns[-1].abort_reason != AbortReason.LENGTH:
                self._answer_parts.clear()
            self.usage.turns[-1].end_time = time.time()
            self.events.emit("turn_finished", error=self.last_error,
                             failed=self._last_turn_failed)

    async def _prepare_turn(self, admitted, turn_usage, reasoning_source):
        """Resolve pending observations and freeze only the projection selected for sending."""
        if admitted:
            await self._delivery.prepare(
                self.executor, self.workspace_guides, self.events.emit,
                read=not self.tool_registry.is_override("read") and self.tool_registry.is_available("read"))
        compact_stats = self.compact(force=False, request_size=self._current_request_size())
        # Deduplicate against the history that will actually reach the provider.
        # Pending receipt payloads survive compact_history until this injection.
        self._append_pending_injection()
        if compact_stats.changed:
            turn_usage.abort_reason = "context_compacted"

        delivered_reads = set() if self.executor.has_pending_reads else None
        request_format = self.config.provider.format
        anthropic_source = reasoning_source if request_format == 'anthropic' else None
        if admitted and len(self.conversation.requests) > 1:
            # A restored, unsent observation can already be stale. Include only
            # pending reads retained by this projection, without promoting them.
            if delivered_reads is not None:
                retained = self._projected_history(self.messages, reasoning_source, report=False)
                project_messages(retained, request_format, anthropic_source=anthropic_source,
                                 delivered_reads=delivered_reads)
            plan_files = self.task_plan.get("context", {}).get("files", ())
            compared = await self.executor.changed_inputs(
                delivered_reads or (), plan_paths=[item["path"] for item in plan_files])
            changes = [{"path": item["path"], "status": item["status"]} for item in compared]
            self._workspace_notice = {
                "text": json.dumps(changes, ensure_ascii=False, separators=(',', ':')),
                "baselines": [item["baseline"] for item in compared],
            } if changes else None
            if changes and _retained_runtime(self.messages).get("changes") != self._workspace_notice:
                self.events.emit("workspace_changed", changes=changes)
                self.view.render_info("近期文件需重新核对：" + "、".join(item["path"] for item in changes))
            if delivered_reads is not None:
                delivered_reads.clear()
        body, history, projected = self._project_request(self.build_system_prompt(), delivered_reads, reasoning_source)
        input_estimate = estimate_request_tokens(body)
        budget = self.config.compaction.max_input_tokens
        if self.config.compaction.enabled and budget > 0 and input_estimate > budget:
            # Attribute token pressure to the wire projection. A duplicate read
            # may occupy megabytes on disk but only a short reference on wire.
            costs = [sum(estimate_message_tokens(item) for item in project_messages(
                         self._attach_saved_runtime(message), request_format, anthropic_source=anthropic_source))
                     for message in projected[:len(self.messages)]]
            budget_stats = self.compact(request_size=(input_estimate, costs))
            if budget_stats.changed:
                if delivered_reads is not None:
                    delivered_reads.clear()
                body, history, _ = self._project_request(self.build_system_prompt(), delivered_reads, reasoning_source)
                turn_usage.abort_reason = "context_compacted"
            after_estimate = estimate_request_tokens(body)
            self.events.emit('context_budget', before_tokens_estimate=input_estimate,
                             after_tokens_estimate=after_estimate, max_input_tokens=budget,
                             changed=budget_stats.changed)
            input_estimate = after_estimate
        self.last_input_tokens_estimate = input_estimate
        return body, history, delivered_reads

    async def _run_one_turn_impl(self, recovering: bool) -> bool:
        """运行一轮。"""
        self._turn_count += 1
        self._turn_checks.clear()
        turn_usage = TurnUsage(turn=self._turn_count, timestamp=time.time(), http_attempts=0)
        self.usage.add_turn(turn_usage)  # 先加入，_process_stream 会更新它
        admitted, self._admitted_ref = self._admitted_ref, None
        # Only refresh when the run has admitted another request. The read
        # carries its own receipt and cannot retry or authorize an edit itself.
        refresh, self._stale_edit_path = self._stale_edit_path, None
        if (refresh and self.tool_registry.information_only("read")
                and self.tool_registry.risk("read") == TOOL_RISK_LOW
                and self.tool_registry.available_names(allow=("read",))):
            start = len(self.context.records)
            await self._execute_command(Command(id="refresh_" + uuid.uuid4().hex,
                                                tool="read", path=refresh), channel="refresh")
            self.context.clear_flags()
            if self._stop_for_uncertain_effect(self.context.records[start:]):
                return False

        request_format = self.config.provider.format
        reasoning_source = self._reasoning_source()
        anthropic_source = reasoning_source if request_format == 'anthropic' else None
        body, sent_history, delivered_reads = await self._prepare_turn(admitted, turn_usage, reasoning_source)
        record_start_index = len(self.context.records)
        path = self.get_request_path()

        # 1. 调用 API（streaming）
        response = await self._send_stream_request(path, body)
        if response is None:
            return False
        # A checkpoint taken during a rejected or cancelled follow-up must not
        # turn an unsent host correction into a durable instruction.
        self.messages = sent_history
        self._pending_final_feedback = ""
        self.conversation.pending_feedback_from = None
        if delivered_reads is not None:
            self.executor.deliver_read_feedback(delivered_reads)
        self.events.emit('stream_started')

        dsml = (DeepSeekToolFallback(body.get("tools", ())) if
                request_format == "openai" and is_deepseek(self.config.provider) else None)
        syntax = dict(allow_legacy_tags=self.parser.allow_legacy_tags, plugin_tools=self.plugin_tool_names,
                      dsml_examples=dsml is not None)
        self.text_command_gate.reset(dsml_examples=dsml is not None)
        turn = _StreamTurn(
            queue=CommandExecutionQueue(self._execute_command, self.context, self.tool_registry,
                                        check_cancellation=self._check_cancellation,
                                        on_start=self.mark_text_tool_start, on_done=self.mark_text_tool_done),
            reply=ReplyDelivery(self._deliver_text, **syntax),
            thinking_gate=MarkdownFenceCommandGate(**syntax),
            blocks=[] if request_format == "anthropic" else None,
            dsml=dsml, native_enabled=bool(body.get("tools")),
        )
        try:
            await self._consume_response(response, turn)
            await turn.queue.drain()
        except BaseException:
            await turn.queue.abort()
            self.parser.flush()
            self.text_parser.flush()
            self.clear_text_tool_activity()
            turn.reply.discard(turn.blocks)
            self._append_anthropic_content(turn.blocks, anthropic_source)
            raise
        self._settle_stream(turn)
        return await self._record_response(turn, turn_usage, record_start_index, reasoning_source, recovering)

    def _deliver_text(self, text: str):
        # Preserve whitespace across length continuations, including partial words.
        self._answer_parts.append(text)
        if self._run_active and (self._delivery.verify_files or self._scope.reply or self._delivery.commands
                                 or self._scope.tests_requested or self._open_step()):
            self._delivery.pending_text.append(text)
        else:
            self.view.render_text_chunk(text)

    async def _dispatch_channel(self, turn, text, *, thinking=False):
        if not text:
            return
        parser = self.parser if thinking else self.text_parser
        previous = len(parser.errors)
        commands = parser.feed(text)
        if not commands and len(parser.errors) == previous:
            return
        reply = turn.reply
        if commands:
            ends = self.text_command_gate.command_ends
            if not thinking:
                reply.feed(ends[0])
                if reply.echo == "premature_result":
                    return
            reply.hold(reply.end if thinking else ends[0], rejected=bool(turn.native))
            if turn.native:
                # Later text intents cannot overtake a native batch.
                turn.deferred.extend(commands)
            else:
                # Queries can be adjacent in one provider frame. Stop at prose
                # that would claim a result before any observation was delivered.
                for i, command in enumerate(commands):
                    query = self.tool_registry.information_only(command.tool)
                    if i and (query or reply.awaiting_input) and not thinking:
                        reply.feed(ends[i])
                        if reply.echo == "premature_result":
                            commands = commands[:i]
                            break
                    if query:
                        reply.query_end = reply.end if thinking else ends[i]
                count = await turn.queue.dispatch(commands)
                turn.commands += count
                # Preamble alone is not delivery. An update to the plan may still
                # follow a final answer or a question for the user.
                if self.config.require_final_response or self._scope.reply:
                    for i in reversed(range(count)):
                        if commands[i].tool != "update_plan":
                            turn.answer_start = reply.end if thinking else ends[i]
                            break
                if commands[count - 1].need_result:
                    if not thinking:
                        reply.truncate(ends[count - 1])
                        reply.feed()
                        reply.flush()
                    self.view.flush_text()
                    turn.reason = AbortReason.TOOL_FAILED if turn.queue.batch.failed else AbortReason.NEED_RESULT
        if len(parser.errors) > previous and not reply.echo:
            # A rejected tag may share a delta with an unearned success claim.
            reply.hold(reply.end if thinking else reply.filter.settled_end, rejected=True)
            error = parser.errors[-1]
            turn.error = error.message
            channel = "thinking" if thinking else "text"
            self.events.emit("parser_error", **error.diagnostic(channel=channel, phase="feed"))
            self.view.flush_text()
            if not turn.native:
                turn.reason = AbortReason.TOOL_FAILED

    async def _consume_response(self, response, turn):
        stream = self._events_until_failure(response, turn.queue, turn.blocks, turn.dsml)
        try:
            await self._process_events(turn, stream)
        except InvalidNativeBatch as exc:
            turn.error = f"{exc}，整个原生批次未执行。请使用独立编号重新提交完整调用。"
            self.events.emit("provider_protocol_error", kind="invalid_native_batch")
            turn.reason = AbortReason.TOOL_FAILED
        except httpx.TransportError as exc:
            self.last_error = f"stream interrupted: {exc}"
            self.view.render_info(f"连接中断，将尝试续写: {exc}")
            turn.finish = "transport_error"
            turn.stream_aborted = True
            turn.reason = AbortReason.LENGTH
        finally:
            try:
                await stream.aclose()
            finally:
                await response.aclose()
                turn.reply.finish(interrupted=turn.reason not in (AbortReason.END_TURN, AbortReason.TOOL_USE),
                                  is_example=lambda sample: self._example_echo(sample, turn.commands))
                self.events.emit("stream_finished", reason=turn.reason, finish_reason=turn.finish)

    def _example_echo(self, sample: str, commands: int) -> bool:
        # An explicitly requested string, or one obtained from the workspace,
        # is data. Only an unsupported standalone sample in a tool task is suspect.
        inputs = self.conversation.active_inputs
        if any(sample in text for text in inputs.values()):
            return False
        used = bool(commands)
        for record in reversed(self.context.records):
            if record.request_ref not in inputs:
                break
            used = True
            if record.status == "success" and sample in record.stdout:
                return False
        return used

    async def _process_events(self, turn, stream):
        reply = turn.reply
        async for event in stream:
            kind = event.type
            if kind == EventType.INTERRUPTED_CHECK:
                turn.error = "检查命令被其他通道打断，后续操作未执行。请在同一处先发完整检查，再接依赖操作。"
                self.events.emit("provider_protocol_error", kind="interrupted_check")
                turn.reason = AbortReason.TOOL_FAILED
                break
            if not turn.native_effect and not reply.awaiting_input and turn.queue.confirmed:
                reply.confirm()
            if not turn.native and (
                    (kind == EventType.TEXT_DELTA and self.parser.pending_check)
                    or (kind == EventType.THINKING_DELTA and self.text_parser.pending_check)
                    or (kind in (EventType.TOOL_USE_START, EventType.TOOL_USE_DELTA)
                        and (self.parser.pending_check or self.text_parser.pending_check))):
                turn.reason = AbortReason.TOOL_FAILED
                break

            if kind in (EventType.THINKING_DELTA, EventType.TEXT_DELTA):
                thinking = kind == EventType.THINKING_DELTA
                if thinking:
                    delta = event.thinking_text
                    turn.reasoning.append(delta)
                    self.events.emit("reasoning_activity", chars=len(delta))
                    if self.config.verbose:
                        self.view.render_thinking_snapshot(delta)
                else:
                    # A single frame can contain a claim and the native action it
                    # depends on. Keep text commands in order, but hold the claim.
                    if event.with_calls:
                        turn.native_effect = True
                        reply.hold(reply.end)
                    delta = reply.append(event.text, literal=event.literal)
                if event.literal:
                    if reply.echo:
                        break
                    continue
                gate = turn.thinking_gate if thinking else self.text_command_gate
                commands_text = gate.feed(delta)
                self.note_text_tool_stream(commands_text)
                await self._dispatch_channel(turn, commands_text, thinking=thinking)
                if turn.reason not in (AbortReason.NONE, AbortReason.TOOL_USE):
                    break
                if not thinking:
                    reply.feed(delta=delta)
                    if reply.echo:
                        break
            elif kind == EventType.UNPARSED_TOOL_MARKUP:
                turn.unparsed_dsml = True
            elif kind in (EventType.TOOL_USE_START, EventType.TOOL_USE_DELTA):
                if not turn.native_enabled:
                    raise InvalidNativeBatch("本轮请求未开放原生工具")
                previous = len(turn.native)
                turn.native.feed(event)
                if kind == EventType.TOOL_USE_START or len(turn.native) > previous:
                    reply.flush()
                    if not event.tool_name or not self.tool_registry.information_only(event.tool_name):
                        turn.native_effect = True
                        reply.hold(reply.end)
                    self.view.flush_text()
                    turn.reason = AbortReason.TOOL_USE
            elif kind == EventType.MESSAGE_STOP:
                await self._provider_stop(turn, event.finish_reason or "")
                break
            elif kind == EventType.ERROR:
                self.last_error = event.error or "stream event error"
                self.view.render_error(self.last_error)
                turn.stream_aborted = True
                turn.reason = AbortReason.ERROR
                break

        if reply.echo:
            self.events.emit("provider_protocol_error", kind=reply.echo)
            reply.hold(0)
            if turn.commands and not turn.native and turn.reason in (AbortReason.NONE, AbortReason.END_TURN):
                # Settle real actions normally. A fabricated tail never delivers work.
                if reply.echo == "premature_result":
                    reply.trim(reply.query_end, turn.blocks)
                else:
                    reply.discard(turn.blocks)
                turn.reason = AbortReason.END_TURN
            elif turn.reason in (AbortReason.NONE, AbortReason.TOOL_USE):
                turn.error = "请勿代写系统回执或运行状态。只根据已确认的回执继续未完成的工作，不要重做已成功的操作。"
                turn.reason = AbortReason.TOOL_FAILED

    async def _provider_stop(self, turn, finish):
        turn.finish = finish
        if finish in REJECTED_STOPS:
            self.last_error = f"供应商提前终止了当前响应（{finish}），待处理的原生调用未执行。"
            self.view.render_error(self.last_error)
            turn.reason = AbortReason.ERROR
            return
        await self._dispatch_channel(turn, turn.thinking_gate.flush(), thinking=True)
        await self._dispatch_channel(turn, self.text_command_gate.flush())
        # Truncation never confirms native arguments. Text effects already
        # executed have their own durable receipts.
        if turn.reason not in (AbortReason.NONE, AbortReason.TOOL_USE):
            return
        if finish in TRUNCATED_STOPS:
            turn.reason = AbortReason.LENGTH
        elif turn.native:
            turn.ready = turn.native.finish(turn.blocks)
        else:
            turn.reply.flush()
            self.view.flush_text()
            turn.reason = AbortReason.END_TURN

    def _settle_stream(self, turn):
        reply = turn.reply
        self.finish_text_tool_stream()
        if reply.echo == "example_echo":
            self.events.emit("provider_protocol_error", kind=reply.echo)
            reply.discard(turn.blocks)
        if turn.queue.batch.failed and turn.reason not in (AbortReason.ERROR, AbortReason.LENGTH):
            turn.reason = AbortReason.TOOL_FAILED

        # We may close the stream halfway through the next tag when a queued
        # command fails. That partial tag cannot diagnose the model's syntax.
        if reply.echo == "premature_result" or (turn.reason == AbortReason.TOOL_FAILED and self.context.last_failure is not None):
            self.parser.buffer = self.text_parser.buffer = ""
            turn.error = ""

        # Never concatenate a truncated tag with its retry. On a length stop
        # report parser diagnostics but keep the provider's continuation reason.
        for channel, parser in (("thinking", self.parser), ("text", self.text_parser)):
            error = parser.flush()
            if error:
                self.events.emit("parser_error", **error.diagnostic(channel=channel, phase="flush"))
                if turn.reason != AbortReason.LENGTH:
                    turn.error = error.message
                    if self.config.verbose and channel == "thinking":
                        self.view.render_info(error.message)
                    if turn.reason == AbortReason.END_TURN:
                        turn.reason = AbortReason.TOOL_FAILED
        if (reply.rejected or turn.queue.batch.failed or turn.reason in (AbortReason.TOOL_FAILED, AbortReason.ERROR)
                or (turn.native_effect and turn.reason != AbortReason.TOOL_USE)):
            reply.discard(turn.blocks)
        elif ((turn.reason == AbortReason.END_TURN or turn.finish in TRUNCATED_STOPS)
              and not (turn.native or reply.echo or turn.error) and self._open_step() and reply.repeated_progress()):
            # A late plan update may make the text deliverable. Keep every
            # committed effect and charge only the existing no-progress budget.
            reply.echo = "repeated_progress"
            self.events.emit("provider_protocol_error", kind=reply.echo)
            self._delivery.pending_text.clear()
            reply.cut = 0
            reply.discard(turn.blocks)
            turn.reason = AbortReason.END_TURN
        elif not turn.native_effect:
            reply.confirm()
            self.view.flush_text()
        self.text_command_gate.reset()

    def _inspect_answer(self, turn, text, reasoning, recovering, empty):
        """Identify an attempted action which never made it into the execution queue."""
        if turn.reason != AbortReason.END_TURN:
            return False
        unexecuted_tags = False
        gate = MarkdownFenceCommandGate()
        plain_text = gate.feed(text) + gate.flush()
        candidate = text.strip()
        # During recovery, a response made entirely of unprefixed tool
        # markup is an attempted action. It has produced no new receipt.
        if ((recovering or self._delivery.awaiting_response) and not self.config.allow_legacy_tool_tags
                and candidate.startswith('<') and plain_text.strip() == candidate
                and self._CMD_TAG_RE.match(candidate)):
            legacy_view = SafeTextStreamFilter(allow_legacy_tags=True)
            unexecuted_tags = not (legacy_view.feed(text) + legacy_view.flush()).strip()
        reasoning_batch = (turn.dsml is not None and not turn.commands
                           and is_reasoning_calls_batch(reasoning))
        if (turn.unparsed_dsml or reasoning_batch or
                (is_deepseek(self.config.provider) and not (turn.dsml and turn.dsml.content_is_example)
                 and has_unexecuted_markup(plain_text))):
            turn.error = '供应商返回了未执行的 DSML 工具调用。已成功的写入按账本保留，不要重放。'
            self.events.emit('provider_protocol_error', kind='deepseek_tool_markup')
        elif (empty and not turn.reply.echo and not self._delivery.prompted_without_progress
                and (self.config.require_final_response or is_deepseek(self.config.provider))):
            self.events.emit('provider_protocol_error', kind='empty_assistant_response')
        elif (turn.commands and self._delivery.pending_text
              and re.fullmatch(r'[0-9]{1,32}"\s+(?:cmd|path|dest)="[^\n]*"\s*/>', candidate)
              and self._example_echo(candidate, turn.commands)):
            # The stream supplied only a suffix after a real write. Never infer
            # a tool or replay the committed write from detached attributes.
            turn.error = '操作后出现缺少起始标签的命令属性，该片段未执行。请按回执继续，保留已完成的操作。'
            self.events.emit('provider_protocol_error', kind='orphan_tool_attributes')
        elif re.search(r'(?m)^[ \t]*</tf-(?:' + '|'.join(self.parser.tools) + r')>', plain_text):
            turn.error = ('响应中出现了没有对应开标签的tf-*结束标签，该残片没有执行。'
                          '请根据已有回执继续实际未完成的修改或检查，使用完整tf-*命令；'
                          '不要重放已经成功的操作。')
            self.events.emit('provider_protocol_error', kind='orphan_tool_close')
        if turn.error:
            turn.reason = AbortReason.TOOL_FAILED
        return unexecuted_tags

    async def _record_response(self, turn, usage, start, source, recovering):
        reply = turn.reply
        raw = reply.text
        text = raw if turn.dsml and turn.dsml.content.matched else reply.visible(raw)
        reasoning = "".join(turn.reasoning)
        empty = not raw.strip() and not turn.commands
        unexecuted_tags = self._inspect_answer(turn, text, reasoning, recovering, empty)
        usage.delayed_successes = sum(
            r.status == "success" and r.flow == TOOL_FLOW_DELAYED and not r.need_result
            for r in self.context.records[start:])
        usage.tool_calls_traditional = len(turn.native)
        usage.abort_reason = turn.reason
        if (empty and turn.reason == AbortReason.END_TURN and not self.config.require_final_response
                and is_deepseek(self.config.provider)):
            # Keep historical diagnostics without routing an empty stop through
            # syntax recovery or enabling a different tool protocol.
            usage.abort_reason = AbortReason.TOOL_FAILED
        if not usage.usage_reported:
            if turn.stream_aborted:
                usage.usage_incomplete_reason = f"stream_aborted:{usage.abort_reason or 'error'}"
            else:
                usage.usage_incomplete_reason = f"usage_missing:{usage.abort_reason or 'end_turn'}"
        response_at = len(self.messages)

        if turn.reason == AbortReason.TOOL_USE:
            await self._handle_traditional_tools(
                turn.ready, assistant_text=text, reasoning=reasoning, assistant_content=turn.blocks,
                reasoning_source=source, delivery=reply if turn.native_effect else None,
                prefix=reply.visible(raw[:reply.cut]) if turn.native_effect else "")
            if turn.error:
                self._append_feedback(f"原生工具之后的文本命令格式错误，未执行：{turn.error}。请根据回执继续。")
        elif turn.blocks is not None:
            self._append_anthropic_content(turn.blocks, source)
        elif text or reasoning:
            message = {"role": "assistant", "content": text}
            if reasoning or is_deepseek(self.config.provider):
                message["reasoning_content"] = reasoning
                message[OPENAI_REASONING_SOURCE] = source
            self.messages.append(message)

        actions = index_file_actions(self.context.records[start:], self.tool_registry.write_target, self._redact_action)
        if actions:
            if len(self.messages) == response_at:
                self.messages.append({"role": "assistant", "content": ""})
            self.messages[response_at]["_thinkflow_actions"] = actions

        for command in turn.deferred:
            turn.queue.skip(command,
                "Skipped because a native tool call preceded this text command. "
                "Check the tool receipts and issue a new command ID if still needed.")

        records = self.context.records[start:]
        if self._stop_for_uncertain_effect(records):
            return False
        # A batch that needs feedback returns before the next plan decision.
        # Count distinct work across those boundaries, including native calls.
        if self._plan_continuation_progress is not None:
            self._plan_continuation_progress.update(self._completed_actions(records))
            # A run can expose a real defect before the named acceptance
            # command. Repeated errors on the same bytes add no progress.
            if self._scope.revisions and any(
                    r.tool in ("bash", "python") and r.status == "failed" and r.exit_code
                    and not r.denied and (r.stderr or r.stdout) for r in records):
                self._plan_continuation_progress.add(("diagnosis", self._delivery.version_key()))
        if turn.reason == AbortReason.TOOL_FAILED:
            self._last_turn_failed = True
            self._report_failure(turn.error)
            return True
        if turn.reason == AbortReason.TOOL_USE:
            return True
        # A length continuation must keep only the post-action part of an answer.
        if turn.answer_start:
            text = reply.visible(raw[turn.answer_start:])
            self._answer_parts[:] = [text]
            if self._scope.reply:
                self._delivery.pending_text[:] = [text] if text else []
        if turn.reason == AbortReason.LENGTH:
            return self._continue_truncated(turn.finish, pending_tools=bool(turn.native),
                reasoning_only=bool(reasoning and not text and not turn.commands))
        if turn.reason not in (AbortReason.END_TURN, AbortReason.NEED_RESULT):
            return False
        return self._finish_response(records, requested=turn.reason == AbortReason.NEED_RESULT,
                                     has_answer=bool(text.strip()), unexecuted_tags=unexecuted_tags, empty=empty)

    def _retry_instruction(self):
        if self._enabled_native_tool_names():
            return '如需操作，优先直接调用当前开放的原生函数。标签样例只写在参数值里，思考时只提工具名。'
        return f'请使用完整 tf-* 标签，从行首发出。新操作从 id="{self.context.start_stamp}" 开始。'

    def _report_failure(self, parser_error_message: str):
        if parser_error_message:
            self._enable_native_write_fallback()
            message = "[THINKFLOW PARSER ERROR — 命令格式错误，思考被打断]\n" + parser_error_message
            self.view.render_error("命令格式错误，推理已打断")
        elif message := self.context.build_failure_message():
            self.context.last_failure.injected = 1
            self.view.render_error("命令执行失败，推理已打断")
        else:
            return
        self._append_feedback(message + "\n" + self._retry_instruction())

    def _continue_truncated(self, finish_reason, *, pending_tools, reasoning_only) -> bool:
        self.view.render_stream_stop(finish_reason or "length")
        if not self._can_continue():
            self.stopped_reason = 'max_auto_continues'
            self.last_error = '模型输出仍被截断，已达到自动续写上限；任务尚未完成。'
            self.view.render_error(self.last_error)
            return False
        if finish_reason == "transport_error":
            continue_message = (
                "[THINKFLOW CONTINUE — 上一轮流式连接中断]\n"
                "请从刚才中断的位置继续。不要重复已输出内容；如果命令标签被截断，"
                "请重新输出完整的 canonical tf- 命令标签并使用新的 id。"
            )
        elif finish_reason == "model_context_window_exceeded":
            self.compact(force=True)
            continue_message = (
                "[THINKFLOW CONTINUE — 已到达模型上下文窗口上限]\n"
                "从未完成处继续。按需用 recall 查原文，保留已完成操作，截断的命令请用新编号完整提交。"
            )
        else:
            continue_message = (
                "[THINKFLOW CONTINUE — 上一轮输出因为 max_tokens 被截断]\n"
                "请从刚才中断的位置继续。不要重复已输出内容；如果正在写 Markdown，"
                "请补全未完成的段落、列表或代码块。如果命令标签被截断，请重新输出完整的 "
                "canonical tf- 命令标签并使用新的 id。"
            )
        if pending_tools:
            continue_message += ('\n本轮原生工具参数未完整结束，整个原生批次均未执行。'
                                 '重新提交完整的原生调用；已成功的文本流式操作按账本保留，不要重放。')
            self._enable_native_write_fallback()
        elif reasoning_only:
            continue_message += ('\n上一轮只有思考而没有执行或可交付输出。请参照当前任务与最近的回执，'
                                 '推进最小可验证操作，避免重新展开完整方案。')
        self._continue_with(continue_message)
        return True

    def _finish_response(self, turn_records, *, requested, has_answer, unexecuted_tags, empty) -> bool:
        read_spans, write_spans = [], []
        msg, pending = self.context.result_feedback(requested=requested, read_spans=read_spans,
                                                    write_spans=write_spans)
        if msg:
            self._append_feedback(msg, read_spans=read_spans, write_spans=write_spans)
            for record in pending:
                record.injected = 1
            self.view.render_need_result_return(pending[-1].tool, pending[-1].id)
        if msg or requested:
            return True
        if turn_records:
            self.view.render_tool_summary(turn_records, registry=self.tool_registry)
        self._plan_gap = ""
        if self._continue_open_plan(turn_records):
            return True
        if self._plan_gap:
            return False
        if ((self.config.require_final_response or (empty and is_deepseek(self.config.provider)))
                and self.stopped_reason == 'completed'
                and (unexecuted_tags or not has_answer)):
            delayed = (r for r in turn_records if r.flow == TOOL_FLOW_DELAYED)
            progress = self._delivery.request_response(self._completed_actions(delayed), empty=empty)
            if not progress or not self._can_continue():
                self.stopped_reason = 'incomplete_response'
                reason = ('本轮没有新的执行进展' if not progress else
                          f'已达到自动续写上限 max_auto_continues={self.config.max_auto_continues}')
                self.last_error = f'{reason}，模型未交付最终答复。'
                self.view.render_error(self.last_error)
                return False
            if empty:
                feedback = '供应商返回了结束标记，但没有正文或工具调用，本轮没有执行操作。'
            elif unexecuted_tags:
                feedback = '上次的无前缀标签没有执行。' + self._retry_instruction()
            else:
                feedback = '上一轮没有在操作后向用户交付正文答复。'
            self._continue_with(f'[THINKFLOW CONTINUE] {feedback}对照用户请求与实际回执，'
                                '继续遗漏的工作，完成后直接用正文交付。')
            return True
        if has_answer:
            self.last_answer = "".join(self._answer_parts)
        self.view.newline()
        return False

    def _completed_actions(self, records):
        actions = set()
        for r in records:
            if r.status != 'success' or r.tool == 'update_plan':
                continue
            if r.tool == 'append':
                actions.add(r.evidence_ref)  # Identical appends are distinct commits.
            elif r.tool == 'read' and not self.tool_registry.is_override('read'):
                # A different channel is not progress. A changed file is.
                output = self.context.output_index.get(r.output_refs.get('stdout'))
                actions.add((r.content_hash, output))
            else:
                actions.add(r.native_fingerprint or r.content_hash)
        return actions

    def _open_step(self):
        # Only plans adopted by this user request participate in continuation.
        if self._plan_continuation_progress is None:
            return
        steps = self.task_plan['steps']
        step = next((s for s in steps if s['status'] == 'in_progress'), None)
        if step is None and not any(s['status'] == 'blocked' for s in steps):
            step = next((s for s in steps if s['status'] == 'pending'), None)
        return step

    def _continue_open_plan(self, records: list) -> bool:
        step = self._open_step()
        if step is None:
            return False
        seen = self._plan_continuation_progress
        seen.add(('step', step['id'], step['status']))
        if not records:
            seen.add(('missing-command', step['id']))
        if len(seen) == self._plan_checkpoint:
            self._plan_gap = f"计划步骤 {step['id']} 未完成，本轮没有新的执行进展。"
            return False
        if not self._can_continue():
            self.stopped_reason = 'max_auto_continues'
            self.last_error = '计划仍有待执行步骤，已达到自动续写上限。'
            return False
        self._plan_checkpoint = len(seen)
        self._continue_with(
            f"[THINKFLOW CONTINUE] 当前没有待回传的执行结果，计划步骤 {step['id']} 仍待执行。"
            "继续时请发出实际工具调用；需要用户决定或暂停时，将当前步骤标记为 blocked。")
        return True

    async def _check_delivery(self, *, turns_left: bool) -> bool | None:
        checked = False

        async def run_step(cmd: str, directory: Path):
            nonlocal checked
            # The first poll normally happened after the model turn. Even at
            # the turn limit, stop before admitting another build command.
            if (checked or not turns_left) and await self._admit_steering():
                return None
            checked = True
            command = Command(id=f"delivery-{uuid.uuid4().hex}", tool="bash", cwd=str(directory), cmd=cmd)
            return await self._execute_command(command, channel="delivery")

        checks = self._delivery
        projects = checks.pending_projects(self.executor.cwd) if self.config.delivery_verify else ()
        failures = {}
        for index, project in enumerate(projects):
            result = await verify_delivery(project, run_step)
            if result is None:
                return True
            if self._stop_for_uncertain_effect(self.context.records[-1:]):
                return False
            if result.success:
                del self._scope.builds[project]
            else:
                self._scope.builds[project] = "failed"
                cmd, step = result.steps[-1]
                if step.denied:
                    # Only a new edit can put these packages back in the queue.
                    self._scope.builds.update(dict.fromkeys(projects[index:], "blocked"))
                    break
                # Persist this diagnostic before either steering or the turn
                # limit can interrupt the remaining build queue.
                self._append_feedback(self._redact_action(result.to_feedback()))
                failures[project] = f"{project} ({cmd}: {step.error or f'exit {step.exit_code}'})"

        if checked and await self._admit_steering():
            return True
        can_run = "bash" in self._available_tools(native=False)
        if self.config.delivery_verify and self._scope.builds:
            blocked = {p for p, status in self._scope.builds.items() if status == "blocked"}
            if not blocked and can_run and failures and self._delivery_fix_count < self.config.max_delivery_fix_attempts:
                self._delivery_fix_count += 1
                return True
            self.stopped_reason = "delivery_verification_failed"
            if blocked:
                refs = set(self.conversation.assignment_refs)
                for r in self.context.records:
                    if r.request_ref in refs and r.denied and r.tool == "bash" and r.path and Path(r.path) in blocked:
                        failures[Path(r.path)] = f"{r.path} ({r.cmd}): {r.error}"
            reasons = [failures.get(p, str(p)) for p in self._scope.builds]
            self.last_error = "构建验证仍未通过：" + "、".join(reasons)
            self.view.render_error(self.last_error)
            return False

        if not self.config.auto_verify_runnable_artifacts or not self._scope.script_runs:
            return None
        scripts = await asyncio.to_thread(checks.pending_scripts, self.executor)
        if await self._admit_steering():
            return True
        if scripts:
            refs = set(self.conversation.assignment_refs)
            denied = checks.denied_scripts(self.context.records, refs, scripts, self.executor.cwd)
            if denied:
                self.stopped_reason = "delivery_verification_failed"
            elif not self._can_continue():
                self.stopped_reason = "max_auto_continues"
            elif not can_run or scripts == checks.prompted_scripts:
                self.stopped_reason = "delivery_verification_failed"
            else:
                checks.prompted_scripts = scripts
                self._continue_with(checks.script_feedback(scripts))
                self.view.render_info("检测到脚本写入后尚未运行，已要求模型继续验证")
                return True
            reason = "脚本运行未获批准" if denied else "缺少脚本运行回执" if can_run else "当前配置未开放 bash，无法验证脚本"
            self.last_error = reason + "：" + "、".join(map(str, sorted(denied or scripts)))
            self.view.render_error(self.last_error)
            return False
        return None

    def _append_anthropic_content(self, content, anthropic_source):
        """Keep closed blocks on interruption; unexecuted native calls have no result."""
        if content is not None:
            blocks = [block for block in content if block['type'] != 'tool_use']
            if blocks:
                message = {'role': 'assistant', 'content': blocks}
                if anthropic_source and any(block['type'] in ANTHROPIC_THINKING_BLOCKS for block in blocks):
                    message[ANTHROPIC_THINKING_SOURCE] = anthropic_source
                self.messages.append(message)
                return message

    async def _events_until_failure(self, response, queue, content_blocks=None, dsml=None):
        """Race socket reads against execution failure, including stalled SSE."""
        stream = (self._process_stream(response) if content_blocks is None else
                  self._process_stream(response, content_blocks=content_blocks))
        iterator = stream.__aiter__()
        order = CheckOrder(self.parser, self.text_parser)
        pending = failed = None
        try:
            while not queue.batch.stop.is_set():
                if queue.confirmed:
                    # No worker can fail during this read. Still yield for
                    # cancellation when a provider buffers many events at once.
                    await asyncio.sleep(0)
                    event = await anext(iterator, None)
                else:
                    if failed is None:
                        failed = asyncio.create_task(queue.batch.stop.wait())
                    pending = asyncio.create_task(anext(iterator, None))
                    done, _ = await asyncio.wait((pending, failed), return_when=asyncio.FIRST_COMPLETED)
                    if failed in done:
                        break
                    event = pending.result()
                    pending = None
                if event is None:
                    return
                for normalized in ((event,) if dsml is None else dsml.feed(event)):
                    for ready in order.feed(normalized):
                        yield ready
        finally:
            for task in (pending, failed):
                if task and not task.done():
                    task.cancel()
            await asyncio.gather(*(t for t in (pending, failed) if t), return_exceptions=True)
            await iterator.aclose()

    async def _send_stream_request(self, path: str, body: dict) -> Optional[httpx.Response]:
        """发送流式请求，针对网络错误和临时 HTTP 错误做轻量重试。"""
        retryable_status = {408, 409, 425, 429, 500, 502, 503, 504}
        attempts = max(1, self.config.max_retries + 1)
        turn_usage = self.usage.turns[-1] if self.usage.turns else None

        for attempt in range(attempts):
            try:
                request = self.client.build_request("POST", path, json=body)
                if turn_usage is not None:
                    turn_usage.http_attempts = (turn_usage.http_attempts or 0) + 1
                response = await self.client.send(
                    request,
                    stream=True,
                )
            except Exception as e:
                retryable = isinstance(e, httpx.TransportError) and not isinstance(
                    e, (httpx.UnsupportedProtocol, httpx.LocalProtocolError))
                if retryable and attempt + 1 < attempts:
                    await asyncio.sleep(self.config.retry_backoff_seconds * (2 ** attempt))
                    continue
                self.last_error = f"API 调用失败: {e}"
                self.view.render_error(self.last_error)
                return None
            except Exception as e:
                self.last_error = f"API 调用失败: {e}"
                self.view.render_error(self.last_error)
                return None

            if response.status_code == 200:
                if turn_usage is not None:
                    turn_usage.successful_responses += 1
                self.last_error = ""
                return response

            error_text = ""
            try:
                async for chunk in response.aiter_text():
                    error_text += chunk[:500 - len(error_text)]
            except Exception as e:
                # HTTPX marks the response closed before a transport's EOF cleanup.
                if response.is_closed:
                    error_text = error_text or str(e)
                elif isinstance(e, httpx.HTTPError):
                    error_text = str(e)
                else:
                    raise
            finally:
                if not response.is_closed:
                    try:
                        await response.aclose()
                    except Exception as e:
                        error_text = error_text or str(e)

            if response.status_code in retryable_status and attempt + 1 < attempts:
                await asyncio.sleep(self.config.retry_backoff_seconds * (2 ** attempt))
                continue

            self.last_error = f"HTTP {response.status_code}: {error_text[:500]}"
            self.view.render_error(self.last_error)
            return None

        return None

    def _process_stream(self, response, *, content_blocks=None):
        usage = self.usage.turns[-1] if self.usage.turns else None
        return process_sse(response, content_blocks=content_blocks, turn_usage=usage)

    _CMD_TAG_RE = re.compile(r'<(?:tf-)?(?:' + '|'.join(TOOLS) + r')[/ >]')

    @staticmethod
    def _command_detail(command: Command) -> str:
        if command.tool == "copy" and command.path and command.dest:
            return f"{command.path} -> {command.dest}"
        if command.cwd:
            return f"[{command.cwd}] {command.cmd or ''}"
        return command.path or command.dest or command.cmd or command.ref or ""

    def _tool_event(self, kind: str, command: Command, channel: str, result=None, tool_input=None):
        if kind == "tool_started" and channel != "native" and self._run_active:
            # Replayed IDs and skipped commands never reach the handler.
            self.usage.turns[-1].commands_executed += 1
        payload = {
            "id": command.id, "tool": command.tool, "channel": channel,
            "request_ref": self.context.current_request,
            "flow": self.tool_registry.flow(command.tool, native=channel == "native"),
            "risk": self.tool_registry.risk(command.tool),
            "path": command.cwd or command.path or "", "dest": command.dest or "",
            "need_result": command.need_result,
            "input_hash": self._command_fingerprints.get(command.id) or _command_hash(command),
            "cmd": self.config.security.redact_text(command.cmd or "")[:2000],
            "content_bytes": len((command.content or "").encode("utf-8")),
        }
        if result is not None:
            payload["path"] = self.context.records[-1].path or ""
            payload.update(success=result.success, error=result.error,
                           status=result.status_str, bytes_written=result.bytes_written,
                           change_id=getattr(result, 'change_id', ''))
        if tool_input is not None:
            summary = {key: value for key, value in tool_input.items() if key not in ("content", "old_text", "new_text", "edits")}
            payload["input_summary"] = self.config.security.redact_text(json.dumps(summary, ensure_ascii=False))[:2000]
        self.events.emit(kind, **payload)

    async def _authorize_tool(self, command: Command, tool_input: dict) -> str:
        error = self._approval_error(command.tool)
        if not error:
            return ""
        self.events.emit("approval_required", id=command.id, tool=command.tool,
                         path=command.cwd or command.path or "", risk=self.tool_registry.risk(command.tool),
                         flow=self.tool_registry.flow(command.tool))
        if self.approval_handler is None:
            return error
        if await self.approval_handler(command.tool, deepcopy(tool_input)):
            return ""
        return f"[THINKFLOW APPROVAL DENIED] tool={command.tool}; no side effect was executed."

    async def _prior_receipt(self, command: Command, fingerprint: str, tool_input: dict | None = None):
        previous = self.context.original_receipt(command.id)
        executed = command.id in self._command_fingerprints
        if not (executed or previous or command.repeated_id or command.id in self.context.skipped_ids
                or self.context.archived_id(command.id, native=tool_input is not None)):
            return None
        # A plan can keep a receipt alive longer than the execution window.
        expected = self._command_fingerprints.get(command.id)
        if previous and previous.status == 'unknown':
            self._replayed_unknown_effect = True
        if previous:
            identity = previous.native_fingerprint or previous.content_hash
            if not previous.native_fingerprint and fingerprint.startswith('native:'):
                # Pre-upgrade native receipts kept their JSON identity only in the ID window.
                if previous.content_hash == _command_hash(command):
                    identity = expected
            if not expected:
                expected = identity
        # Only the current response may reuse a guarded success. Never turn a
        # historical receipt into proof of the present condition or write.
        guarded = command.tool == "check"
        if self._write_conditions and (field := self.tool_registry.write_target(command.tool)):
            if previous and expected == fingerprint == identity:
                target = previous.dest if field == "dest" else previous.path
            else:
                target = (vars(command) if tool_input is None else tool_input).get(field)
            guarded = not isinstance(target, str) or not target or bool(self._conditions_for(target))
        current = not guarded or command.id in self._turn_checks
        if (previous and previous.status == "success" and expected == fingerprint == identity
                and (field := self.tool_registry.write_target(command.tool))):
            target = previous.dest if field == "dest" else previous.path
            current = current and not self._scope.conflict(target)
            if current and target and previous.output_revision and not self.tool_registry.is_override(command.tool):
                path = Path(self.executor.write_key(target))
                current = await asyncio.to_thread(self.executor.confirm_revision, str(path), previous.output_revision)
                if current:
                    self._delivery.note_present(path)
                    self._delivery.revisions[path] = previous.output_revision
        if previous and current and previous.tool == command.tool and expected == fingerprint == identity:
            self.events.emit('tool_replay', id=command.id, tool=command.tool, disposition='same_input')
            if previous.status != "success":
                self.context._last_failure = previous
            if command.need_result:
                self.context._last_need_result = previous
            elif previous.status == 'success' and previous.flow == TOOL_FLOW_BLOCKING and not fingerprint.startswith('native:'):
                self.context.repeat_auto_result(previous)
            process_output = (previous.result_content is not None or previous.exit_code is not None
                              or command.tool in ('bash', 'python'))
            return ExecutionResult(success=previous.status == "success", tool=command.tool,
                                   path=previous.path or "", error=previous.error,
                                   stdout=previous.stdout if process_output else '',
                                   content=(previous.result_content or '') if process_output else previous.stdout,
                                   stderr=previous.stderr,
                                   bytes_written=previous.bytes_written, exit_code=previous.exit_code,
                                   status=previous.status, truncated=previous.replay_truncated,
                                   output_refs=dict(previous.output_refs), output_sizes=dict(previous.output_sizes),
                                   read_note=previous.read_note, denied=bool(previous.denied))
        self.events.emit('tool_replay', id=command.id, tool=command.tool,
                         disposition='different_input' if expected and expected != fingerprint else 'unresolved')
        outdated = not current and previous and previous.status == 'success' and expected == fingerprint
        result = ExecutionResult(success=False, tool=command.tool, status="conflict" if outdated else "",
            error=(f"Command id={command.id} has only a historical receipt. Recheck using a new id."
                   if outdated else f"Command id={command.id} conflicts with an earlier or unresolved command; use a new id."))
        self.context.record(command, result, flow=self.tool_registry.flow(command.tool, native=tool_input is not None),
                            risk=self.tool_registry.risk(command.tool))
        return result

    def _remember_command(self, command_id: str, fingerprint: str):
        self._command_fingerprints[command_id] = fingerprint
        if len(self._command_fingerprints) > MAX_EXECUTED_IDS:
            self._command_fingerprints.popitem(last=False)

    def _settle_command(self, command, result, channel, fingerprint="", *, cancelled=False):
        """Commit the receipt before publishing completion to durable observers."""
        native = channel == "native"
        self.context.record(command, result, flow=self.tool_registry.flow(command.tool, native=native),
                            risk=self.tool_registry.risk(command.tool), content_hash="" if native else fingerprint,
                            native_fingerprint=fingerprint if native else "")
        if channel == "delivery" and command.tool == "bash" and not cancelled:
            self.context.records[-1].injected = 1
            self.context.clear_flags()
        if command.tool == "check" and result.success:
            self._turn_checks.add(command.id)
        self._tool_event("tool_completed", command, channel, result)

    async def _execute_command(self, command: Command, *, channel: str = "text",
                               tool_input: dict | None = None, input_error: str = "") -> ExecutionResult:
        """Both wire formats share the identity window, intent log and final receipt."""
        native = channel == "native"
        if native:
            fingerprint = "native:" + hashlib.sha256(json.dumps(
                {"tool": command.tool, "input": tool_input, "input_error": input_error},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
        else:
            fingerprint = _command_hash(command)
        previous = await self._prior_receipt(command, fingerprint, tool_input)
        if previous is not None:
            return previous
        self._remember_command(command.id, fingerprint)
        if not native:
            try:
                tool_input = self._text_arguments(command)
            except (ValueError, TypeError) as exc:
                if command.tool not in self.parser.json_tools:
                    raise
                input_error = self._json_error(command, exc)
        if not input_error and (native or command.tool in self.parser.json_tools):
            command = self._targeted_call(command, tool_input)
        if not native:
            detail = self._command_detail(command)
            self.view.render_command_start(command.tool, command.id, detail, need_result=command.need_result,
                                           registry=self.tool_registry)
        self._tool_event("tool_started", command, channel, tool_input=tool_input if native else None)
        try:
            if error := input_error or (native and self._native_protocol_error(command.tool)):
                result = ExecutionResult(False, command.tool, error=error)
            else:
                result = await self._execute_registered(command, tool_input, native=native)
                if (not result.success and not native and command.tool == "list_files"
                        and command.content is None and not self.tool_registry.is_override("list_files")):
                    params = json.dumps(tool_input, ensure_ascii=False, separators=(",", ":"))
                    result.error = f"list_files {params} — {result.error}"
        except asyncio.CancelledError as exc:
            result = (exc.result if isinstance(exc, ExecutionCancelled) else
                      ExecutionResult(False, command.tool, path=command.path or "", status="cancelled",
                                      error="Execution cancelled; inspect any operation already in progress."))
            self._settle_command(command, result, channel, fingerprint, cancelled=True)
            raise
        except Exception as exc:
            if not native:
                raise
            result = ExecutionResult(False, command.tool, error=str(exc))
        if channel == "refresh" and result.success:
            result.read_note = (result.read_note + "\n[冲突后已重新读取。请据此核对改动，不要重复读取已提供的范围。]").lstrip()
        self._settle_command(command, result, channel, fingerprint)
        if not native:
            extra = result.error[:80] if not result.success else (
                f"{result.bytes_written:,} bytes" if result.bytes_written else
                f"exit={result.exit_code}" if result.exit_code is not None else "")
            self.view.render_command_exec(command.tool, command.id, detail, success=result.success, extra=extra,
                                          need_result=command.need_result, registry=self.tool_registry)
        return result

    def _stop_for_uncertain_effect(self, records):
        if self._replayed_unknown_effect or any(record.status == 'unknown' for record in records):
            self.last_error = '工具可能已经修改文件，但执行回执未完整保存。已停止自动继续，请核对实际文件后恢复。'
            self.stopped_reason = 'unconfirmed_side_effect'
            self.view.render_error(self.last_error)
            return True
        return False

    async def _handle_traditional_tools(self, tool_calls: list[dict], *, assistant_text='', reasoning='',
                                        assistant_content=None, reasoning_source=None, delivery=None, prefix=""):
        """处理传统 tool_use（read 等），支持分片参数和多工具并发返回。"""
        # Tool-event snapshots retain signed state before execution. Until all
        # results exist, omit tool_use blocks so interruption leaves no orphan calls.
        checkpoint = delivery.prefix_blocks(assistant_content) if delivery else assistant_content
        assistant_message = self._append_anthropic_content(checkpoint, reasoning_source)
        normalized = []
        results = []
        batch = CommandBatch()
        receipts = []

        for idx, tool_data in enumerate(tool_calls):
            tool_name = tool_data.get("name", "")
            tool_id = tool_data.get("id") or f"tool_{self._turn_count}_{idx}"
            raw_input = tool_data.get("input", "")
            input_error = ""
            try:
                tool_input = self._json_arguments(raw_input or "{}")
            except (ValueError, TypeError) as exc:
                tool_input = {}
                input_error = f"Invalid tool arguments: {exc}"
                if assistant_content is not None:
                    next(block for block in assistant_content
                         if block['type'] == 'tool_use' and block['id'] == tool_id)['input'] = {}

            self.view.render_tool_call(tool_name, tool_input, registry=self.tool_registry)
            independent = self.tool_registry.information_only(tool_name)
            start = len(self.context.records)
            result = await self._execute_traditional_result(
                tool_name, tool_input, tool_id=tool_id, input_error=input_error,
                skip_reason=("Skipped because an earlier native command failed; no side effect was executed."
                             if batch.skips(independent) else ""))
            batch.finish(result, independent)
            if len(self.context.records) > start:
                receipts.append(self.context.records[-1])
            result_text = self._format_tool_result(result)
            evidence = self.context.evidence_ref_for(tool_id) if result.success else ''
            result_text = native_receipt(tool_id, evidence, tool_name, result.status_str) + result_text
            self.view.render_tool_result(tool_name, result_text, registry=self.tool_registry)

            normalized.append({"type": "tool_use", "id": tool_id, "name": tool_name, "input": tool_input})
            results.append({"type": "tool_result", "tool_use_id": tool_id,
                            "content": result_text, "is_error": not result.success})

        if delivery:
            if batch.failed:
                assistant_text = prefix
                assistant_content = checkpoint
            else:
                delivery.confirm()
                self.view.flush_text()

        if assistant_content is None and self.config.provider.format == "openai":
            message = {"role": "assistant", "content": assistant_text or None,
                       "tool_calls": openai_tool_calls(normalized)}
            if reasoning or is_deepseek(self.config.provider):
                message.update(reasoning_content=reasoning)
                message[OPENAI_REASONING_SOURCE] = reasoning_source
            self.messages.append(message)
            self.messages.extend(openai_tool_results(results))
        else:
            blocks = assistant_content if assistant_content is not None else normalized
            if assistant_message is None:
                self.messages.append({"role": "assistant", "content": blocks})
            else:
                assistant_message["content"] = blocks
            self.messages.append({"role": "user", "content": results})
        # Mark only after provider result messages exist. A durable tool event
        # snapshot taken earlier must retain pending feedback for crash recovery.
        if results:
            self.conversation.hold_feedback(len(self.messages) - 1)
        for receipt in receipts:
            receipt.injected = 1

    async def _execute_traditional_tool(self, tool_name: str, tool_input: dict, *, tool_id=None, input_error="") -> str:
        result = await self._execute_traditional_result(tool_name, tool_input, tool_id=tool_id,
                                                      input_error=input_error)
        return self._format_tool_result(result)

    def _enable_native_write_fallback(self):
        provider = self.config.provider
        if (provider.enable_native_tools and not provider.native_tools
                and self._available_tools(native=True).intersection(FILE_WRITES)):
            if not self.native_write_fallback:
                self.view.render_info('流式命令格式有误，已开放原生文件工具。')
            self.native_write_fallback = True

    def _native_protocol_error(self, name):
        # Diagnose known tag names/fragments only. Never translate and execute a
        # malformed call: arguments may also belong to a different tool.
        match = re.match(r'^tf-([a-z][a-z0-9_]*)(?:\s|$)', name)
        if self.tool_registry.has(name) or not match or match[1] not in self.parser.tools:
            return ''
        self._enable_native_write_fallback()
        canonical = match[1]
        available = canonical in self._enabled_native_tool_names()
        correction = (f'下一轮使用原生函数 {canonical}，参数按提供的JSON schema填写。'
                      if available else f'该原生函数当前未开放；如需流式执行，请输出完整的tf-{canonical}文本标签。')
        return (f'[THINKFLOW PROTOCOL ERROR] {name!r}是流式标签名/片段，不是原生函数名；本调用未执行。'
                + correction + '原生工具名中不要包含tf-、id属性或尖括号。已成功操作按回执保留，不要重做。')

    async def _execute_traditional_result(self, tool_name: str, tool_input: dict, *, tool_id=None,
                                          input_error="", skip_reason="") -> ExecutionResult:
        builtin = tool_name in TOOLS and not self.tool_registry.is_override(tool_name)
        fields = {}
        for key in ("path", "dest", "cmd", "content", "old_text", "new_text", "ref", "query"):
            value = tool_input.get(key)
            fields[key] = value if isinstance(value, str) else None
            if builtin and value is not None and not isinstance(value, str):
                input_error = input_error or f"Invalid tool arguments: {key} must be a string"
        command = Command(id=tool_id or f"native_{self._turn_count}_{len(self.context.records)}",
                          tool=tool_name, need_result=True, **fields)
        if builtin and tool_name in ("bash", "python") and "cwd" in tool_input:
            if isinstance(tool_input["cwd"], str):
                command.cwd = tool_input["cwd"]
            else:
                input_error = input_error or "Invalid tool arguments: cwd must be a string"
        if builtin and tool_name == 'edit':
            command.match = tool_input.get('match')
            command.edits = tool_input.get('edits')
        if builtin and tool_name == 'recall':
            command.offset = tool_input.get('offset', 0)
            command.limit = tool_input.get('limit', RECALL_PAGE_CHARS)
        elif builtin and tool_name == 'read':
            if isinstance(tool_input.get('glob'), str):
                command.glob = tool_input['glob']
            command.offset = tool_input.get('offset')
            command.limit = tool_input.get('limit')
            for key in ('offset', 'limit'):
                if key in tool_input and (type(tool_input[key]) is not int or tool_input[key] < 1):
                    input_error = input_error or f"Invalid tool arguments: read {key} must be a positive integer"
        if builtin and tool_name == "python":
            code = tool_input.get("code")
            command.cmd = code if isinstance(code, str) else None
            if not isinstance(code, str):
                input_error = input_error or "Invalid tool arguments: code must be a string"
        if skip_reason:
            result = ExecutionResult(False, tool_name, status="skipped", error=skip_reason)
            self._settle_command(self._targeted_call(command, tool_input) if not input_error else command, result, "native")
            return result
        result = await self._execute_command(command, channel="native", tool_input=tool_input,
                                              input_error=input_error)
        if not result.success:
            self._last_turn_failed = True
        return result

    def _approval_error(self, tool_name: str) -> str:
        """Return an execution-blocking approval error for risky tools, if any."""
        mode = self.config.security.approval_mode
        risk = self.tool_registry.risk(tool_name)
        flow = self.tool_registry.flow(tool_name)
        if mode == "request_all" and (risk == TOOL_RISK_HIGH or flow == TOOL_FLOW_CONFIRM):
            return (
                "[THINKFLOW APPROVAL REQUIRED] "
                f"tool={tool_name} risk={risk} flow={flow}. "
                "当前 security.approval_mode=request_all；请让用户确认，或切换 sandbox/open/approval 策略后再执行。"
            )
        return ""

    def _format_tool_result(self, result: ExecutionResult) -> str:
        originals = [f"Original {name}: {ref} ({result.output_sizes[name]} characters; use recall)"
                     for name, ref in result.output_refs.items()
                     if result.truncated or result.output_sizes[name] > RECALL_PAGE_CHARS]
        notice = "\n".join(originals)
        if (result.tool in ("bash", "python") or result.exit_code is not None
                or result.tool not in TOOLS and (result.stdout or result.stderr)):
            parts = [f"exit_code: {result.exit_code}"]
            if result.content:
                parts.append(result.content)
            if result.stdout:
                parts.append(f"stdout:\n{result.stdout}")
            if result.stderr:
                parts.append(f"stderr:\n{result.stderr}")
            if not result.success and result.error not in (result.stdout, result.stderr):
                parts.append(f"error: {result.error or 'bash failed'}")
            if result.truncated:
                parts.append("[THINKFLOW TRUNCATED] 输出已截断。")
            if result.archive_error or result.read_note:
                parts.append(result.archive_error or result.read_note)
            if notice:
                parts.append(notice)
            return "\n".join(parts)
        notice = "\n".join(part for part in (result.read_note, notice) if part)
        if not result.success:
            return "\n".join(part for part in (result.error or f"{result.tool} failed", notice) if part)
        if result.tool in ("read", "recall", *SEARCH_TOOLS):
            text = result.content
            if result.truncated:
                text += "\n\n[THINKFLOW TRUNCATED] 只保存了本次返回的片段。其余内容须继续读取或缩小查询范围。"
            if notice:
                text += "\n" + notice
            return text
        if result.content or result.tool not in TOOLS:
            return result.content + ("\n" + notice if notice else "")
        if result.bytes_written:
            return f"{result.tool} ok: {result.bytes_written} bytes"
        return f"{result.tool} ok"

    async def close(self):
        """清理。"""
        try:
            if "client" in vars(self):
                await self.client.aclose()
        finally:
            self.outputs.close()

    def to_snapshot(self) -> dict:
        """导出可恢复会话状态。"""
        pending = self._unfinished
        if self._run_active and self.conversation.current_ref:
            pending = self._run_checkpoint("interrupted")
        return {
            "version": 1,
            "session_id": self.session_id,
            "messages": deepcopy(self.messages),
            "conversation": self.conversation.to_dict(),
            # Keep the inputs of a tested delivery for an explicit continuation.
            # Only pending requests are marked unfinished.
            **self._scope.snapshot(interrupted=bool(pending or self._scope.tests_requested)),
            **({"paused_delivery": self._paused_scope.snapshot(interrupted=True).get("delivery", {})}
               if self._paused_scope else {}),
            **({"unfinished": dict(pending)} if pending else {}),
            "read_baselines": self.executor.snapshot_read_baselines(),
            "outputs": self.outputs.to_dict(),
            "task_plan": deepcopy(self.task_plan),
            "native_write_fallback": self.native_write_fallback,
            "additional_native_tools": sorted(self.additional_native_tools),
            "context": self.context.to_dict(),
            # Keep the original disk format, including older IDs with no fingerprint.
            "executed_ids": list(self._command_fingerprints),
            "command_fingerprints": {k: v for k, v in self._command_fingerprints.items() if v is not None},
            "turn_count": self._turn_count,
            "compaction_count": self.compaction_count,
            "event_sequence": self.events.sequence,
            "usage": self.usage.to_dict(),
        }

    def load_snapshot(self, data: dict, *, output_dir=None):
        """Restore a complete session or leave the current one usable."""
        if self._run_active:
            raise RuntimeError("Cannot replace a running session")
        session_id = data.get('session_id', self.session_id)
        headers = httpx.Headers(self._build_headers(session_id))
        messages = deepcopy(data.get("messages", []))
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            raise ValueError("会话消息格式损坏。")
        conversation = ConversationContext.from_dict(data.get('conversation', {}))
        scope = DeliveryScope(self.executor.write_key, data.get("delivery"))
        paused = (DeliveryScope(self.executor.write_key, data["paused_delivery"])
                  if "paused_delivery" in data else None)
        unfinished = deepcopy(data.get("unfinished"))
        if unfinished or paused or scope.revisions:
            # Restore obligations before any explicit compaction, even if the
            # next user input is only a status question.
            (paused or scope).restore_assignment(conversation)
        if unfinished and conversation.active_refs and conversation.current_ref == unfinished['request_ref']:
            unfinished.setdefault("first_request_ref", conversation.active_refs[0])
        stopped_reason = unfinished["reason"] if unfinished else ""
        restore_summary(messages, conversation, self.config.compaction)
        plan = validate_plan(data.get('task_plan', {'explanation': '', 'steps': []}))
        tools = set(data.get('additional_native_tools', []))
        context = ContextManager.from_dict(data.get("context", {}), output_store=self.outputs,
                                           redact_output=self.executor.redact_output)
        restore_file_actions(messages, context.records, self.tool_registry.write_target, self._redact_action)
        restored = [str(item) for item in data.get("executed_ids", []) if item][-MAX_EXECUTED_IDS:]
        saved = data.get("command_fingerprints", {})
        fingerprints = OrderedDict((key, str(saved[key]) if key in saved else None) for key in restored)
        turns = int(data.get("turn_count", 0) or 0)
        compactions = int(data.get("compaction_count", 0) or 0)
        sequence = int(data.get("event_sequence", 0) or 0)
        # Usage is diagnostic. Older snapshots can lack these counters.
        try:
            usage = SessionUsage.from_dict(deepcopy(data.get("usage") or {}))
        except (TypeError, ValueError, AttributeError):
            usage = SessionUsage(label="thinkflow")

        # A moved or incomplete output archive can fail after the read ranges
        # are decoded. Keep the old grants and output binding together.
        prior_reads = self.executor.snapshot_read_baselines()
        try:
            self.executor.restore_read_baselines(data.get('read_baselines', {}))
            self.outputs.load(data.get('outputs', {}), root=output_dir, verify=True)
        except Exception:
            self.executor.restore_read_baselines(prior_reads)
            raise

        self.session_id = session_id
        if "client" in vars(self):
            self.client.headers.update(headers)
        self.messages, self.conversation, self.context = messages, conversation, context
        self._scope = scope
        self._paused_scope = paused
        # A tool-event checkpoint can precede the previous turn's cleanup.
        self.context.clear_flags()
        self.task_plan = plan
        self.native_write_fallback = data.get('native_write_fallback') is True
        self.additional_native_tools = tools
        self._command_fingerprints = fingerprints
        self._turn_count = self.events.turn = turns
        self.events.sequence = sequence
        self.usage = usage
        self.compaction_count = compactions
        self.last_compaction = None
        self.last_input_tokens_estimate = 0
        self._reset_run_state()
        self._workspace_notice = None
        self._unfinished = unfinished
        self.stopped_reason = stopped_reason
        self._turn_checks.clear()
        self.parser.reset()
        self.text_parser.reset()
        if (store := getattr(self, "session_store", None)) is not None:
            store.accept_snapshot(data)
