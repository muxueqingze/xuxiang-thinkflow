"""Recover the DeepSeek V4.1 calls envelope when a gateway puts it in content."""

import json
import re
from dataclasses import replace

from .streaming import EventType, StreamEvent


CALLS_OPEN = "<｜DSML｜ calls>"
CALLS_CLOSE = "</｜DSML｜ calls>"
_INVOKE = re.compile(r'\s*<｜DSML｜ invoke name="([^"<>]+)">')
_PARAMETER = re.compile(r'\s*<｜DSML｜ parameter name="([^"<>]+)" string="(true|false)">')
_END_PARAMETER = "</｜DSML｜ parameter>"
_END_INVOKE = re.compile(r"\s*</｜DSML｜ invoke>")
_END_CALLS = re.compile(r"\s*</｜DSML｜ calls>\s*\Z")


def code_indented(leading_whitespace):
    indent = leading_whitespace.rsplit("\n", 1)[-1]
    return "\t" in indent or len(indent) >= 4


def _decode_calls(text, schemas):
    """Decode all invocations before exposing any call to the native executor."""
    pos = len(CALLS_OPEN)
    batch = []
    while invoke := _INVOKE.match(text, pos):
        name = invoke[1]
        if name not in schemas:
            return None
        pos = invoke.end()
        args = {}
        while param := _PARAMETER.match(text, pos):
            key, string = param.groups()
            end = text.find(_END_PARAMETER, param.end())
            if end < 0 or key in args:
                return None
            value = text[param.end():end]
            if string == "false":
                try:
                    value = json.loads(value)
                except (ValueError, RecursionError):
                    return None
                if isinstance(value, str):
                    return None
            args[key] = value
            pos = end + len(_END_PARAMETER)
        close = _END_INVOKE.match(text, pos)
        if not close or not set(schemas[name].get("required", ())).issubset(args):
            return None
        try:
            arguments = json.dumps(args, ensure_ascii=False, allow_nan=False)
        except (ValueError, RecursionError):
            return None
        batch.append((name, arguments))
        pos = close.end()
    return batch if batch and _END_CALLS.match(text, pos) else None


class _Opening:
    """Inspect only the first non-whitespace token of a channel."""

    def __init__(self):
        self.pending = ""
        self.matched = None
        self.example = False

    def feed(self, piece):
        if self.matched is not None:
            return piece
        text = self.pending + piece
        head = text.lstrip()
        self.pending = ""
        if head.startswith(CALLS_OPEN):
            self.example = code_indented(text[:len(text) - len(head)])
            self.matched = not self.example
        elif CALLS_OPEN.startswith(head):
            self.pending = text
            return ""
        else:
            self.matched = False
        return text


class DeepSeekToolFallback:
    """Convert only a whole, completed content channel; real tool_calls win."""

    def __init__(self, tools):
        self.schemas = {t["function"]["name"]: t["function"]["parameters"] for t in tools}
        self.content = _Opening()
        self.reasoning = _Opening()
        self.parts = []
        self.native = False

    @property
    def content_is_example(self):
        return self.content.example

    def feed(self, event):
        if event.type == EventType.THINKING_DELTA:
            if self.reasoning.matched is False:
                yield event
                return
            piece = self.reasoning.feed(event.thinking_text)
            if piece:
                yield replace(event, thinking_text=piece, literal=bool(self.reasoning.matched))
        elif event.type == EventType.TEXT_DELTA:
            if self.content.matched is False:
                yield event
                return
            piece = self.content.feed(event.text)
            if self.content.matched:
                self.parts.append(piece)
            elif piece:
                yield replace(event, text=piece)
        elif event.type == EventType.MESSAGE_STOP:
            if self.reasoning.pending:
                yield StreamEvent(EventType.THINKING_DELTA, thinking_text=self.reasoning.pending)
            if self.content.pending:
                yield StreamEvent(EventType.TEXT_DELTA, text=self.content.pending)
            if self.content.matched:
                text = "".join(self.parts)
                if not self.native:
                    calls = (_decode_calls(text.lstrip(), self.schemas)
                             if event.finish_reason in ("stop", "tool_calls") else None)
                    if calls is None:
                        yield StreamEvent(EventType.TEXT_DELTA, text=text, literal=True)
                        yield StreamEvent(EventType.UNPARSED_TOOL_MARKUP)
                    else:
                        for index, (name, arguments) in enumerate(calls):
                            yield StreamEvent(EventType.TOOL_USE_START, tool_index=index, tool_name=name)
                            yield StreamEvent(EventType.TOOL_USE_DELTA, tool_index=index, tool_input=arguments)
                else:
                    _, close, suffix = text.rpartition(CALLS_CLOSE)
                    if close and suffix.strip():
                        yield StreamEvent(EventType.TEXT_DELTA, text=suffix, literal=True)
            yield event
        else:
            if event.type in (EventType.TOOL_USE_START, EventType.TOOL_USE_DELTA):
                self.native = True
            yield event
