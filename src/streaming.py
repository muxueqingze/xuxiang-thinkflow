"""
ThinkFlow Streaming — SSE 流处理

接收 API 的流式响应，分发 thinking_delta / text_delta / tool_use 事件。
"""

import json
import re
from bisect import bisect_left
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import AsyncIterator

import httpx

from .parser import decode_json
from .usage_tracker import TurnUsage


REJECTED_STOPS = ("content_filter", "refusal", "pause_turn")
TRUNCATED_STOPS = ("length", "max_tokens", "model_context_window_exceeded")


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
    with_calls: bool = False      # The same provider delta also contains native calls.


class CheckOrder:
    """Hold a channel switch only while the other channel could be starting a check."""

    def __init__(self, reasoning, text):
        self.parsers = {EventType.THINKING_DELTA: reasoning, EventType.TEXT_DELTA: text}
        self.waiting = None
        self.held = []

    def feed(self, event):
        if (event.type == EventType.ERROR or
                event.type == EventType.MESSAGE_STOP and event.finish_reason in REJECTED_STOPS + TRUNCATED_STOPS):
            self.held.clear()
            yield event
            return
        work = deque([event])
        while work:
            current = work.popleft()
            if self.waiting is not None:
                parser = self.parsers[self.waiting]
                if current.type == EventType.MESSAGE_STOP:
                    if self.held and parser.only_check_possible():
                        yield StreamEvent(EventType.INTERRUPTED_CHECK)
                        return
                elif current.type != self.waiting:
                    self.held.append(current)
                    continue
                elif self.held:
                    suffix = current.thinking_text or current.text
                    if parser.opens_check(suffix):
                        yield StreamEvent(EventType.INTERRUPTED_CHECK)
                        return
                    if parser.possible_check(suffix):
                        yield current
                        continue
                self.waiting = None
                if self.held:
                    # A released fragment may itself open a check in the other
                    # channel. Replay in order through this same decision point.
                    work.appendleft(current)
                    work.extendleft(reversed(self.held))
                    self.held.clear()
                    continue
            yield current
            parser = self.parsers.get(current.type)
            if parser is not None and parser.possible_check():
                self.waiting = current.type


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


_BLOCK_FIELDS = {"thinking_delta": ("thinking", "thinking"), "signature_delta": ("thinking", "signature"),
                 "text_delta": ("text", "text"), "input_json_delta": ("tool_use", "partial_json")}


def _collect_block(data, content_blocks, by_index, order):
    """Assemble each field once at block close, independently of live delivery."""
    kind = data.get("type")
    index = data.get("index", 0)
    if kind == "content_block_start":
        if type(index) is not int or index < 0 or index in by_index:
            return "Invalid or repeated SSE content block index."
        block = data["content_block"]
        if block["type"] in ("thinking", "redacted_thinking", "text", "tool_use"):
            by_index[index] = (block.copy(), {})
    elif kind == "content_block_delta":
        delta = data["delta"]
        if target := _BLOCK_FIELDS.get(delta["type"]):
            expected, field = target
            if not (current := by_index.get(index)) or current[0]["type"] != expected:
                return f"SSE {field} delta has no matching open {expected} block."
            _, fields = current
            fields.setdefault(field, []).append(delta[field])
    elif kind == "content_block_stop" and (current := by_index.get(index)):
        block, fields = current
        by_index[index] = None  # A closed index cannot accept more arguments.
        raw = "".join(fields.pop("partial_json", ()))
        for field, parts in fields.items():
            block[field] = block.get(field, "") + "".join(parts)
        if raw:
            try:
                block["input"] = decode_json(raw)
            except ValueError:
                # The raw deltas reach the native argument validator for a failed receipt.
                block["input"] = {}
        # Closing order can differ from the provider's native call order.
        slot = bisect_left(order, index)
        content_blocks.insert(len(content_blocks) - len(order) + slot, block)
        order.insert(slot, index)


_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _fragment(value, tails, key):
    """Some gateways split an escaped UTF-16 pair across two JSON objects."""
    if not value:
        return ""
    if tails and key in tails:
        value = tails.pop(key) + value
    if value.isascii() or not _SURROGATE.search(value):
        return value
    if "\ud800" <= value[-1] <= "\udbff":
        tails[key] = value[-1]
        value = value[:-1]
    return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le")


async def _payloads(response):
    """Split HTTP bytes on the three SSE line endings only. Unicode line
    separators belong to the JSON string, even when split across reads."""
    if not isinstance(response, httpx.Response):
        # Line-based SDK transports already yield one complete frame per line.
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                yield line[5:].strip()
        return

    partial = bytearray()
    data = []
    after_cr = False
    first = True
    async for chunk in response.aiter_bytes():
        if after_cr:
            chunk = chunk.removeprefix(b"\n")
        after_cr = chunk.endswith(b"\r")
        lines = re.split(rb"\r\n?|\n", chunk)
        if len(lines) == 1:
            partial.extend(chunk)
            continue
        if partial:
            lines[0] = bytes(partial) + lines[0]
            partial.clear()
        partial.extend(lines.pop())
        for line in lines:
            if first:
                line = line.removeprefix(b"\xef\xbb\xbf")
                first = False
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line and data:
                payload = b"\n".join(data)
                data.clear()
                yield payload.decode("utf-8").strip()


def _choice_events(delta, tails):
    """Preserve channel order within one OpenAI-compatible delta."""
    if reasoning := _fragment(delta.get("reasoning_content"), tails, (0, "reasoning_content")):
        yield StreamEvent(EventType.THINKING_DELTA, thinking_text=reasoning)
    calls = delta.get("tool_calls") or ()
    if text := _fragment(delta.get("content"), tails, (0, "content")):
        yield StreamEvent(EventType.TEXT_DELTA, text=text, with_calls=bool(calls))
    for call in calls:
        function = call.get("function") or {}
        identifier = call.get("id", "")
        index = call.get("index", 0)
        if function.get("name") or identifier:
            yield StreamEvent(EventType.TOOL_USE_START, tool_name=function.get("name", ""),
                              tool_id=identifier, tool_index=index)
        if arguments := _fragment(function.get("arguments"), tails, (index, "arguments")):
            yield StreamEvent(EventType.TOOL_USE_DELTA, tool_id=identifier, tool_index=index, tool_input=arguments)


async def process_sse(response: httpx.Response, *, content_blocks: list[dict] | None = None,
                      turn_usage: TurnUsage | None = None) -> AsyncIterator[StreamEvent]:
    """Decode a single provider response, retaining its closed blocks and reported usage."""
    pending_finish = ""
    by_index, order = {}, []
    tails = {}
    payloads = _payloads(response)
    try:
        async for payload in payloads:
            if not payload:
                continue
            if payload == "[DONE]":
                pending_finish = pending_finish or "stop"
                break
            try:
                data = decode_json(payload)
            except json.JSONDecodeError as exc:
                yield StreamEvent(EventType.ERROR, error=f"SSE JSON decode error at offset {exc.pos}")
                return
            except ValueError:
                yield StreamEvent(EventType.ERROR, error="SSE JSON 含重复字段或无效数值，未采用该帧。")
                return

            # Once choice zero has finished, only a usage trailer remains.
            # Never merge a later choice, tool call or finish into this turn.
            if pending_finish:
                usage = data.get("usage")
                if isinstance(usage, dict) and usage:
                    if turn_usage is not None:
                        turn_usage.observe_usage(usage, final=True)
                    break
                continue
            kind = data.get("type")
            if kind in ("content_block_start", "content_block_delta"):
                source = data.get("content_block") if kind == "content_block_start" else data.get("delta")
                for field in ("text", "thinking", "partial_json"):
                    if source.get(field):
                        source[field] = _fragment(source[field], tails, (data.get("index", 0), field))
            elif kind == "content_block_stop" and any(index == data.get("index") for index, _ in tails):
                yield StreamEvent(EventType.ERROR, error="Incomplete Unicode character in SSE content block.")
                return
            if content_blocks is not None and (error := _collect_block(data, content_blocks, by_index, order)):
                yield StreamEvent(EventType.ERROR, error=error)
                return
            event = _anthropic_event(data)
            if kind in ("message_start", "message_delta") and turn_usage is not None:
                usage = data.get("message", {}).get("usage") if kind == "message_start" else data.get("usage")
                if isinstance(usage, dict) and usage:
                    turn_usage.observe_usage(usage, anthropic=True,
                                             final=event is not None and event.type == EventType.MESSAGE_STOP)
            if event is not None:
                if tails and event.type == EventType.MESSAGE_STOP:
                    yield StreamEvent(EventType.ERROR, error="Incomplete Unicode character in SSE data.")
                    return
                if event.type == EventType.MESSAGE_STOP and turn_usage is not None:
                    turn_usage.finalize_usage(anthropic=True)
                yield event
                if event.type in (EventType.MESSAGE_STOP, EventType.ERROR):
                    return

            choices = data.get("choices") or ()
            choice = next((c for c in choices if c.get("index", 0) == 0), None)
            usage = data.get("usage")
            if kind not in ("message_start", "message_delta") and isinstance(usage, dict) and usage:
                if turn_usage is not None:
                    turn_usage.observe_usage(usage, final=bool(
                        not choices or (choice and choice.get("finish_reason"))))
            if not choice:
                continue

            pending_finish = choice.get("finish_reason") or ""
            if pending_finish not in REJECTED_STOPS:
                for event in _choice_events(choice.get("delta") or {}, tails):
                    yield event

    except UnicodeDecodeError:
        yield StreamEvent(EventType.ERROR, error="Invalid Unicode in SSE data.")
        return
    except httpx.TransportError:
        if not pending_finish:
            raise
    finally:
        await payloads.aclose()
        if isinstance(response, httpx.Response):
            await response.aclose()

    if tails:
        yield StreamEvent(EventType.ERROR, error="Incomplete Unicode character in SSE data.")
    elif pending_finish:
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
