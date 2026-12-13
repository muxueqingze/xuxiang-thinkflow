"""Instance-scoped runtime events and the optional legacy terminal view."""

from collections.abc import Callable
from functools import partial

from .text_filter import strip_command_blocks


class RuntimeEvents:
    """Synchronous sinks may persist receipts; UI delivery should be queued."""

    def __init__(self, sink: Callable[[dict], None] | None = None):
        self.sink = sink
        self.sequence = 0
        self.turn = 0
        self.observers: list[Callable[[dict], None]] = []

    def emit(self, event_type: str, **payload):
        self.sequence += 1
        event = {"type": event_type, "seq": self.sequence, "turn": self.turn, **payload}
        for observer in self.observers:
            observer(event)
        if self.sink is not None:
            # Durable observers run before execution and must fail closed.
            self.sink(event)


class RuntimeView:
    """Headless instances never touch renderer globals or stdout."""

    def __init__(self, events: RuntimeEvents, *, allow_legacy_tags: bool = False, plugin_tools: tuple[str, ...] = ()):
        self.events = events
        self.allow_legacy_tags = allow_legacy_tags
        self.plugin_tools = plugin_tools

    def __getattr__(self, name):
        # Terminal-only hooks remain replaceable by an embedding host.
        if name == "flush_text" or name.startswith("render_"):
            return partial(self._terminal, name)
        raise AttributeError(name)

    def _terminal(self, name, *args, **kwargs):
        if self.events.sink is None:
            from . import renderer
            return getattr(renderer, name)(*args, **kwargs)

    def render_text_chunk(self, text):
        self.events.emit("text_delta", text=text, channel="text")
        self._terminal("render_text_chunk", text)

    def render_error(self, error):
        self.events.emit("error", error=str(error))
        self._terminal("render_error", error)

    def render_info(self, message):
        self.events.emit("status_notice", message=str(message))
        self._terminal("render_info", message)

    def strip_command_blocks(self, text: str) -> str:
        return strip_command_blocks(text, allow_legacy_tags=self.allow_legacy_tags, plugin_tools=self.plugin_tools)

    def newline(self):
        if self.events.sink is None:
            print()
