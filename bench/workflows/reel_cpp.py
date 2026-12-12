"""Restricted C++20 translation units for the offline reel benchmark."""
from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory


class Rejected(ValueError):
    """The submitted project is outside the public source contract."""


_SIGNATURES = {
    "ticks": "elapsed, step",
    "cycle": "tick, count",
    "bounce": "tick, count, hold",
    "sample": "first, last, tick, hold",
    "preview": "first, last, ms, step, hold",
    "joinAt": "a0, a1, b0, b1, tick, overlap",
    "play": "a0, a1, b0, b1, ms, step, overlap",
}
HEADERS = {"clock.hpp": ("ticks", "cycle"), "strip.hpp": ("sample", "preview"),
           "stitch.hpp": ("joinAt", "play")}
_LIMIT = 8192


def signature(name):
    return f"constexpr int {name}(int " + _SIGNATURES[name].replace(", ", ", int ") + ")"


def wrapper(name, stage):
    if name == "preview":
        tick = "ticks(ms, step) - 1" if stage >= 3 else "ticks(ms, step)"
        call = f"sample(first, last, {tick}, hold)"
    else:
        tick = "ticks(ms, step) - 2" if stage >= 5 else "ticks(ms, step)"
        call = f"joinAt(a0, a1, b0, b1, {tick}, overlap)"
    return signature(name) + " {\n    return " + call + ";\n}\n"


# An explicit token set, no arbitrary C++ top-level fragments. Reject alternate
# directive spellings and line splicing before discarding comments.
_TOKEN = re.compile(
    r"//[^\n]*|/\*.*?\*/|[ \t\n]+|[a-zA-Z][a-zA-Z0-9_]*|[0-9]{1,9}\b|"
    r"&&|\|\||==|!=|<=|>=|[+\-*/%]=|\+\+|--|[{}(),;?:+*/%!=<>-]", re.DOTALL | re.ASCII)
_WORDS = {"int", "bool", "auto", "const", "constexpr", "true", "false", "if", "else", "return"}


def _tokens(source, offsets=None):
    if any(x in source for x in ("#", "\\", "%:", "<:", ":>", "<%", "%>", "??", "\0")):
        raise Rejected("头文件不能含预处理指令、反斜杠或替代标点。")
    pos, result = 0, []
    while pos < len(source):
        match = _TOKEN.match(source, pos)
        if match is None:
            raise Rejected(f"第 {source.count(chr(10), 0, pos) + 1} 行含不支持的字符或字面量。")
        pos = match.end()
        token = match[0]
        if not token.isspace() and not token.startswith(("//", "/*")):
            result.append(token)
            if offsets is not None:
                offsets.append(match.start())
    return tuple(result)


def _body(name, body, earlier):
    names = set(_SIGNATURES[name].split(", "))
    calls = set()
    for i, token in enumerate(body):
        if not token.isidentifier():
            continue
        before = body[i - 1] if i else ""
        after = body[i + 1] if i + 1 < len(body) else ""
        if after == "(":
            if token in earlier:
                calls.add(token)
            elif token not in {"if", "return", "int", "bool"}:
                raise Rejected(f"{name} 只能调用已在前面定义的项目函数。")
        elif before in {"int", "bool", "auto"} or (before == "," and after == "="):
            names.add(token)
        elif token not in _WORDS and token not in names:
            raise Rejected(f"{name} 中的 {token[:32]} 未声明或不在整数算法范围内。")
    return calls


def validate(headers, stage):
    """Return comparable function bodies without evaluating model expressions."""
    functions = {}
    for path, original in HEADERS.items():
        expected = original + (("bounce",) if path == "clock.hpp" and stage >= 3 else ())
        try:
            tokens = _tokens(headers[path].decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n"))
            pos = 0
            for name in expected:
                head = _tokens(signature(name) + " {")
                if tokens[pos:pos + len(head)] != head:
                    raise Rejected(f"请按顺序保留声明 {signature(name)}。")
                start = pos
                pos += len(head)
                depth = 1
                while pos < len(tokens) and depth:
                    depth += (tokens[pos] == "{") - (tokens[pos] == "}")
                    pos += 1
                if depth:
                    raise Rejected(f"{name} 缺少结束花括号。")
                body = tokens[start:pos]
                calls = _body(name, body[len(head):-1], functions)
                if name in ("preview", "play") and body != _tokens(wrapper(name, stage)):
                    raise Rejected(f"{name} 是同事维护的入口，请保留本轮收到的实现。")
                if name == "sample" and stage >= 3 and "bounce" not in calls:
                    raise Rejected("请从 sample 直接调用 clock.hpp 里的 bounce。")
                functions[name] = body
            if pos != len(tokens):
                raise Rejected("文件中只能含指定的函数。")
        except UnicodeError as exc:
            raise Rejected(f"{path} 请使用 UTF-8。") from exc
        except Rejected as exc:
            raise Rejected(f"{path} {exc}") from exc
    return functions


def read_header(path):
    if not path.is_file() or path.is_symlink() or path.is_junction():
        raise Rejected(f"缺少普通文件 {path.name}。")
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise Rejected(f"{path.name} 超过 8 KiB。")
    return data


def update_wrapper(path, name, stage):
    """The last function is maintained by the editor team, not the algorithm author."""
    offsets = []
    try:
        source = read_header(path).decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        tokens = _tokens(source, offsets)
    except (Rejected, UnicodeError):
        return  # Don't overwrite a malformed prior submission.
    start = next((offsets[i] for i in range(len(tokens)) if tokens[i:i + 3] == ("constexpr", "int", name)), None)
    if start is not None:
        path.write_bytes((source[:start] + wrapper(name, stage)).encode())


def _clang(executable, headers, unit):
    with TemporaryDirectory(prefix="reel-compile-") as temp:
        root = Path(temp).resolve()
        for path, data in headers.items():
            (root / path).write_bytes(data)
        (root / "check.cpp").write_bytes(unit.encode())
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update({k: str(root) for k in ("TMP", "TEMP", "TMPDIR", "HOME", "USERPROFILE")})
        try:
            result = subprocess.run(
                [str(executable), "-std=c++20", "-fsyntax-only", "-nostdinc", "-nostdinc++", "check.cpp"],
                cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=8,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except subprocess.TimeoutExpired:
            return "timeout"
        if result.returncode:
            return result.stderr.decode("utf-8", "replace") or "error"
        return ""


@lru_cache(maxsize=1)
def compiler():
    path = shutil.which("clang++")
    if not path or _clang(Path(path).resolve(), {}, "static_assert(__cplusplus >= 202002L);\n"):
        raise RuntimeError("reel 需要可用的 clang++ 和 C++20 语法检查。")
    return Path(path).resolve()


def call(name, args):
    return name + "(" + ", ".join(map(str, args)) + ")"


class Project:
    """An immutable source snapshot with host-owned includes and assertion expressions."""

    def __init__(self, work, stage, guide):
        if {p.name for p in work.iterdir()} != set(HEADERS) | {"README.md"}:
            raise Rejected("仅保留 README.md 及三个指定头文件。")
        if read_header(work / "README.md") != guide:
            raise Rejected("请保留 README.md 原文。")
        self.headers = {name: read_header(work / name) for name in HEADERS}
        self.functions = validate(self.headers, stage)

    def check(self, cases=()):
        lines = [f'#include "{path}"' for path in HEADERS]
        for i, (name, args, value) in enumerate(cases):
            lines.append(f'static_assert({call(name, args)} == {value}, "reel_case_{i}");')
        return _clang(compiler(), self.headers, "\n".join(lines) + "\n")
