"""
ThinkFlow Streaming — SSE 流处理

接收 API 的流式响应，分发 thinking_delta / text_delta / tool_use 事件。
"""

import json
from dataclasses import dataclass
from enum import Enum
from typing import AsyncIterator

import httpx

from .usage_tracker import TurnUsage


class EventType(Enum):
    THINKING_DELTA = "thinking_delta"
    TEXT_DELTA = "text_delta"
    TOOL_USE_START = "tool_use_start"
    TOOL_USE_DELTA = "tool_use_delta"
    TOOL_USE_END = "tool_use_end"
    UNPARSED_TOOL_MARKUP = "unparsed_tool_markup"
    INTERRUPTED_CHECK = "interrupted_check"
    MESSAGE_STOP = "message_stop"
    ERROR = "error"


@dataclass
class StreamEvent:
    """流事件"""
    type: EventType
    thinking_text: str = ""       # thinking_delta 的文本
    text: str = ""                # text_delta 的文本
    tool_name: str = ""           # tool_use 的工具名
    tool_id: str = ""             # tool_use 的 ID
    tool_index: int = 0           # OpenAI/Anthropic 流里的 tool block/index
    tool_input: str = ""          # tool_use 的输入（JSON）
    error: str = ""               # 错误信息
    finish_reason: str = ""       # provider stop/finish reason
    raw: str = ""                 # 原始数据
    literal: bool = False         # Provider markup retained for display/history only.


class CheckOrder:
    """Hold a channel switch only while the other channel could be starting a check."""

    def __init__(self, reasoning, text):
        self.parsers = ((EventType.THINKING_DELTA, reasoning), (EventType.TEXT_DELTA, text))
        self.held = []

    def feed(self, event):
        if event.type == EventType.ERROR:
            self.held.clear()
            yield event
            return
        for channel, parser in self.parsers:
            if not parser.possible_check():
                continue
            if event.type == EventType.MESSAGE_STOP:
                if parser.only_check_possible():
                    yield StreamEvent(EventType.INTERRUPTED_CHECK)
                    return
                break
            if event.type != channel:
                self.held.append(event)
                return
            if self.held:
                suffix = event.thinking_text or event.text
                if parser.opens_check(suffix):
                    yield StreamEvent(EventType.INTERRUPTED_CHECK)
                    return
                if parser.possible_check(suffix):
                    yield event
                    return
            break
        if self.held:
            yield from self.held
            self.held.clear()
        yield event


def _anthropic_event(data: dict) -> StreamEvent | None:
    kind = data.get("type")
    if kind == "content_block_delta":
        delta = data.get("delta", {})
        if delta.get("type") == "thinking_delta":
            return StreamEvent(EventType.THINKING_DELTA, thinking_text=delta.get("thinking", ""))
        if delta.get("type") == "text_delta":
            return StreamEvent(EventType.TEXT_DELTA, text=delta.get("text", ""))
        if delta.get("type") == "input_json_delta":
            return StreamEvent(EventType.TOOL_USE_DELTA, tool_index=data.get("index", 0),
                               tool_input=delta.get("partial_json", ""))
    elif kind == "content_block_start":
        block = data.get("content_block", {})
        if block.get("type") == "thinking" and block.get("thinking"):
            return StreamEvent(EventType.THINKING_DELTA, thinking_text=block["thinking"])
        if block.get("type") == "text" and block.get("text"):
            return StreamEvent(EventType.TEXT_DELTA, text=block["text"])
        if block.get("type") == "tool_use":
            return StreamEvent(EventType.TOOL_USE_START, tool_name=block.get("name", ""),
                               tool_id=block.get("id", ""), tool_index=data.get("index", 0))
    elif kind == "message_stop":
        return StreamEvent(EventType.MESSAGE_STOP, finish_reason=data.get("stop_reason") or "stop")
    elif kind == "message_delta":
        reason = (data.get("delta") or {}).get("stop_reason") or data.get("stop_reason")
        if reason:
            return StreamEvent(EventType.MESSAGE_STOP, finish_reason=reason)
    elif kind == "error" or data.get("error") is not None:
        error = data.get("error")
        message = error.get("message") if isinstance(error, dict) else str(error or "")
        return StreamEvent(EventType.ERROR, error=message or str(data))
    return None


def _collect_block(data, content_blocks, open_blocks, block_inputs):
    """Only closed Anthropic blocks may be reused in a future request."""
    kind = data.get("type")
    if kind == "content_block_start":
        block = data["content_block"]
        if block["type"] in ("thinking", "redacted_thinking", "text", "tool_use"):
            open_blocks[data["index"]] = block.copy()
    elif kind == "content_block_delta" and data["index"] in open_blocks:
        index = data["index"]
        block = open_blocks[index]
        delta = data["delta"]
        field = {"thinking_delta": "thinking", "signature_delta": "signature",
                 "text_delta": "text"}.get(delta["type"])
        if field:
            block[field] = block.get(field, "") + delta[field]
        elif delta["type"] == "input_json_delta":
            block_inputs[index] = block_inputs.get(index, "") + delta["partial_json"]
    elif kind == "content_block_stop" and data["index"] in open_blocks:
        index = data["index"]
        block = open_blocks.pop(index)
        if index in block_inputs:
            try:
                block["input"] = json.loads(block_inputs.pop(index))
            except json.JSONDecodeError:
                # The raw deltas reach the native argument validator for a failed receipt.
                block["input"] = {}
        content_blocks.append(block)


async def process_sse(response: httpx.Response, *, content_blocks: list[dict] | None = None,
                      turn_usage: TurnUsage | None = None) -> AsyncIterator[StreamEvent]:
    """Decode a single provider response, retaining its closed blocks and reported usage."""
    pending_finish = ""
    open_blocks = {}
    block_inputs = {}
    lines = response.aiter_lines()
    try:
        async for line in lines:
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            if payload == "[DONE]":
                pending_finish = pending_finish or "stop"
                break
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                yield StreamEvent(EventType.ERROR, error=f"SSE JSON decode error: {payload[:200]}")
                return

            if content_blocks is not None:
                _collect_block(data, content_blocks, open_blocks, block_inputs)
            kind = data.get("type")
            event = _anthropic_event(data)
            if kind in ("message_start", "message_delta") and turn_usage is not None:
                usage = data.get("message", {}).get("usage") if kind == "message_start" else data.get("usage")
                if isinstance(usage, dict) and usage:
                    turn_usage.observe_usage(usage, anthropic=True,
                                             final=event is not None and event.type == EventType.MESSAGE_STOP)
            if event is not None:
                yield event
                if event.type in (EventType.MESSAGE_STOP, EventType.ERROR):
                    return

            choices = data.get("choices", [])
            usage = data.get("usage")
            if kind not in ("message_start", "message_delta") and isinstance(usage, dict) and usage:
                if turn_usage is not None:
                    turn_usage.observe_usage(usage, final=bool(
                        pending_finish or not choices or choices[0].get("finish_reason")))
                if pending_finish:
                    break
            if not choices:
                continue

            delta = choices[0].get("delta", {})
            reasoning = delta.get("reasoning_content")
            if reasoning is not None and reasoning != "":
                yield StreamEvent(EventType.THINKING_DELTA, thinking_text=reasoning)
            text = delta.get("content")
            if text is not None and text != "":
                yield StreamEvent(EventType.TEXT_DELTA, text=text)
            for call in delta.get("tool_calls") or ():
                function = call.get("function", {})
                identifier = call.get("id", "")
                index = call.get("index", 0)
                if function.get("name") or identifier:
                    yield StreamEvent(EventType.TOOL_USE_START, tool_name=function.get("name", ""),
                                      tool_id=identifier, tool_index=index)
                if function.get("arguments"):
                    yield StreamEvent(EventType.TOOL_USE_DELTA, tool_id=identifier, tool_index=index,
                                      tool_input=function["arguments"])

            # OpenAI-compatible providers may send a usage-only frame after the finish reason.
            if choices[0].get("finish_reason"):
                pending_finish = choices[0]["finish_reason"]
    except httpx.TransportError:
        if not pending_finish:
            raise
    finally:
        await lines.aclose()
        if isinstance(response, httpx.Response):
            await response.aclose()

    if pending_finish:
        yield StreamEvent(EventType.MESSAGE_STOP, finish_reason=pending_finish)
    else:
        yield StreamEvent(EventType.ERROR,
                          error="Stream ended without a finish reason or completion marker; response is incomplete.")


class SSEStreamProcessor:
    """Anthropic SSE entry point, including the original single-event API."""

    process_stream = staticmethod(process_sse)

    def _parse_event(self, event_type: str, data: dict) -> StreamEvent | None:
        event = _anthropic_event(data)
        if event is not None:
            event.raw = json.dumps(data)
        return event


class OpenAISSEProcessor:
    """OpenAI-compatible SSE entry point."""

    process_stream = staticmethod(process_sse)
