"""
ThinkFlow CLI — 命令行入口

用法：
    thinkflow                           # 交互模式
    thinkflow "你的 prompt"              # 单次模式
    thinkflow --verbose                 # 显示 thinking 流
"""

import argparse
import asyncio
import html
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from .agent_loop import AgentLoop
from .feedback import project_receipt_echo
from .interactive_controller import InteractiveController, add_input_bindings, clip_line, save_unbound_session, slash_parts
from .model_registry import (
    discover_openai_models,
    merge_provider_layer,
    provider_catalog,
    resolve_auto_model,
)
from .provider import (ADAPTIVE_EFFORTS, DEEPSEEK_EFFORTS, OPENAI_EFFORTS, THINKING_PRESETS,
                       ProviderConfig, ProviderProfileConfig, normalize_thinking_effort,
                       thinking_choices, thinking_kind, thinking_label, thinking_setting,
                       validate_thinking_budget)
from .prompts import BUILTIN_SYSTEM_PROMPT
from .security import BASH_POLICIES, SecurityPolicy, normalize_security_profile, select_security_profile
from .session import InvalidSessionError, SessionStore, StaleSessionError, transcript_text
from .desktop_journal import pending_intents
from .runtime_context import thinkflow_home
from .runtime import resolve_system_prompt, build_provider_profiles, create_agent, effective_config
from .configuration import (load_configuration, apply_env_defaults,
                            read_config as load_config, merge_settings, parse_setting_value,
                            set_setting, string_list, validate_runtime_settings,
                            explicit_thinking_mode, migrate_legacy_thinking_settings)
from . import renderer


# ===== Slash Commands =====

@dataclass(frozen=True)
class SlashCommandSpec:
    name: str
    description: str
    category: str = "general"
    selectable: bool = False


PERMISSION_MODES = ("read-only", "workspace-write", "danger-full-access")
SANDBOX_OPTIONS = (*PERMISSION_MODES, "locked", "balanced", "open")
SANDBOX_USAGE = "|".join(SANDBOX_OPTIONS)

SLASH_COMMAND_SPECS = (
    SlashCommandSpec("/help", "显示帮助", "system"),
    SlashCommandSpec("/exit", "退出（也可用 /quit /q）", "system"),
    SlashCommandSpec("/quit", "退出", "system"),
    SlashCommandSpec("/q", "退出", "system"),
    SlashCommandSpec("/new", "开始新会话并清空当前上下文", "session"),
    SlashCommandSpec("/resume", "选择或恢复会话：/resume [编号|路径]", "session", selectable=True),
    SlashCommandSpec("/clear", "清空对话历史", "session"),
    SlashCommandSpec("/usage", "显示本次会话 token 用量", "status"),
    SlashCommandSpec("/savings", "显示 ThinkFlow 估算节省量", "status"),
    SlashCommandSpec("/status", "显示当前配置和上下文状态", "status"),
    SlashCommandSpec("/ctx", "显示当前上下文状态", "status"),
    SlashCommandSpec("/model", "选择模型：/model [provider/model|model]", "model", selectable=True),
    SlashCommandSpec("/models", "列出 provider 模型；/models refresh 重新拉取 active provider", "model"),
    SlashCommandSpec("/models refresh", "重新获取当前 provider 的模型列表", "model"),
    SlashCommandSpec("/thinking", "查看或选择当前模型的思考档位：/thinking [档位|预算|adaptive:高强度]", "model", selectable=True),
    SlashCommandSpec("/btw", "在当前批次结束后补充当前任务，空闲时直接发送", "runtime"),
    SlashCommandSpec("/steer", "补充当前任务（同 /btw）", "runtime"),
    SlashCommandSpec("/cancel", "打断当前正在运行的模型请求", "runtime"),
    SlashCommandSpec("/queue", "查看待发消息，支持 edit 编号 新文本、remove 编号、resume", "runtime"),
    SlashCommandSpec("/tools", "显示可用工具", "inspect"),
    SlashCommandSpec("/interfaces", "显示开放接口状态", "inspect"),
    SlashCommandSpec("/skills", "列出可用 skills，可加关键词过滤", "inspect"),
    SlashCommandSpec("/security", "显示安全/沙箱配置", "security"),
    SlashCommandSpec("/sandbox", f"查看或切换沙箱 /sandbox {SANDBOX_USAGE}", "security"),
    SlashCommandSpec("/pwd", "显示当前工作目录", "status"),
    SlashCommandSpec("/compact", "立即压缩旧上下文", "runtime"),
    SlashCommandSpec("/verbose", "切换 thinking 流显示", "runtime"),
    SlashCommandSpec("/save", "保存当前会话快照", "session"),
    SlashCommandSpec("/stamps", "显示当前戳记状态", "inspect"),
    SlashCommandSpec("/cmds", "用 requests --find 关键词 搜交办，request:N 查操作，receipt:N 查回执", "inspect"),
)

SLASH_COMMANDS = {spec.name: spec.description for spec in SLASH_COMMAND_SPECS}


@dataclass
class SelectionItem:
    value: object
    label: str
    meta: str = ""
    detail: str = ""


@dataclass
class ModelSelection:
    provider_name: str
    model: str


def provider_channel_label(provider: ProviderConfig) -> str:
    if provider.profile_name:
        return provider.profile_name
    if len(provider.provider_profiles) == 1:
        profile = provider.provider_profiles[0]
        if profile.name == "default" and profile.base_url == provider.base_url:
            return profile.name
    return provider.model_source or provider.format or "provider"


def apply_provider_profile(agent: AgentLoop, profile: ProviderProfileConfig, model: str):
    agent.config.provider.select_profile(profile, model)
    agent.refresh_provider_client()


def _model_profiles(provider: ProviderConfig) -> list[ProviderProfileConfig]:
    return provider.provider_profiles or [provider.as_profile(provider_channel_label(provider))]


def find_provider_profile(provider: ProviderConfig, name: str) -> ProviderProfileConfig | None:
    lowered = name.lower()
    for profile in provider.provider_profiles:
        if profile.name.lower() == lowered:
            return profile
    return None


def _listed_models(profile, active_model):
    models = list(dict.fromkeys(profile.models))
    selected = active_model or profile.model
    if selected and selected not in models:
        models.insert(0, selected)
    return models


def build_model_selection_items(agent: AgentLoop) -> list[SelectionItem]:
    provider = agent.config.provider
    items = []
    for profile in _model_profiles(provider):
        active_model = provider.model if profile.name == provider_channel_label(provider) else None
        for model in _listed_models(profile, active_model):
            current = "current" if model == active_model else ""
            source = profile.model_source or ("discoverable" if profile.model_discovery_enabled else "configured")
            items.append(
                SelectionItem(
                    value=ModelSelection(profile.name, model),
                    label=f"{model}  - {profile.name}",
                    meta=current,
                    detail=source,
                )
            )
    return items


def build_thinking_selection_items(provider: ProviderConfig) -> list[SelectionItem]:
    current = thinking_setting(provider)
    levels = thinking_choices(provider)
    if thinking_kind(provider) == "anthropic":
        labels = {value: (name + "  ", desc) for name, value, desc in THINKING_PRESETS}
        adaptive = provider.thinking_mode == "adaptive"
        current_choice = f"adaptive:{current}" if adaptive else current
        items = []
        for value in levels:
            if isinstance(value, str) and value.startswith("adaptive:"):
                effort = value.split(":", 1)[1]
                items.append(SelectionItem(
                    value, f"adaptive:{effort}", "current" if value == current_choice else "",
                    f"Anthropic adaptive 思考 · {effort}"))
            else:
                prefix, desc = labels.get(value, ("", "已配置预算"))
                items.append(SelectionItem(
                    value, f"{prefix}{value:,} tokens",
                    "current" if value == current_choice else "", desc))
        return items
    return [SelectionItem(level, level, "current" if current == level else "", {
        "off": "关闭思考",
        "default": "使用模型默认设置",
    }.get(level, "")) for level in levels]


def build_resume_selection_items(store: SessionStore, sessions: list[Path]) -> list[SelectionItem]:
    items = []
    for idx, session_path in enumerate(sessions, start=1):
        meta = store.inspect(session_path)
        if "error" in meta:
            items.append(
                SelectionItem(
                    value=session_path,
                    label=f"{idx}. 无法读取会话",
                    meta="error",
                    detail=_strip_terminal_controls(meta["error"]),
                )
            )
            continue
        start = clip_line(_strip_terminal_controls(meta.get("start", "")), 58) or "[empty]"
        items.append(
            SelectionItem(
                value=session_path,
                label=f"{idx}. {meta.get('timestamp', '')}  {start}",
                meta=f"msgs={meta.get('messages', 0)} turns={meta.get('turn_count', 0)}",
                detail="",
            )
        )
    return items


def select_session(agent: AgentLoop, selected: Path, store: SessionStore = None, *, replay: bool = True):
    selected_store = SessionStore(str(selected), cwd=agent.executor.cwd)
    if not selected_store.exists():
        renderer.render_error("session 不存在")
        return
    archive = selected_store.path.parent.name == 'history'
    bound = store is not None and getattr(agent, "session_store", None) is store
    snapshot = selected_store.load(settle_intents=bound and not archive)
    desktop = snapshot.get("desktop")
    if desktop is not None:
        cwd = Path(agent.executor.cwd).resolve()
        if not isinstance(desktop, dict) or not desktop.get("cwd") or Path(desktop["cwd"]).resolve() != cwd:
            raise InvalidSessionError("请在桌面会话原来的工作区继续。")
        if (desktop.get("status") in ("running", "approval") or desktop.get("recovery")
                or (not archive and pending_intents(selected_store.path.with_suffix(".jsonl")))):
            raise InvalidSessionError("桌面会话有未结算的操作，请先在桌面核对结果。")
        # Copy agent state into the CLI's own storage. The desktop transcript,
        # input queue, recovery journal and change history stay with their owner.
        selected_store, snapshot = SessionStore(cwd=str(cwd)).fork_archive(snapshot)
    elif archive and store is not None:
        selected_store, snapshot = store.fork_archive(snapshot)
    if bound and (archive or desktop is not None):
        selected_store.save(snapshot, history=False)
    agent.load_snapshot(snapshot, output_dir=selected_store.output_dir if bound else None)
    if store is not None:
        store.adopt(selected_store)
    if desktop is not None:
        renderer.render_info("已从桌面会话分支接续，待发队列仍保留在桌面。")
    if replay:
        renderer.render_info("会话已恢复")
        render_session_transcript(agent.messages)
    else:
        if desktop is None or bound:
            renderer.console.print(Text(f"已恢复会话: {selected_store.path}", style="info"))


def resume_interactive(agent: AgentLoop, selected: Path, store: SessionStore):
    try:
        select_session(agent, selected, store)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        renderer.render_error(f"无法恢复会话，继续使用原会话。{exc}")


def switch_model(agent: AgentLoop, selection):
    provider = agent.config.provider
    active = provider_channel_label(provider)
    if isinstance(selection, ModelSelection):
        model = selection.model
        profile = find_provider_profile(provider, selection.provider_name)
        if profile is None and selection.provider_name != active:
            renderer.render_error(f"未知 provider: {selection.provider_name}")
            return
    else:
        model = str(selection or "").strip()
        profile = None
        # Profile and model IDs can both contain separators. Prefer the longest profile.
        for separator in reversed(list(re.finditer(r"[/:]", model))):
            profile = find_provider_profile(provider, model[:separator.start()].strip())
            if profile is not None:
                model = model[separator.end():].strip()
                break
    if not model:
        renderer.render_error("模型名不能为空")
        return
    if profile is not None and (profile.name != active or any(
            getattr(profile, key) != getattr(provider, key) for key in ("format", "base_url", "api_path", "api_key"))):
        apply_provider_profile(agent, profile, model)
    elif provider.model != model:
        # A model change on the live channel keeps invocation overrides and the client.
        current = find_provider_profile(provider, active)
        if current is not None:
            provider.thinking_budget = current.thinking_budget
            provider.thinking_mode = current.thinking_mode
            provider.reasoning_effort = current.reasoning_effort
        provider.model = model
    renderer.render_info(f"model switched to {provider_channel_label(provider)}/{model} · 思考 {thinking_label(provider)}")


def thinking_preset_value(name: str) -> int | None:
    lowered = name.strip().lower()
    for preset, value, _desc in THINKING_PRESETS:
        if lowered == preset:
            return value
    try:
        return int(lowered)
    except ValueError:
        return None


def set_thinking(agent: AgentLoop, value: str | int):
    provider = agent.config.provider
    kind = thinking_kind(provider)
    if kind == "anthropic":
        text = str(value).strip().lower() if not isinstance(value, int) else ""
        if text.startswith("adaptive"):
            effort = text[len("adaptive"):].lstrip(": ").strip() or provider.reasoning_effort
            try:
                effort = normalize_thinking_effort(effort)
            except ValueError as exc:
                renderer.render_error(str(exc))
                return
            provider.thinking_mode = "adaptive"
            provider.reasoning_effort = effort
        else:
            budget = value if isinstance(value, int) else thinking_preset_value(text)
            if budget is None:
                renderer.render_error("用法：/thinking off|light|medium|deep|max|预算数字|adaptive:low|medium|high|max")
                return
            try:
                validate_thinking_budget(provider, budget)
            except ValueError as exc:
                renderer.render_error(str(exc))
                return
            provider.thinking_budget = budget
            provider.thinking_mode = "enabled" if budget else "disabled"
    else:
        mode_off, *efforts = thinking_choices(provider)
        level = str(value).strip().lower()
        if level == mode_off:
            provider.thinking_mode = "disabled"
        elif level in efforts:
            provider.thinking_mode = "enabled"
            provider.reasoning_effort = level
        else:
            renderer.render_error("用法：/thinking " + "|".join((mode_off, *efforts)))
            return
    renderer.render_info(f"思考：{thinking_label(provider)}")


def handle_slash_command(cmd: str, agent: AgentLoop, store: SessionStore = None, autosave: bool = True) -> bool:
    """处理 slash command。返回 True = 继续循环，False = 退出。"""
    return _dispatch_slash(*slash_parts(cmd), agent, store, autosave)


def _dispatch_slash(command: str, arg: str, agent: AgentLoop, store: SessionStore | None, autosave: bool):
    arg = arg.strip()

    if command in ("/exit", "/quit", "/q"):
        return False

    elif command == "/help":
        renderer.console.print("\n[bold]Slash Commands:[/bold]")
        last_category = ""
        for spec in SLASH_COMMAND_SPECS:
            if spec.category != last_category:
                last_category = spec.category
                renderer.console.print(f"  [dim]{last_category}[/dim]")
            marker = " [dim]select[/dim]" if spec.selectable else ""
            renderer.console.print(f"    [cyan]{spec.name:12s}[/cyan] {spec.description}{marker}")
        renderer.console.print()

    elif command in ("/new", "/clear"):
        agent.reset_session()
        if store and command == "/new" and autosave:
            store.save(agent.to_snapshot())
            renderer.render_info(f"已开始新会话: {store.path}")
        else:
            renderer.render_info("对话已清空。")

    elif command == "/resume":
        if not store:
            renderer.render_error("未配置 session store")
        else:
            sessions = store.discover()
            selected = None
            if arg:
                if arg.isdigit():
                    index = int(arg) - 1
                    if 0 <= index < len(sessions):
                        selected = sessions[index]
                    else:
                        renderer.render_error(f"会话编号超出范围: {arg}")
                else:
                    candidate = Path(arg).expanduser()
                    if not candidate.is_absolute():
                        candidate = Path(agent.executor.cwd) / candidate
                    selected = candidate
            elif sessions:
                render_session_choices(store, sessions)
            else:
                renderer.render_error(f"没有找到 session：{store.path.parent}")

            if selected is not None:
                resume_interactive(agent, selected, store)

    elif command == "/usage":
        renderer.console.print(agent.usage.summary())

    elif command == "/savings":
        usage = agent.usage
        renderer.console.print("\n[bold]ThinkFlow Savings[/bold]")
        renderer.console.print(f"  工具执行数        {usage.total_commands}")
        renderer.console.print(f"  估算避免往返      {usage.estimated_saved_api_calls}")
        renderer.console.print(f"  估算避免输入token {usage.estimated_avoided_prompt_tokens:,}")
        renderer.console.print("[dim]一工具一往返估算基线；输入token按平均请求估算。[/dim]\n")

    elif command in ("/status", "/ctx"):
        render_status(agent, store)

    elif command == "/model":
        provider = agent.config.provider
        if arg:
            switch_model(agent, arg)
        else:
            renderer.console.print("\n[bold]Model[/bold]")
            renderer.console.print(f"  provider   {provider.format}")
            renderer.console.print(f"  channel    {provider_channel_label(provider)}")
            renderer.console.print(f"  model      {provider.model}")
            renderer.console.print(f"  base_url   {provider.base_url}")
            renderer.console.print(f"  max_tokens {provider.max_tokens}")
            if provider.available_models:
                renderer.console.print("  available")
                for item in build_model_selection_items(agent):
                    selection = item.value
                    mark = "*" if item.meta == "current" else " "
                    renderer.console.print(f"    {mark} {selection.model}  - {selection.provider_name}")
            renderer.console.print()

    elif command == "/models":
        render_models(agent, refresh=arg.strip().lower() in ("refresh", "--refresh", "-r"))

    elif command == "/thinking":
        if arg:
            set_thinking(agent, arg)
        else:
            provider = agent.config.provider
            renderer.render_info(f"思考：{thinking_label(provider)}")
            for item in build_thinking_selection_items(provider):
                mark = "*" if item.meta == "current" else " "
                renderer.console.print(f"  {mark} {item.label}  [dim]{item.detail}[/dim]")
            if thinking_kind(provider) == "anthropic":
                renderer.render_info("使用 /thinking 预算数字 设置自定 token 预算，或 /thinking adaptive:high 选择自适应思考强度")

    elif command == "/tools":
        renderer.console.print("\n[bold]Tools[/bold]")
        for schema in agent.tool_registry.schemas():
            name = schema["name"]
            flow = agent.tool_registry.flow(name)
            risk = agent.tool_registry.risk(name)
            kind = agent.tool_registry.kind(name)
            renderer.console.print(
                f"  [cyan]{name:14s}[/cyan] [dim]{kind:6s} {flow:8s} risk={risk:6s}[/dim] "
                f"{schema['description']}"
            )
        renderer.console.print()

    elif command == "/interfaces":
        render_interfaces(agent)

    elif command == "/skills":
        renderer.console.print()
        renderer.console.print(agent.skill_manager.render_list(query=arg))
        renderer.console.print()

    elif command in ("/security", "/sandbox"):
        if command == "/security" or not arg:
            render_sandbox_status(agent)
        elif normalize_security_profile(arg) in SANDBOX_OPTIONS:
            set_sandbox_profile(agent, arg)
            render_sandbox_status(agent)
        else:
            renderer.render_error(f"未知沙箱档位，请使用 {SANDBOX_USAGE}")

    elif command == "/pwd":
        renderer.render_info(agent.executor.cwd)

    elif command == "/compact":
        before = agent.message_stats()
        stats = agent.compact(force=True)
        if stats.changed:
            renderer.render_info(
                "上下文已压缩: "
                f"{stats.before_messages}->{stats.after_messages} messages, "
                f"{stats.before_chars:,}->{stats.after_chars:,} chars"
            )
        else:
            renderer.render_info(
                f"无需压缩: {before['messages']} messages, {before['chars']:,} chars"
            )

    elif command == "/verbose":
        agent.config.verbose = not agent.config.verbose
        state = "开启" if agent.config.verbose else "关闭"
        renderer.render_info(f"thinking 流显示已{state}")

    elif command == "/save":
        if not store:
            renderer.render_error("未配置 session store")
        else:
            store.save(agent.to_snapshot())
            renderer.render_info(f"会话已保存: {store.path}")

    elif command == "/stamps":
        renderer.render_info(f"当前起始戳记: {agent.context.start_stamp}")
        pending = [r for r in agent.context.records if r.injected == 0]
        renderer.render_info(f"未注入命令: {len(pending)}")

    elif command == "/cmds":
        if arg.split(maxsplit=1)[:1] == ["requests"]:
            renderer.render_request_index(agent.conversation, arg)
        else:
            renderer.render_tool_details(agent.context, arg)

    else:
        renderer.render_error(f"未知命令: {command}（输入 /help 查看可用命令）")

    return True


def build_slash_completer(agent: AgentLoop | None = None, store: SessionStore | None = None):
    """Create a prompt_toolkit completer for slash commands and known arguments."""
    from prompt_toolkit.completion import Completer, Completion

    class SlashCommandCompleter(Completer):
        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            stripped = text.lstrip()
            if not stripped.startswith("/"):
                return

            command, arg_prefix = slash_parts(stripped)
            if command != stripped.lower():
                arg_prefix = arg_prefix.lstrip()
                for name, description in SLASH_COMMANDS.items():
                    parent, separator, argument = name.partition(' ')
                    if separator and parent == command and argument.startswith(arg_prefix.lower()):
                        yield Completion(argument, start_position=-len(arg_prefix), display_meta=description)
                if command.lower() == "/sandbox":
                    for option in SANDBOX_OPTIONS:
                        if option.startswith(arg_prefix.lower()):
                            yield Completion(
                                option,
                                start_position=-len(arg_prefix),
                                display_meta="切换当前会话沙箱",
                            )
                elif command.lower() == "/thinking":
                    provider = agent.config.provider if agent is not None else ProviderConfig()
                    for item in build_thinking_selection_items(provider):
                        name = next((key for key, value, _ in THINKING_PRESETS if value == item.value),
                                    str(item.value))
                        if name.startswith(arg_prefix.lower()):
                            yield Completion(
                                name,
                                start_position=-len(arg_prefix),
                                display_meta=item.detail,
                            )
                elif command.lower() == "/model" and agent is not None:
                    for item in build_model_selection_items(agent):
                        model, profile_name = item.value.model, item.value.provider_name
                        completion_text = f"{profile_name}/{model}"
                        current = provider_channel_label(agent.config.provider)
                        if model.lower().startswith(arg_prefix.lower()) or completion_text.lower().startswith(arg_prefix.lower()):
                            yield Completion(
                                completion_text if "/" in arg_prefix or profile_name != current else model,
                                start_position=-len(arg_prefix),
                                display_meta=f"{profile_name} {item.meta}".strip(),
                            )
                elif command.lower() == "/queue":
                    for option in ("edit", "remove", "resume"):
                        if option.startswith(arg_prefix.lower()):
                            yield Completion(option, start_position=-len(arg_prefix))
                elif command.lower() == "/resume" and store is not None:
                    sessions = store.discover()
                    for idx, item in enumerate(build_resume_selection_items(store, sessions), start=1):
                        text_idx = str(idx)
                        if text_idx.startswith(arg_prefix):
                            yield Completion(
                                text_idx,
                                start_position=-len(arg_prefix),
                                display_meta=f"{item.label} {item.meta}",
                            )
                return

            prefix = stripped
            for command, desc in SLASH_COMMANDS.items():
                if command.startswith(prefix):
                    yield Completion(
                        command,
                        start_position=-len(prefix),
                        display_meta=desc,
                    )

    return SlashCommandCompleter()


# ===== 主逻辑 =====

def selector_open_style(selected: bool) -> str:
    if selected:
        return "<style bg='#123456' fg='#ffffff'>"
    return "<style fg='#9cdcfe'>"


def render_session_choices(store: SessionStore, sessions: list[Path]):
    renderer.console.print("\n[bold]Sessions[/bold]")
    for idx, session_path in enumerate(sessions, start=1):
        meta = store.inspect(session_path)
        if "error" in meta:
            renderer.console.print(f"  [cyan]{idx:2d}[/cyan] [fail]无法读取会话[/fail]",
                                   Text(_strip_terminal_controls(meta['error'])))
            continue
        start = clip_line(_strip_terminal_controls(meta.get("start", "")), 90) or "[empty]"
        renderer.console.print(
            f"  [cyan]{idx:2d}[/cyan] [tag]{meta.get('timestamp', '')}[/tag] "
            f"msgs={meta.get('messages', 0)} turns={meta.get('turn_count', 0)} "
            f"records={meta.get('records', 0)}"
        )
        renderer.console.print(Text(f"      {start}", style="dim"))
    renderer.console.print("[dim]使用 /resume 编号 恢复。[/dim]\n")


def render_session_transcript(messages: list[dict], max_messages: int = 24, max_chars: int = 900):
    if not messages:
        renderer.render_info("会话为空，没有可回放消息。")
        return
    total = len(messages)
    shown = messages[-max_messages:]
    hidden = total - len(shown)
    renderer.console.print("\n[bold]Restored Transcript[/bold]")
    if hidden > 0:
        renderer.console.print(f"[dim]前面 {hidden} 条较早消息已省略，可用 /status 查看完整上下文规模。[/dim]")
    for message in shown:
        if project_receipt_echo(message).get('_thinkflow_rejected'):
            renderer.console.print("[dim]  这次答复未通过交付核对，已保留实际操作回执。[/dim]")
            continue
        role = _strip_terminal_controls(str(message.get("role", "") or "message"))
        content = transcript_text(message.get("content", ""))
        if message.get("tool_calls"):
            names = []
            for call in message.get("tool_calls", []) or []:
                fn = (call.get("function") or {}).get("name") or call.get("name") or "tool"
                names.append(str(fn))
            content = "\n".join(filter(None, (content, "tool_call: " + ", ".join(names))))
        content = _strip_terminal_controls(content)
        if len(content) > max_chars:
            content = content[:max(0, max_chars - 1)] + "…"
        style = "cyan" if role == "user" else "green" if role == "assistant" else "yellow" if role == "tool" else "dim"
        renderer.console.print(Text.assemble((f"  {role}", style), f" {content}"), soft_wrap=True)
    renderer.console.print()


_TERMINAL_CONTROL_RE = re.compile(
    r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c|$)|"  # OSC
    r"(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c|$)|"  # Other control strings
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*(?:[@-~]|$)|"  # CSI
    r"\x1b[ -/]*[0-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)


def _strip_terminal_controls(text: str) -> str:
    return _TERMINAL_CONTROL_RE.sub("", text)


def render_status(agent: AgentLoop, store: SessionStore = None):
    """Render a compact status view without exposing secrets."""
    stats = agent.message_stats()
    security = agent.config.security
    compaction = agent.config.compaction
    renderer.console.print("\n[bold]ThinkFlow Status[/bold]")
    renderer.console.print(f"  provider   {agent.config.provider.format}")
    renderer.console.print(f"  channel    {provider_channel_label(agent.config.provider)}")
    renderer.console.print(f"  model      {agent.config.provider.model}")
    renderer.console.print(f"  思考       {thinking_label(agent.config.provider)}")
    renderer.console.print(f"  base_url   {agent.config.provider.base_url}")
    renderer.console.print(f"  cwd        {agent.executor.cwd}")
    if store:
        renderer.console.print(f"  session    {store.path}")
    renderer.console.print(f"  messages   {stats['messages']} ({stats['chars']:,} chars)")
    renderer.console.print(f"  compact    enabled={compaction.enabled} count={stats['compactions']}")
    renderer.console.print(f"  input est. last={stats['last_input_tokens_estimate']} trigger={compaction.max_input_tokens or 'off'} tokens")
    usage = agent.usage.totals()
    hit_ratio = usage["cache_hit_ratio"]
    coverage = usage["cache_coverage"]
    hit_text = "未知" if hit_ratio is None else (
        f"{hit_ratio:.1%}（{usage['cache_hit_tokens']:,}/{usage['cache_denominator_tokens']:,} tokens）"
    )
    coverage_text = "未知" if coverage is None else (
        f"{coverage:.1%}（{usage['cache_denominator_tokens']:,}/{usage['cache_input_tokens']:,} tokens）"
    )
    renderer.console.print(f"  缓存命中率 {hit_text}，纳入 {usage['cache_observed_turns']}/{usage['logical_turns']} 轮")
    renderer.console.print(f"  缓存明细占已知完整输入 {coverage_text}")
    renderer.console.print(f"  security   bash={security.bash_policy} approval={security.approval_mode} roots={security.allowed_roots}")
    renderer.console.print()


def render_interfaces(agent: AgentLoop):
    """Render interface status without exposing secrets."""
    web = agent.config.interfaces.web
    image = agent.config.interfaces.image_generation
    skills = agent.config.skills
    renderer.console.print("\n[bold]Interfaces[/bold]")
    renderer.console.print(
        f"  web        enabled={web.enabled} domains={web.allowed_domains} "
        f"private_hosts={web.allow_private_hosts}"
    )
    renderer.console.print(
        f"  image      enabled={image.enabled} provider={image.provider} "
        f"output_dir={image.output_dir}"
    )
    renderer.console.print(
        f"  skills     enabled={skills.enabled} count={len(agent.skill_manager.list_skills())}"
    )
    renderer.console.print(
        f"  custom     count={len(agent.config.interfaces.custom_tools)}"
    )
    for plugin in agent.plugins:
        renderer.console.print(f"  plugin     {plugin.name}  {plugin.directory}", markup=False)
    renderer.console.print()


def render_models(agent: AgentLoop, refresh: bool = False):
    """Render provider model list without exposing the API key."""
    provider = agent.config.provider
    renderer.console.print("\n[bold]Provider Models[/bold]")
    for profile in _model_profiles(provider):
        source = profile.model_source or "configured"
        error = ""
        is_active = profile.name == provider_channel_label(provider)
        if is_active and refresh and provider.format == "openai" and provider.api_key and provider.base_url:
            catalog = discover_openai_models(
                base_url=provider.base_url,
                api_key=provider.api_key,
                models_path=provider.model_discovery_path,
            )
            if catalog.models:
                provider.update_catalog(profile, catalog.models, catalog.source)
                source = catalog.source
            error = catalog.error

        models = _listed_models(profile, provider.model if is_active else None)
        active_mark = " *" if is_active else "  "
        renderer.console.print(f"{active_mark} provider   {profile.name}")
        renderer.console.print(f"    base_url   {profile.base_url}")
        renderer.console.print(f"    source     {source}")
        if error:
            renderer.console.print(f"    [warn]refresh error[/warn] {error}")
        if not models:
            renderer.console.print("    [warn]no models available[/warn]")
        else:
            for model in models:
                mark = "*" if is_active and model == provider.model else " "
                renderer.console.print(f"    {mark} {model}")
    renderer.console.print("[dim]Use /model <id> to switch the current session model.[/dim]\n")


def set_sandbox_profile(agent: AgentLoop, profile: str):
    """Update sandbox policy for the current session."""
    policy = agent.config.security.with_profile(profile, agent.executor.cwd)
    agent.config.security = policy
    agent.executor.security = policy
    agent.executor.allowed_paths = policy.normalized_roots(agent.executor.cwd)


def current_permission_mode(agent: AgentLoop) -> str:
    security = agent.config.security
    if security.read_only:
        return "read-only"
    if security.allowed_roots is None and security.bash_policy == "unrestricted":
        return "danger-full-access"
    if security.bash_policy == "off":
        return "locked"
    return "workspace-write"


def cycle_permission_mode(agent: AgentLoop) -> str:
    modes = PERMISSION_MODES
    current = current_permission_mode(agent)
    next_mode = modes[(modes.index(current) + 1) % len(modes)] if current in modes else "workspace-write"
    set_sandbox_profile(agent, next_mode)
    return next_mode


def render_sandbox_status(agent: AgentLoop):
    security = agent.config.security
    profile = current_permission_mode(agent)
    renderer.console.print("\n[bold]Permission[/bold]")
    renderer.console.print(f"  mode       {profile}")
    renderer.console.print(f"  roots      {security.allowed_roots}")
    if security.write_roots is not None:
        renderer.console.print(f"  write      {security.write_roots}", markup=False)
    renderer.console.print(f"  sensitive  {security.allow_sensitive_paths}")
    renderer.console.print(f"  bash       {security.bash_policy}")
    renderer.console.print(f"  approval   {security.approval_mode}")
    renderer.console.print(f"  read_only  {security.read_only}")
    renderer.console.print(f"  env        {security.env_passthrough}")
    renderer.console.print("[dim]Use /sandbox read-only|workspace-write|danger-full-access or Shift+Tab to switch.[/dim]\n")


def write_config_template(path: str):
    """Write a starter config without secrets."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    # Use the real runtime defaults, without inheriting user keys or pinning
    # the current directory and permission grants into a portable config.
    template = effective_config({"providers": {}})
    template["security"] = {key: template["security"][key] for key in
                            ("profile", "bash_timeout_seconds", "max_bash_output_chars")}
    with target.open("x", encoding="utf-8") as stream:
        json.dump(template, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def render_doctor(config: dict, cwd: str, store: SessionStore):
    """Print non-network diagnostics and return an exit code."""
    renderer.console.print("\n[bold]ThinkFlow Doctor[/bold]")
    checks = []
    checks.append(("api_key", bool(config.get("api_key")), "set" if config.get("api_key") else "missing"))
    checks.append(("base_url", bool(config.get("base_url")), config.get("base_url") or "missing"))
    checks.append(("api_path", True, config.get("api_path") or "auto"))
    checks.append(("model", bool(config.get("model")), config.get("model") or "missing"))
    checks.append(("cwd", os.path.isdir(cwd), os.path.abspath(cwd)))
    checks.append(("session", True, str(store.path)))
    checks.append(("bash_policy", True, SecurityPolicy.from_config(config, cwd).bash_policy))

    for name, ok, detail in checks:
        mark = "[ok]OK[/ok]" if ok else "[warn]WARN[/warn]"
        renderer.console.print(f"  {mark} {name:12s} {detail}")
    renderer.console.print("\n[dim]doctor 不调用模型，也不打印 API key。[/dim]\n")
    return 0

def _prompt_bindings(agent, controller=None):
    from prompt_toolkit.key_binding import KeyBindings

    keys = KeyBindings()

    @keys.add("s-tab")
    def _cycle_permission(event):
        if controller and controller.handle_command("/sandbox", ""):
            return
        next_mode = cycle_permission_mode(agent)
        event.app.invalidate()
        renderer.render_info(f"permission mode: {next_mode}")

    return keys


def _prompt_session(agent, store, key_bindings, **options):
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import InMemoryHistory
    from prompt_toolkit.styles import Style

    return PromptSession(
        history=InMemoryHistory(),
        completer=build_slash_completer(agent, store),
        complete_while_typing=True,
        style=Style.from_dict({"prompt": f"bold {renderer.PI_COLORS['blue']}",
                               "bottom-toolbar": "bg:#0b2239 #9cdcfe", "prompt-status": "bg:#0b2239 #9cdcfe"}),
        prompt_continuation="  ",
        key_bindings=key_bindings,
        **options,
    )


async def interactive_loop(agent: AgentLoop, store: SessionStore = None, autosave: bool = True):
    """Traditional blocking input for --legacy-ui."""
    from prompt_toolkit.formatted_text import HTML

    renderer.render_banner(agent.config.provider.model, legacy=True)

    def bottom_toolbar():
        stats = agent.message_stats()
        provider = agent.config.provider
        ctx = f"{stats['chars']:,} chars / {stats['messages']} msgs"
        totals = agent.usage.totals()
        calls = str(totals["api_calls"]) + ("（旧轮未计量）" if totals["legacy_turns"] else "")
        cache = totals['cached_tokens']
        perm = current_permission_mode(agent)
        return HTML(
            "<style bg='#0b2239' fg='#9cdcfe'> "
            f"<b>ThinkFlow</b> · {html.escape(provider.model)} "
            f"<style fg='#8a8a8a'>│</style> ctx {ctx} "
            f"<style fg='#8a8a8a'>│</style> HTTP {calls} "
            f"<style fg='#8a8a8a'>│</style> cache {cache:,} "
            f"<style fg='#8a8a8a'>│</style> perm <style fg='#569cd6'><b>{perm}</b></style> "
            f"<style fg='#8a8a8a'>│</style> Shift+Tab "
            f"<style fg='#8a8a8a'>│</style> /help "
            "</style>"
        )

    session = _prompt_session(agent, store, _prompt_bindings(agent), bottom_toolbar=bottom_toolbar)

    while True:
        try:
            # prompt_toolkit 处理输入（支持多行、历史、无显示 bug）
            renderer.console.print()
            user_input = await asyncio.to_thread(
                session.prompt,
                [('class:prompt', '▌ ')],
            )
            if not user_input.strip():
                continue

            # Slash commands
            if user_input.strip().startswith("/"):
                should_continue = handle_slash_command(user_input, agent, store, autosave)
                if not should_continue:
                    break
                continue

            # 正常对话
            await agent.run(user_input)
            try:
                save_unbound_session(agent, store, autosave)
            except OSError as exc:
                renderer.render_error(f"会话保存失败：{exc}")
        except (EOFError, KeyboardInterrupt):
            renderer.console.print("\n[dim]ThinkFlow 已退出。[/dim]")
            break


async def interactive_loop_v2(agent: AgentLoop, store: SessionStore = None, autosave: bool = True):
    """Interactive loop that keeps an editable prompt visible while work runs."""
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.patch_stdout import patch_stdout
    from prompt_toolkit.utils import get_cwidth

    renderer.render_banner(agent.config.provider.model)

    controller = InteractiveController(agent, store, autosave, lambda: session.app.invalidate())

    @dataclass
    class InlineSelector:
        title: str = ""
        hint: str = ""
        items: list[SelectionItem] = None
        index: int = 0

        @property
        def active(self) -> bool:
            return bool(self.items)

        def clear(self):
            self.title = ""
            self.hint = ""
            self.items = None
            self.index = 0

        def move(self, delta: int):
            if not self.items:
                return
            self.index = (self.index + delta) % len(self.items)

        def selected(self) -> SelectionItem | None:
            if not self.items:
                return None
            return self.items[self.index]

    selector = InlineSelector()

    def prompt_message():
        size = session.app.output.get_size()
        width = size.columns
        status = controller.status_line(width, current_permission_mode(agent))
        selector_html = ""
        if selector.active:
            items = selector.items or []
            window = max(1, min(12, size.rows - 8, len(items)))
            half = window // 2
            start = max(0, selector.index - half)
            end = min(len(items), start + window)
            start = max(0, end - window)
            title = clip_line(f"{selector.title}  {selector.hint}", width - 1)
            rows = [f"<style fg='#c5c5c5'><b>{html.escape(title)}</b></style>"]
            for item_index in range(start, end):
                item = items[item_index]
                selected = item_index == selector.index
                marker = ">" if selected else " "
                meta = clip_line("当前" if item.meta == "current" else item.meta, min(28, width // 3))
                suffix = f"  {meta}" if meta else ""
                label = clip_line(item.label, width - 5 - get_cwidth(suffix))
                rows.append(f"{selector_open_style(selected)} {marker} {html.escape(label + suffix)} </style>")
                if selected and item.detail:
                    detail = clip_line(item.detail, width - 5)
                    rows.append(f"<style fg='#8a8a8a'>    {html.escape(detail)}</style>")
            move = " 方向键选择" if len(items) > 1 else ""
            controls = clip_line(f"{selector.index+1}/{len(items)}  Enter 确认  Esc 取消{move}", width - 1)
            rows.append(f"<style fg='#8a8a8a'>{controls}</style>")
            selector_html = "\n" + "\n".join(rows)
        return HTML(
            f"{html.escape(renderer.stream_preview(width))}\n"
            "<style bg='#0b2239' fg='#9cdcfe'> "
            f"{html.escape(status)}"
            "</style>"
            f"{selector_html}\n"
            "<style fg='#569cd6'><b>❯ </b></style>"
        )

    key_bindings = _prompt_bindings(agent, controller)
    selector_active = Condition(lambda: selector.active)
    selector_inactive = Condition(lambda: not selector.active)
    add_input_bindings(key_bindings, selector_inactive)

    @key_bindings.add("up", filter=selector_active, eager=True)
    @key_bindings.add("left", filter=selector_active, eager=True)
    def _selector_previous(event):
        selector.move(-1)
        event.app.invalidate()

    @key_bindings.add("down", filter=selector_active, eager=True)
    @key_bindings.add("right", filter=selector_active, eager=True)
    def _selector_next(event):
        selector.move(1)
        event.app.invalidate()

    @key_bindings.add("c-m", filter=selector_active, eager=True)
    def _selector_accept(event):
        item = selector.selected()
        selector.clear()
        event.app.exit(result=item.value if item else None)

    @key_bindings.add("escape", filter=selector_active, eager=True)
    @key_bindings.add("c-c", filter=selector_active, eager=True)
    def _selector_cancel(event):
        selector.clear()
        event.app.exit(result=None)

    @key_bindings.add("escape", filter=selector_inactive)
    def _cancel_running(event):
        if event.current_buffer.complete_state is not None:
            event.current_buffer.cancel_completion()
        else:
            controller.cancel()

    @key_bindings.add("c-c", filter=selector_inactive)
    def _interrupt_or_exit(event):
        if not controller.cancel():
            event.app.exit(exception=KeyboardInterrupt())

    session = _prompt_session(agent, store, key_bindings, refresh_interval=0.25, multiline=True, erase_when_done=True)

    async def choose_inline(title: str, hint: str, items: list[SelectionItem], default_value=None):
        if not items:
            return None
        selector.title = title
        selector.hint = hint
        selector.items = items
        selector.index = 0
        if default_value is not None:
            for index, item in enumerate(items):
                if item.value == default_value:
                    selector.index = index
                    break
        result = await session.prompt_async(prompt_message, default="")
        selector.clear()
        return result

    async def choose_resume_session() -> bool:
        if not store:
            renderer.render_error("未配置 session store")
            return True
        sessions = store.discover()
        if not sessions:
            renderer.render_error(f"没有找到 session：{store.path.parent}")
            return True
        items = build_resume_selection_items(store, sessions)
        selected = await choose_inline(
            "恢复会话",
            "选择历史会话，Enter 恢复，Esc 取消。",
            items,
            default_value=items[0].value,
        )
        if selected:
            resume_interactive(agent, Path(selected), store)
        return True

    async def choose_model() -> bool:
        provider = agent.config.provider
        items = build_model_selection_items(agent)
        if not items:
            handle_slash_command("/model", agent, store)
            return True
        selected = await choose_inline(
            "选择模型",
            f"{provider_channel_label(provider)} 渠道模型，Enter 切换，Esc 取消。",
            items,
            default_value=ModelSelection(provider_channel_label(provider), provider.model),
        )
        if selected:
            switch_model(agent, selected)
        return True

    async def choose_thinking() -> bool:
        provider = agent.config.provider
        current = thinking_setting(provider)
        if thinking_kind(provider) == "anthropic" and provider.thinking_mode == "adaptive":
            current = f"adaptive:{current}"
        items = build_thinking_selection_items(provider)
        selected = await choose_inline(
            "选择思考强度",
            f"当前 {thinking_label(provider)}。Enter 应用，Esc 取消。",
            items,
            default_value=current,
        )
        if selected is not None:
            set_thinking(agent, selected)
        return True

    selectors = {"/resume": choose_resume_session, "/model": choose_model, "/thinking": choose_thinking}

    with patch_stdout(raw=True), renderer.prompt_stream_preview():
        try:
            while True:
                user_input = await session.prompt_async(prompt_message)
                if not user_input.strip():
                    continue
                if user_input.lstrip().startswith("/"):
                    command, arg = slash_parts(user_input)
                    if controller.handle_command(command, arg):
                        continue
                    if command in selectors and not arg.strip():
                        await selectors[command]()
                    elif not _dispatch_slash(command, arg, agent, store, autosave):
                        break
                else:
                    controller.submit(user_input)
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            await controller.close()


async def single_run(agent: AgentLoop, prompt: str, store: SessionStore = None, autosave: bool = True):
    try:
        await agent.run(prompt)
    finally:
        save_unbound_session(agent, store, autosave)
    if agent.stopped_reason == "cancelled":
        return 130
    if agent.stopped_reason == "awaiting_input":
        print("等待用户输入（awaiting_input）", file=sys.stderr)
        return 3
    if agent.stopped_reason != "completed" or agent.last_error:
        print(agent.last_error or f"Run stopped: {agent.stopped_reason}", file=sys.stderr)
        return 1
    return 0


def init_home_layout():
    home = thinkflow_home()
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    (home / "skills").mkdir(parents=True, exist_ok=True)
    agents = home / "AGENTS.md"
    if not agents.exists():
        agents.write_text(
            "# ThinkFlow Global Context\n\n"
            "Put stable personal or team instructions here. This file is injected before workspace AGENTS.md.\n",
            encoding="utf-8",
        )
    renderer.render_info(f"ThinkFlow home initialized: {home}")
    renderer.render_info(f"Global context: {agents}")


def _resolve_cli_settings(args):
    """Resolve the selected profile first. Explicit --set values have final precedence."""
    overrides = {"api_key": args.api_key} if args.api_key else {}
    if args.provider_profile is not None:
        overrides["active_provider"] = args.provider_profile
    for assignment in args.setting_overrides:
        key, separator, value = assignment.partition("=")
        if not separator:
            raise ValueError("--set requires KEY=VALUE")
        set_setting(overrides, key, parse_setting_value(value))

    settings = load_configuration(args.cwd or os.getcwd(), config_path=args.config)
    config, _ = settings.resolve(overrides)
    security = config.get("security")
    if security is not None and not isinstance(security, dict):
        raise ValueError("security must be a configuration object or null")
    profile = (overrides.get("security") or {}).get("profile") or ("open" if args.trust_workspace else args.sandbox)
    if profile:
        config["security"] = select_security_profile(config.get("security") or {}, profile)

    # Only supplied switches replace a value. In particular, zero and False
    # are meaningful budgets and choices.
    flags = {}
    for name in ("base_url", "api_path", "model", "provider", "use_builtin_system_prompt", "verbose"):
        if value := getattr(args, name):
            flags[name] = value
    for name in ("thinking_budget", "max_tokens", "max_read_chars", "max_retries", "max_auto_continues",
                 "delivery_verify", "auto_verify_runnable_artifacts"):
        if (value := getattr(args, name)) is not None:
            flags[name] = value
    if args.thinking_budget is not None:
        # An explicit CLI budget selects the matching Anthropic mode; --set can
        # still override thinking_mode because overrides are merged last.
        flags["thinking_mode"] = "enabled" if args.thinking_budget > 0 else "disabled"
    if args.native_tool:
        flags.update(native_tools=args.native_tool, enable_native_tools=True)
    for key, value in (
        ("enable_native_tools", args.native_tools_enabled),
        ("disabled_native_tools", args.disable_native_tool),
        ("stream_options_include_usage", args.stream_usage or None),
        ("disable_system_prompt", args.no_system_prompt or None),
        ("security.bash_policy", args.bash_policy),
        ("security.allow_sensitive_paths", args.allow_sensitive_paths or None),
        ("compaction.enabled", False if args.no_auto_compact else None),
        ("compaction.max_messages", args.compact_max_messages),
        ("compaction.max_chars", args.compact_max_chars),
        ("compaction.keep_recent_messages", args.compact_keep_recent),
        ("compaction.max_summary_chars", args.compact_summary_chars),
        ("tool_protocol.allow_legacy_tags", args.allow_legacy_tags or None),
        ("interfaces.web.enabled", False if args.no_web else None),
        ("interfaces.web.allowed_domains", args.web_allow_domain),
        ("interfaces.web.allow_private_hosts", args.allow_private_web or None),
        ("context.enabled", False if args.no_context else None),
    ):
        if value is not None:
            set_setting(flags, key, value)
    if args.allow_outside_cwd:
        set_setting(flags, "security.allowed_roots", None)
    if args.skill_root:
        skills = (config.get("interfaces") or {}).get("skills") or {}
        set_setting(flags, "interfaces.skills.roots", string_list(skills.get("roots")) + args.skill_root)
    if args.context_file:
        files = string_list((config.get("context") or {}).get("files"))
        set_setting(flags, "context.files", files + args.context_file)
    config = merge_settings(merge_settings(config, flags), overrides)
    selected = config.get("active_provider")
    if overrides:
        config = merge_settings(config, merge_provider_layer(overrides, selected))
    explicit_mode, mode = explicit_thinking_mode(merge_settings(flags, overrides), selected)
    if explicit_mode:
        if mode == "disabled":
            config["thinking_budget"] = 0
    else:
        config = migrate_legacy_thinking_settings(config)
    validate_runtime_settings(config)
    return config


def main():
    from . import __version__

    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    if sys.argv[1:2] == ['config']:
        from .config_cli import main as config_main
        raise SystemExit(config_main(sys.argv[2:]))

    parser = argparse.ArgumentParser(
        prog="thinkflow",
        description="续想 ThinkFlow — 流式执行 Agent",
        epilog='配置管理：thinkflow config show|get|set|unset|path；详见 thinkflow config --help。',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version",
                        version=f"续想 ThinkFlow {__version__}",
                        help="显示版本号并退出")

    parser.add_argument("--config", default=None,
                        help="JSON 配置文件路径")
    parser.add_argument('--set', dest='setting_overrides', action='append', default=[], metavar='KEY=VALUE',
                        help='本次运行覆盖任意配置，例如 --set compaction.enabled=false；可重复')
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-path", default=None,
                        help="覆盖 API 路径；OpenAI 默认自动使用 /v1/chat/completions 或 /chat/completions")
    parser.add_argument("--model", default=None)
    parser.add_argument("--provider", default=None,
                        choices=["anthropic", "openai"])
    parser.add_argument("--provider-profile", default=None,
                        help="Select a named profile from config providers")
    parser.add_argument("--list-models", action="store_true",
                        help="List configured/discovered provider models and exit")
    parser.add_argument("--thinking-budget", type=int, default=None,
                        help="provider-specific thinking budget；默认 0，不发送特殊 thinking 字段")
    parser.add_argument("--max-tokens", type=int, default=None,
                        help="输出 token 上限；OpenAI 默认不设置，0 表示不设置；Anthropic 必须指定正整数")
    parser.add_argument("--stream-usage", action="store_true",
                        help="OpenAI-compatible 请求中发送 stream_options.include_usage")
    parser.add_argument("--native-tools", action=argparse.BooleanOptionalAction, default=None,
                        dest="native_tools_enabled", help="启用原生工具兼容接口；默认使用续想流式协议")
    parser.add_argument("--native-tool", action="append", default=None,
                        help="只向 provider 暴露指定原生工具；可重复")
    parser.add_argument("--disable-native-tool", action="append", default=None,
                        help="隐藏指定原生工具；可重复")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--system-prompt", default=None,
                        help="从文件替换推荐工程指引；框架工具协议仍自动注入")
    parser.add_argument("--use-built-in-system-prompt", dest="use_builtin_system_prompt", action="store_true",
                        help="未指定自定义提示时使用推荐工程指引（默认）")
    parser.add_argument("--no-system-prompt", action="store_true",
                        help="关闭工程/自定义指引；工具协议与独立工作区规则保留")
    parser.add_argument("--print-system-prompt", action="store_true",
                        help="打印框架协议、工程指引与工作区规则合成后的实际提示词")
    parser.add_argument("--prompt", default=None)
    parser.add_argument("--prompt-file", default=None,
                        help="Read a single-run prompt from a UTF-8 text file")
    parser.add_argument("--tui", action="store_true",
                        help="启用实验性的全屏 TUI；默认使用稳定终端交互")
    parser.add_argument("--legacy-ui", action="store_true",
                        help="使用旧式等待交互；不支持运行中继续输入")
    parser.add_argument("--cwd", default=None)
    parser.add_argument("--max-read-chars", type=int, default=None,
                        help="read 工具单次返回的最大字符数")
    parser.add_argument("--max-retries", type=int, default=None,
                        help="API 临时错误最大重试次数")
    parser.add_argument("--max-auto-continues", type=int, default=None,
                        help="单次任务内处理截断、推进计划和补齐交付的自动续写总上限")
    parser.add_argument("--delivery-verify", action=argparse.BooleanOptionalAction,
                        help="额外构建有 build 脚本的受影响 npm 包，缺少依赖目录时先运行 npm install")
    parser.add_argument("--auto-verify-runnable-artifacts", action=argparse.BooleanOptionalAction,
                        help="额外要求本次写入的可运行脚本有对应版本的执行回执")
    parser.add_argument("--bash-policy", choices=BASH_POLICIES, help="bash 安全策略")
    parser.add_argument("--sandbox", default=None, choices=SANDBOX_OPTIONS, help="切换沙箱权限")
    parser.add_argument("--trust-workspace", action="store_true",
                        help="信任当前工作区：允许 cwd 外路径、解除 bash 限制、透传全部环境变量")
    parser.add_argument("--allow-outside-cwd", action="store_true",
                        help="允许文件工具访问 cwd 外路径")
    parser.add_argument("--allow-sensitive-paths", action="store_true",
                        help="允许 read 读取 .env/密钥类文件")
    parser.add_argument("--session", default=None,
                        help="会话快照路径，默认 .thinkflow/session.json")
    parser.add_argument("--resume", action="store_true",
                        help="从 session 快照恢复")
    parser.add_argument("--no-autosave", action="store_true",
                        help="关闭每轮自动保存")
    parser.add_argument("--doctor", action="store_true",
                        help="检查配置和运行环境，不调用模型")
    parser.add_argument("--init-config", nargs="?", const="config.json", default=None,
                        help="写出 starter config（默认 config.json），不覆盖已有文件")
    parser.add_argument("--no-auto-compact", action="store_true",
                        help="关闭自动上下文压缩")
    parser.add_argument("--compact-max-messages", type=int, default=None,
                        help="触发压缩的最大 messages 数")
    parser.add_argument("--compact-max-chars", type=int, default=None,
                        help="触发压缩的最大历史字符估算")
    parser.add_argument("--compact-keep-recent", type=int, default=None,
                        help="压缩时保留的最新 messages 数")
    parser.add_argument("--compact-summary-chars", type=int, default=None,
                        help="压缩摘要最大字符数")
    parser.add_argument("--allow-legacy-tags", action="store_true",
                        help="兼容旧协议 <write>/<bash> 标签；默认只执行 <tf-write>/<tf-bash>")
    parser.add_argument("--no-web", action="store_true",
                        help="关闭 web_search/fetch_url 接口")
    parser.add_argument("--web-allow-domain", action="append", default=None,
                        help="本次仅允许列出的网页域名，替换配置中的列表。可重复指定，* 表示不限公网域名")
    parser.add_argument("--allow-private-web", action="store_true",
                        help="允许 fetch_url 访问 localhost/内网地址")
    parser.add_argument("--skill-root", action="append", default=None,
                        help="追加 skill 搜索根目录；可重复")
    parser.add_argument("--no-context", action="store_true",
                        help="disable global/workspace context injection")
    parser.add_argument("--context-file", action="append", default=None,
                        help="add an extra context file; repeatable")
    parser.add_argument("--init-home", action="store_true",
                        help="initialize ~/.thinkflow home, AGENTS.md, skills and sessions")

    args = parser.parse_args()

    if args.init_config:
        try:
            write_config_template(args.init_config)
        except FileExistsError:
            renderer.render_error(f"配置文件已存在: {os.path.abspath(args.init_config)}")
            sys.exit(1)
        renderer.render_info(f"已写出配置模板: {os.path.abspath(args.init_config)}")
        return

    if args.init_home:
        init_home_layout()
        return

    try:
        config = _resolve_cli_settings(args)
        cwd = args.cwd or config.get("cwd") or os.getcwd()
        store = SessionStore(args.session, cwd=cwd)
        if args.doctor:
            sys.exit(render_doctor(config, cwd, store))
    except (OSError, ValueError) as error:
        renderer.render_error(f"配置错误: {error}")
        raise SystemExit(1) from None

    if args.list_models:
        catalog = provider_catalog(config, config.get("active_provider"))
        config = resolve_auto_model(config, catalog=catalog)
        renderer.console.print("\n[bold]Provider Models[/bold]")
        renderer.console.print(f"  provider   {catalog.provider_name}")
        renderer.console.print(f"  base_url   {catalog.base_url}")
        renderer.console.print(f"  source     {catalog.source}")
        if catalog.error:
            renderer.console.print(f"  [warn]error[/warn] {catalog.error}")
        if not catalog.models:
            renderer.console.print("  [warn]no models available[/warn]")
        else:
            for model in catalog.models:
                mark = "*" if model == config.get("model") else " "
                renderer.console.print(f"  {mark} {model}")
        renderer.console.print()
        return

    config = resolve_auto_model(config)
    system_prompt = resolve_system_prompt(
        config,
        system_prompt_path=args.system_prompt,
        use_builtin=args.use_builtin_system_prompt,
        disable_system_prompt=args.no_system_prompt,
        cwd=cwd,
    )

    missing = [
        name for name in ("api_key", "base_url", "model")
        if not config.get(name)
    ]
    if missing and not args.print_system_prompt:
        renderer.render_error(
            "缺少模型配置: "
            + ", ".join(missing)
            + "。请通过配置文件、命令行参数或 THINKFLOW_* 环境变量提供。"
        )
        sys.exit(1)

    autosave = not args.no_autosave
    try:
        agent = create_agent(config, system_prompt, cwd=cwd,
                             session_store=store if autosave and not args.print_system_prompt else None)
    except ValueError as error:
        renderer.render_error(f'配置错误: {error}')
        raise SystemExit(1) from None

    if args.print_system_prompt:
        try:
            print(agent.build_system_prompt())
        finally:
            asyncio.run(agent.close())
        return

    if args.resume:
        if store.exists():
            try:
                select_session(agent, store.path, store, replay=False)
            except (OSError, ValueError, TypeError, KeyError) as error:
                renderer.render_error(f"无法恢复会话。{error}")
                asyncio.run(agent.close())
                raise SystemExit(1) from None
        else:
            renderer.render_info(f"未找到会话快照，将从新会话开始: {store.path}")

    async def main_async():
        try:
            if args.prompt_file:
                with open(args.prompt_file, "r", encoding="utf-8-sig") as f:
                    return await single_run(agent, f.read(), store=store, autosave=autosave)
            elif args.prompt:
                return await single_run(agent, args.prompt, store=store, autosave=autosave)
            elif args.tui:
                from .tui import run_tui
                await run_tui(
                    agent,
                    store=store,
                    autosave=autosave,
                    handle_slash=handle_slash_command,
                    current_permission_mode=current_permission_mode,
                    completer=build_slash_completer(agent, store),
                )
            elif args.legacy_ui:
                await interactive_loop(agent, store=store, autosave=autosave)
            else:
                await interactive_loop_v2(agent, store=store, autosave=autosave)
        finally:
            await agent.close()

    try:
        exit_code = asyncio.run(main_async())
    except (StaleSessionError, InvalidSessionError) as exc:
        renderer.render_error(str(exc))
        exit_code = 1
    except KeyboardInterrupt:
        exit_code = 130
    if exit_code:
        raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
