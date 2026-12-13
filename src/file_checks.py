"""Checks over complete inputs and candidate writes on a single agent."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import re
import json

from .changes import content_revision, read_optional_bytes
from .parser import decode_json as decode_file_arguments


class CheckConflict(ValueError):
    """An earlier successful check no longer describes the input on disk."""


def _json_regression(original: bytes, candidate: bytes) -> str:
    """Protect a previously valid document. Existing non-JSON inputs remain repairable."""
    try:
        decode_file_arguments(candidate)
    except (ValueError, RecursionError) as error:
        try:
            previous = decode_file_arguments(original)
        except (ValueError, RecursionError):
            return ""
        if isinstance(previous, (dict, list)):
            where = f"第 {error.lineno} 行第 {error.colno} 列" if isinstance(error, json.JSONDecodeError) else ""
            return f"局部修改会破坏原有 JSON 格式，{where}请检查语法及重复字段。"
    return ""


class FileChecks:
    def __init__(self):
        self._rules: dict[str, Callable[[str, str], bool]] = {}
        self._write_validators: list[Callable[[Path, bytes], str | None]] = []
        self._versions: ContextVar[dict[str, str] | None] = ContextVar("checked_versions", default=None)
        self.schema = {"type": "object", "required": ["path"], "properties": {
            "path": {"type": "string", "description": "单个 UTF-8 文件"}
        }, "additionalProperties": False}
        self.register("contains", "包含字面量", lambda text, value: value in text)
        self.register("not_contains", "不含字面量", lambda text, value: value not in text)
        self.register("equals", "全文相等，含行尾", lambda text, value: text == value)

    def register(self, name: str, description: str, predicate: Callable[[str, str], bool]):
        """Install a trusted, pure, synchronous file predicate on this agent only."""
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or name in self.schema["properties"]:
            raise ValueError(f"Invalid or duplicate check: {name}")
        self._rules[name] = predicate
        self.schema["properties"][name] = {"type": "string", "description": description}

    def register_write_validator(self, validator: Callable[[Path, bytes], str | None]):
        """The host inspects proposed complete file bytes synchronously before replacement."""
        self._write_validators.append(validator)

    def validate_write(self, path: str, data: bytes, *, edited: bytes | None = None):
        target = Path(path)
        if edited is not None and target.suffix.lower() == ".json":
            if issue := _json_regression(edited, data):
                raise ValueError(f"write_rejected: {target.name} 未写入。{issue}")
        for validator in self._write_validators:
            issue = validator(target, data)
            if issue:
                raise ValueError(f"write_rejected: {target.name} 未写入。{issue}")

    def describe(self):
        return "、".join(f"{k}（{self.schema['properties'][k]['description']}）" for k in self._rules)

    @contextmanager
    def scope(self):
        """A response pins its inputs. A guarded action inherits them without
        binding unrelated actions to the host's additional input versions."""
        token = self._versions.set(dict(self._versions.get() or {}))
        try:
            yield
        finally:
            self._versions.reset(token)

    def condition(self, arguments: dict) -> tuple[str, str]:
        names = set(arguments) - {"path"}
        if len(names) != 1 or not names <= self._rules.keys():
            raise ValueError("check 需要 path 和一个条件：" + self.describe())
        name = names.pop()
        value = arguments[name]
        if not isinstance(value, str) or (not value and name in ("contains", "not_contains")):
            raise ValueError(f"check 参数 {name} 必须是字符串，查找内容不能为空。")
        return name, value

    def evaluate(self, path: str, arguments: dict, text: str, revision: str) -> str:
        name, value = self.condition(arguments)
        result = self._rules[name](text, value)
        if type(result) is not bool:
            raise TypeError(f"check {name} must return a bool")
        if not result:
            reason = f"condition_unmet: {arguments['path']} {name} 条件不成立。"
            if name == "not_contains":
                pos = text.index(value)
                start = text.rfind("\n", 0, pos) + 1
                line = text.count("\n", 0, pos) + 1
                sample = text[max(start, pos - 80):pos + 160].partition("\n")[0]
                reason += f" 第 {line} 行：{sample}"
            return reason
        versions = self._versions.get()
        if versions is not None and versions.setdefault(path, revision) != revision:
            raise CheckConflict(f"revision_conflict: {arguments['path']} 在两次检查之间已改变。")
        return ""

    @property
    def active(self):
        return bool(self._versions.get())

    def verify(self):
        """Check in the executor's write critical section, before logging a mutation."""
        for path, expected in (self._versions.get() or {}).items():
            if content_revision(read_optional_bytes(path)) != expected:
                raise CheckConflict(f"revision_conflict: {path} 在检查后已改变，须重新判断。")
