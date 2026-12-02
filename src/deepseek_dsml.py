"""Recover DeepSeek V4.1 tool batches when a gateway puts them in content."""

import json
import re
from dataclasses import replace

from .parser import Command, JSON_TOOLS, TOOLS
from .streaming import EventType, StreamEvent
from .task_plan import PLAN_SCHEMA
from .tool_registry import BUILTIN_TOOL_SPECS


_DELIMITER = r"\s*｜\s*DSML\s*｜\s*"
_OPEN = "<" + _DELIMITER
_CLOSE = "</" + _DELIMITER
_CALLS_OPEN = re.compile(_OPEN + r"calls\s*>")
_CALLS_CLOSE = re.compile(_CLOSE + r"calls\s*>")
_INVOKE_PREFIX = _OPEN + r'(?:(invoke)\s+name|(调用)\s*名称)\s*=\s*"'
_INVOKE_OPEN = re.compile(_INVOKE_PREFIX)
_INVOKE = re.compile(r"\s*" + _INVOKE_PREFIX + r'([^"<>]+)"\s*>')
_PARAMETER = re.compile(r"\s*" + _OPEN +
                        r'(parameter|参数)\s+name\s*=\s*"([^"<>]+)"\s+string\s*=\s*"(true|false)"\s*>')
_PARAMETER_CLOSE = {tag: re.compile(_CLOSE + tag + r"\s*>") for tag in ("parameter", "参数")}
_INVOKE_CLOSE = {
    tag: re.compile(_CLOSE + tag + r"\s*>") for tag in ("invoke", "调用")
}
_END_INVOKE = {tag: re.compile(r"\s*" + close.pattern) for tag, close in _INVOKE_CLOSE.items()}
_END_CALLS = re.compile(r"\s*" + _CALLS_CLOSE.pattern + r"\s*\Z")
_OPENING_PREFIXES = ('<｜DSML｜calls>', '<｜DSML｜invokename="', '<｜DSML｜调用名称="')
_FIRST_TAG_PREFIX = re.compile(r'[^">]*[">]?')
_TEXT_SCHEMAS = {spec.name: spec.parameters for spec in BUILTIN_TOOL_SPECS if spec.name in TOOLS}
_TEXT_SCHEMAS["update_plan"] = PLAN_SCHEMA
_JSON_TYPES = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}


def code_indented(leading_whitespace):
    indent = leading_whitespace.rsplit("\n", 1)[-1]
    return "\t" in indent or len(indent) >= 4


def dsml_opening(head: str) -> bool | None:
    """Distinguish a DSML opening from a partial opening or ordinary text."""
    if not head.startswith("<"):
        return False if head else None
    if _CALLS_OPEN.match(head) or _INVOKE_OPEN.match(head):
        return True
    prefix = "".join(_FIRST_TAG_PREFIX.match(head)[0].split())
    if any(opening.startswith(prefix) and opening != prefix for opening in _OPENING_PREFIXES):
        return None
    return False


def dsml_batch_tail(text: str) -> bool:
    """Whether a relaxed DSML batch opens and closes at the channel's end."""
    stripped = text.strip()
    if not stripped:
        return False
    openers = [*_CALLS_OPEN.finditer(stripped), *_INVOKE_OPEN.finditer(stripped)]
    if not openers:
        return False
    closers = (_CALLS_CLOSE, *_INVOKE_CLOSE.values())
    end = max((match.end() for closer in closers for match in closer.finditer(stripped)
               if match.end() == len(stripped)), default=0)
    if not end:
        return False
    # A trailing closer alone is not an attempted batch: prose that merely
    # shows the markup must still contain an actual invocation opening. The
    # single-invoke batch uses its own opening as the opener.
    open_start = min(match.start() for match in openers)
    return any(match.start() >= open_start and match.end() <= end
               for match in _INVOKE_OPEN.finditer(stripped))


def _encode_args(args):
    return json.dumps(args, ensure_ascii=False, allow_nan=False)


def _native_call(name, args):
    return name, _encode_args(args)


def _text_command(tool, args):
    stamp = ""
    if "id" in args:
        stamp = args.pop("id")
        if type(stamp) is int:
            stamp = str(stamp)
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{1,32}", stamp):
            return None
    need_result = args.pop("need_result", False)
    if type(need_result) is not bool and need_result not in ("true", "false"):
        return None

    properties = _TEXT_SCHEMAS[tool]["properties"]
    for key, value in args.items():
        prop = properties.get(key)
        if prop is None:
            return None
        expected = _JSON_TYPES[prop["type"]]
        if (tool in ("read", "recall") and expected is int and isinstance(value, str)
                and value.isascii() and value.isdecimal()):
            args[key] = value = int(value)
        if type(value) is not expected:
            return None
        if ("enum" in prop and value not in prop["enum"]
                or "minimum" in prop and value < prop["minimum"]
                or "maximum" in prop and value > prop["maximum"]
                or "minLength" in prop and len(value) < prop["minLength"]):
            return None
    if tool in JSON_TOOLS:
        fields = {"content": _encode_args(args)}
    else:
        if any(not args[key] for key in ("path", "dest", "cmd") if key in args) or (
                tool == "recall" and not args["ref"].strip()):
            return None
        fields = {"cmd" if key == "code" else key: value for key, value in args.items()}
    return Command(id=stamp, tool=tool, need_result=need_result in (True, "true"), **fields)


def _decode_calls(text, native_schemas):
    """Decode all invocations before exposing any call for execution."""
    schemas = native_schemas or _TEXT_SCHEMAS
    convert = _native_call if native_schemas else _text_command
    wrapped = _CALLS_OPEN.match(text)
    pos = wrapped.end() if wrapped else 0
    batch = []
    while invoke := _INVOKE.match(text, pos):
        english_tag, localized_tag, name = invoke.groups()
        if not native_schemas:
            name = name.removeprefix("tf-")
        schema = schemas.get(name)
        if schema is None:
            return None
        pos = invoke.end()
        args = {}
        while param := _PARAMETER.match(text, pos):
            param_tag, key, string = param.groups()
            end = _PARAMETER_CLOSE[param_tag].search(text, param.end())
            if not end or key in args:
                return None
            value = text[param.end():end.start()]
            if string == "false":
                try:
                    value = json.loads(value)
                except (ValueError, RecursionError):
                    return None
                if isinstance(value, str):
                    return None
            args[key] = value
            pos = end.end()
        close = _END_INVOKE[english_tag or localized_tag].match(text, pos)
        if not close or not set(schema.get("required", ())).issubset(args):
            return None
        try:
            call = convert(name, args)
        except (ValueError, RecursionError):
            return None
        if call is None:
            return None
        batch.append(call)
        pos = close.end()
    complete = bool(_END_CALLS.match(text, pos)) if wrapped else not text[pos:].strip()
    return batch if batch and complete else None


def _native_suffix(text):
    endings = (_CALLS_CLOSE,) if _CALLS_OPEN.match(text.lstrip()) else _INVOKE_CLOSE.values()
    end = max((match.end() for ending in endings for match in ending.finditer(text)), default=0)
    return text[end:] if end else ""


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
        opening = dsml_opening(head)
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
        self.native_schemas = {t["function"]["name"]: t["function"]["parameters"] for t in tools}
        self.text_commands: list[Command] = []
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
                    calls = (_decode_calls(text.lstrip(), self.native_schemas)
                             if event.finish_reason in ("stop", "tool_calls") else None)
                    if calls and not self.native_schemas:
                        ids = [command.id for command in calls if command.id]
                        if len(set(ids)) != len(ids):
                            calls = None
                    if calls is None:
                        yield StreamEvent(EventType.TEXT_DELTA, text=text, literal=True)
                        yield StreamEvent(EventType.UNPARSED_TOOL_MARKUP)
                    elif not self.native_schemas:
                        self.text_commands = calls
                    else:
                        for index, (name, arguments) in enumerate(calls):
                            yield StreamEvent(EventType.TOOL_USE_START, tool_index=index, tool_name=name)
                            yield StreamEvent(EventType.TOOL_USE_DELTA, tool_index=index, tool_input=arguments)
                else:
                    suffix = _native_suffix(text)
                    if suffix.strip():
                        yield StreamEvent(EventType.TEXT_DELTA, text=suffix, literal=True)
            yield event
        else:
            if event.type in (EventType.TOOL_USE_START, EventType.TOOL_USE_DELTA):
                self.native = True
            yield event
