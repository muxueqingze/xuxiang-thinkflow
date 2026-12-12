"""Assemble a provider's native calls without letting fragments change their identity."""
from __future__ import annotations

from dataclasses import dataclass, field
import json

from .streaming import StreamEvent


class InvalidNativeBatch(ValueError):
    """The provider did not identify a complete, ordered set of calls."""


@dataclass
class _Call:
    name: str = ""
    identifier: str = ""
    arguments: list[str] = field(default_factory=list)


class NativeCalls:
    """A response owns one batch. A request id may be replayed in a later response."""

    def __init__(self):
        self._calls: dict[int, _Call] = {}

    def __len__(self):
        return len(self._calls)

    def feed(self, event: StreamEvent):
        index = event.tool_index
        if type(index) is not int or index < 0:
            raise InvalidNativeBatch("原生工具调用缺少有效的序号")
        if index not in self._calls:
            self._calls[index] = _Call()
        call = self._calls[index]
        if ((event.tool_id and call.identifier and event.tool_id != call.identifier)
                or (event.tool_name and call.name and event.tool_name != call.name)):
            raise InvalidNativeBatch("同一序号的原生工具调用改变了编号或名称")
        call.name = event.tool_name or call.name
        call.identifier = event.tool_id or call.identifier
        if event.tool_input:
            call.arguments.append(event.tool_input)

    def finish(self, content_blocks: list[dict] | None) -> list[dict]:
        """Check the complete batch, then hand raw JSON to the argument validator."""
        seen = set()
        calls = []
        blocks = None if content_blocks is None else [
            b for b in content_blocks if b["type"] == "tool_use"]
        if blocks is not None and len(blocks) != len(self):
            raise InvalidNativeBatch("原生工具调用块未全部闭合")
        for position, index in enumerate(sorted(self._calls)):
            call = self._calls[index]
            if not call.name:
                raise InvalidNativeBatch("原生工具调用缺少名称")
            if call.identifier and call.identifier in seen:
                raise InvalidNativeBatch("同一批次中出现重复的原生工具调用编号")
            seen.add(call.identifier)
            raw = "".join(call.arguments)
            if blocks is not None:
                block = blocks[position]
                if (not call.identifier or block.get("id") != call.identifier or block.get("name") != call.name):
                    raise InvalidNativeBatch("原生工具块的编号、名称或顺序与调用不一致")
                if not raw:
                    raw = json.dumps(block.get("input", {}))
            calls.append({"id": call.identifier, "name": call.name, "input": raw})
        return calls
