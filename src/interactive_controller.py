"""Submission and run lifecycle shared by the interactive terminal views."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import time

from . import renderer
from .agent_loop import AgentLoop
from .provider import thinking_label
from .session import SessionStore


IDLE_COMMANDS = frozenset({
    "/clear", "/compact", "/model", "/new", "/resume", "/save", "/sandbox",
    "/thinking", "/verbose",
})
SESSION_COMMANDS = frozenset({"/clear", "/new", "/resume"})


def clip_line(text: str, width: int) -> str:
    """Keep a prompt or menu label on one physical terminal line."""
    from prompt_toolkit.utils import get_cwidth

    text = " ".join(str(text or "").replace("\t", " ").splitlines()).strip()
    if width < 1:
        return ""
    used = end = 0
    for index, char in enumerate(text):
        used += get_cwidth(char)
        if used > width:
            return text[:end] + "…"
        if used < width:
            end = index + 1
    return text


def save_unbound_session(agent: AgentLoop, store: SessionStore | None, autosave: bool):
    """A bound store journals events already. Standalone CLI hosts still need one snapshot."""
    if autosave and store is not None and getattr(agent, "session_store", None) is not store:
        store.save(agent.to_snapshot())


@dataclass
class PendingMessage:
    text: str
    steer: bool = False


class InteractiveController:
    def __init__(self, agent: AgentLoop, store: SessionStore | None, autosave: bool,
                 invalidate: Callable[[], None]):
        self.agent = agent
        self.store = store
        self.autosave = autosave
        self.invalidate = invalidate
        self.pending: deque[PendingMessage] = deque()
        self.paused = False
        self._closing = False
        self._runner: asyncio.Task | None = None
        self._active: asyncio.Task | None = None
        self._started_at = 0.0

    @property
    def running(self) -> bool:
        return self._runner is not None

    def status(self) -> str:
        if self.running and self.paused:
            status = "正在停止"
        elif self.running:
            tool = self.agent.current_text_tool_activity()
            activity = f"流式工具：{tool}" if tool else "运行中"
            elapsed = int(time.monotonic() - self._started_at)
            status = f"Esc 停止 · {activity} {elapsed}s"
        elif self.agent.stopped_reason == "awaiting_input":
            status = "等待您回复"
        else:
            status = "就绪"
        if self.pending:
            queue = "队列暂停" if self.paused else "待发送"
            status += f" · {queue} {len(self.pending)} · /queue"
        return status

    def status_line(self, columns: int, permission: str) -> str:
        stats = self.agent.message_stats()
        totals = self.agent.usage.totals()
        calls = str(totals["api_calls"]) + ("（旧轮未计量）" if totals["legacy_turns"] else "")
        provider = self.agent.config.provider
        segments = [self.status(), f"思考 {thinking_label(provider)}", provider.model, f"权限 {permission}", "/help",
                    f"上下文 {stats['chars']:,} 字符 / {stats['messages']} 条",
                    f"HTTP {calls}", f"缓存 {totals['cached_tokens']:,}"]
        return clip_line(" | ".join(segments), columns - 1)

    def submit(self, text: str, *, steer: bool = False) -> None:
        steer = steer and not self.paused and self._active is not None and not self._active.done()
        if self.paused and not self.running and self.agent.stopped_reason == "awaiting_input":
            self.pending.appendleft(PendingMessage(text, False))
            self.paused = False
        else:
            self.pending.append(PendingMessage(text, steer))
        if self.running or self.paused:
            if self.paused:
                status = "队列已暂停，/queue resume 继续"
            elif steer:
                status = "已排队补充当前任务，将在本批次结束后发送"
            else:
                status = "已加入待发队列"
            renderer.render_info(f"{status}（{len(self.pending)} 条）")
        self._start()
        self.invalidate()

    def _start(self) -> None:
        if self.pending and not (self.running or self.paused or self._closing):
            self._started_at = time.monotonic()
            self._runner = asyncio.create_task(self._run_queue())

    async def _run(self, text: str) -> None:
        previous_source = self.agent.steering_source
        self.agent.steering_source = self._take_steering
        try:
            with renderer.compact_tool_output():
                await self.agent.run(text)
        finally:
            self.agent.steering_source = previous_source

    async def _take_steering(self) -> list[dict[str, str]]:
        messages = []
        if self.paused:
            return messages
        for item in self.pending:
            if item.steer:
                renderer.render_user_message(item.text)
                messages.append({"prompt": item.text, "user_request": item.text})
        if messages:
            self.pending = deque(item for item in self.pending if not item.steer)
            self.invalidate()
        return messages

    async def _run_queue(self) -> None:
        try:
            while self.pending and not (self.paused or self._closing):
                text = self.pending.popleft().text
                self._started_at = time.monotonic()
                renderer.render_user_message(text)
                self._active = asyncio.create_task(self._run(text))
                self.invalidate()
                try:
                    await self._active
                    self.paused |= (self.agent.stopped_reason != "completed"
                                    or bool(self.agent.last_error))
                except asyncio.CancelledError:
                    self.paused = True
                    renderer.reset_transient_ui()
                    renderer.render_info("已停止当前任务")
                except Exception as exc:
                    self.paused = True
                    renderer.reset_transient_ui()
                    renderer.render_error(f"运行失败：{exc}")
                finally:
                    self._active = None
                    for item in self.pending:
                        item.steer = False
                    self.agent.clear_text_tool_activity()
                    try:
                        save_unbound_session(self.agent, self.store, self.autosave)
                    except OSError as exc:
                        self.paused = True
                        renderer.render_error(f"会话保存失败：{exc}")
        finally:
            self._runner = None
            if not self.pending:
                self.paused = False
            self.invalidate()

    def cancel(self) -> bool:
        if not self.running:
            return False
        if not self.paused:
            self.paused = True
            if self._active is not None and not self._active.done():
                self._active.cancel()
            self.invalidate()
        return True

    async def close(self) -> None:
        self._closing = True
        runner = self._runner
        if runner is not None:
            self.cancel()
            await runner

    def handle_command(self, command: str, arg: str) -> bool:
        if command in ("/btw", "/steer"):
            if arg.strip():
                self.submit(arg, steer=True)
            else:
                renderer.render_error(f"用法：{command} 补充内容")
        elif command == "/cancel":
            if not self.cancel():
                renderer.render_info("当前没有正在运行的任务")
        elif command == "/queue":
            self._queue_command(arg)
        elif self.running and (command in IDLE_COMMANDS or
                               command == "/models" and arg.strip().lower() in {"refresh", "--refresh", "-r"}):
            renderer.render_info("当前任务正在运行，请等任务结束或按 Esc 停止后再操作")
        elif self.pending and command in SESSION_COMMANDS:
            renderer.render_info("当前会话有待发消息，请先用 /queue 处理")
        else:
            return False
        return True

    def _queue_command(self, arg: str) -> None:
        action, arguments = slash_parts(arg)
        if not action:
            if not self.pending:
                renderer.render_info("没有待发消息")
                return
            renderer.render_info("队列已暂停" if self.paused else "待发队列")
            for index, item in enumerate(self.pending, 1):
                preview = " ".join(item.text.split())
                if len(preview) > 100:
                    preview = preview[:99] + "…"
                label = "（补充当前任务）" if item.steer else ""
                renderer.console.print(f"  {index}. {preview}{label}", markup=False, highlight=False)
            renderer.render_info("/queue edit 编号 新文本 · /queue remove 编号 · /queue resume")
        elif action == "resume" and not arguments.strip():
            if self.running or not self.pending:
                renderer.render_info("当前任务仍在结束中" if self.running else "没有待发消息")
                return
            self.paused = False
            self._start()
        elif action in ("edit", "remove"):
            index_text, replacement = slash_parts(arguments)
            if not index_text or (action == "edit") != bool(replacement.strip()):
                usage = "edit 编号 新文本" if action == "edit" else "remove 编号"
                renderer.render_error(f"用法：/queue {usage}")
                return
            try:
                index = int(index_text)
            except ValueError:
                renderer.render_error("待发消息编号必须为整数")
                return
            if not 1 <= index <= len(self.pending):
                renderer.render_error("没有这个编号的待发消息")
                return
            if action == "edit":
                self.pending[index - 1].text = replacement
                renderer.render_info("已修改待发消息")
            else:
                del self.pending[index - 1]
                if not self.pending and not self.running:
                    self.paused = False
                renderer.render_info("已移除待发消息")
        else:
            renderer.render_error("用法：/queue [resume|edit 编号 新文本|remove 编号]")
        self.invalidate()


def slash_parts(text: str) -> tuple[str, str]:
    """Recognize a command at the start, retaining its argument's line breaks."""
    text = text.lstrip()
    for index, char in enumerate(text):
        if char.isspace():
            return text[:index].lower(), text[index + 1:]
    return text.lower(), ""


def add_input_bindings(bindings, active):
    @bindings.add("c-m", filter=active)
    def submit(event):
        event.current_buffer.validate_and_handle()

    @bindings.add("c-j", filter=active)
    @bindings.add("escape", "c-m", filter=active)
    def newline(event):
        event.current_buffer.insert_text("\n")
