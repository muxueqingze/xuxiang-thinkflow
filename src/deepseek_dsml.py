"""Recover the DeepSeek V4.1 calls envelope when a gateway puts it in content."""

import json
import re
from dataclasses import replace

from .streaming import EventType, StreamEvent


_MARKER = r"｜[ \t]*DSML[ \t]*｜[ \t]*"
_CALLS_OPEN = re.compile("<" + _MARKER + r"calls[ \t]*>")
_CALLS_CLOSE = re.compile("</" + _MARKER + r"calls[ \t]*>")
_INVOKE_START = r'\s*<' + _MARKER + r'invoke[ \t]+name[ \t]*=[ \t]*"'
_INVOKE = re.compile(_INVOKE_START + r'([^"<>]+)"[ \t]*>')
_PARAMETER = re.compile(
    r'\s*<(' + _MARKER + r'parameter)[ \t]+name[ \t]*=[ \t]*"([^"<>]+)"'
    r'[ \t]+string[ \t]*=[ \t]*"(true|false)"([ \t]*>)'
)
_END_INVOKE = re.compile(r"\s*</" + _MARKER + r"invoke[ \t]*>")
_END_CALLS = re.compile(r"\s*" + _CALLS_CLOSE.pattern)
_REASONING_START = re.compile(r"(?:[ \t]*\r?\n)* {0,3}" + _CALLS_OPEN.pattern + _INVOKE_START)
_REASONING_END = re.compile(_CALLS_CLOSE.pattern + r"\s*\Z")
_MARKUP_LINE = re.compile(r"(?m)^ {0,3}</?｜+[ \t]*DSML[ \t]*｜+[ \t]*(?:parameter|invoke|calls)\b([^\r\n]*)")

# A gateway may quote an invoke inside prose. Match its boundary without
# requiring executable arguments, just as the recovery diagnostic does.
_QUOTED_MARKER = r"｜+[ \t]*DSML[ \t]*｜+[ \t]*"
QUOTED_INVOKE = re.compile("<" + _QUOTED_MARKER + r"invoke(?=[\s/>])")
_QUOTED_CONTROL = re.compile(
    "</" + _QUOTED_MARKER + r"invoke[ \t]*>|<(" + _QUOTED_MARKER + r"parameter)(?=\s)([^<>]*)>"
)


def partial_quoted_invoke(tail):
    if not tail.startswith("<｜"):
        return False
    compact = re.sub("｜+", "｜", tail.replace(" ", "").replace("\t", ""))
    return "<｜DSML｜invoke".startswith(compact)


class QuotedInvoke:
    """Consume a literal invoke, returning the first offset outside its body."""

    def __init__(self):
        self.in_open_tag = True
        self.pending = ""
        self.parameter_close = ""
        self.closed = False

    def consume(self, piece):
        text = self.pending + piece
        pos = 0
        if self.in_open_tag:
            end = text.find(">")
            if end < 0:
                self.pending = text[-1:]
                return len(piece)
            self.in_open_tag = False
            pos = end + 1
            self.closed = text[:end].endswith("/")
        while not self.closed:
            if self.parameter_close:
                end = text.find(self.parameter_close, pos)
                if end < 0:
                    self.pending = text[pos:][-(len(self.parameter_close) - 1):]
                    return len(piece)
                pos = end + len(self.parameter_close)
                self.parameter_close = ""
            match = _QUOTED_CONTROL.search(text, pos)
            if match is None:
                start = text.rfind("<", pos)
                tail = text[start:] if start >= 0 else ""
                partial_tag = tail.startswith(("<｜", "</｜")) and ">" not in tail
                self.pending = tail if partial_tag or tail in ("<", "</") else ""
                return len(piece)
            pos = match.end()
            if match[1]:
                attrs = match[2]
                self.parameter_close = "</" + match[1] + attrs[len(attrs.rstrip()):] + ">"
            else:
                self.closed = True
        consumed = pos - len(self.pending)
        self.pending = ""
        return consumed


def code_indented(leading_whitespace):
    indent = leading_whitespace.rsplit("\n", 1)[-1]
    return "\t" in indent or len(indent) >= 4


def calls_opening(head):
    """Classify the first token, returning None while a streamed tag is partial."""
    if _CALLS_OPEN.match(head):
        return True
    if not head or (head.startswith("<") and ">" not in head
                    and "<｜DSML｜calls>".startswith(head.replace(" ", "").replace("\t", ""))):
        return None
    return False


def is_reasoning_calls_batch(text):
    return bool(_REASONING_START.match(text) and _REASONING_END.search(text))


def has_unexecuted_markup(text):
    """A control line or a sequence of tags needs recovery; a tag introducing prose does not."""
    for marker in _MARKUP_LINE.finditer(text):
        _, end, tail = marker[1].partition(">")
        rest = tail.lstrip()
        if not end or not rest or rest.startswith("<") or "</｜" in rest:
            return True
    return False


def _decode_calls(text, schemas):
    """Return the complete declared batch and the untouched text after its envelope."""
    pos = _CALLS_OPEN.match(text).end()
    batch = []
    while invoke := _INVOKE.match(text, pos):
        name = invoke[1]
        if name not in schemas:
            return None
        pos = invoke.end()
        args = {}
        while param := _PARAMETER.match(text, pos):
            tag, key, string, tag_end = param.groups()
            # Use this parameter's delimiter spelling so other spellings stay literal in its value.
            closing = "</" + tag + tag_end
            end = text.find(closing, param.end())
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
            pos = end + len(closing)
        close = _END_INVOKE.match(text, pos)
        if not close or not set(schemas[name].get("required", ())).issubset(args):
            return None
        try:
            arguments = json.dumps(args, ensure_ascii=False, allow_nan=False)
        except (ValueError, RecursionError):
            return None
        batch.append((name, arguments))
        pos = close.end()
    close = _END_CALLS.match(text, pos)
    return (batch, text[close.end():]) if batch and close else None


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
        opening = calls_opening(head)
        if opening:
            self.example = code_indented(text[:len(text) - len(head)])
            self.matched = not self.example
        elif opening is None:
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
                envelope = (_decode_calls(text.lstrip(), self.schemas)
                            if self.native or event.finish_reason in ("stop", "tool_calls") else None)
                calls, suffix = envelope if envelope else (None, text)
                if self.native:
                    if suffix:
                        yield StreamEvent(EventType.TEXT_DELTA, text=suffix, literal=True)
                elif calls is None or suffix.strip():
                    yield StreamEvent(EventType.TEXT_DELTA, text=text, literal=True)
                    if calls or has_unexecuted_markup(text):
                        yield StreamEvent(EventType.UNPARSED_TOOL_MARKUP)
                else:
                    for index, (name, arguments) in enumerate(calls):
                        yield StreamEvent(EventType.TOOL_USE_START, tool_index=index, tool_name=name)
                        yield StreamEvent(EventType.TOOL_USE_DELTA, tool_index=index, tool_input=arguments)
            yield event
        else:
            if event.type in (EventType.TOOL_USE_START, EventType.TOOL_USE_DELTA):
                self.native = True
            yield event
