"""Bounded character reads and literal searches for original text."""
from __future__ import annotations

import json
from collections.abc import Iterable
from typing import TextIO


RECALL_PAGE_CHARS = 8000
RECALL_MAX_CHARS = 200_000
_CHUNK_SIZE = 64 * 1024


def primary_output(refs, prefix="") -> str:
    """Prefer diagnostics, then the original tool output. Inputs require an explicit name."""
    for channel in ("error", "stdout", "stderr", "result_content"):
        if prefix + channel in refs:
            return prefix + channel
    return ""


def _skip(source: TextIO, count: int):
    while count:
        chunk = source.read(min(count, _CHUNK_SIZE))
        if not chunk:
            raise ValueError("Original text is shorter than its recorded length")
        count -= len(chunk)


def _find(source: TextIO, query: str, offset: int) -> int:
    _skip(source, offset)
    position = offset
    tail = ""
    overlap = len(query) - 1
    while chunk := source.read(_CHUNK_SIZE):
        window = tail + chunk
        match = window.find(query)
        if match >= 0:
            return position - len(tail) + match
        position += len(chunk)
        tail = window[-overlap:] if overlap else ""
    return -1


def output_page(source: TextIO, total: int, offset: int, query: str) -> dict:
    """A bounded display page. Character positions count CR and LF separately."""
    if type(offset) is not int or not 0 <= offset <= total:
        raise ValueError(f"起点须在 0 到 {total} 之间。")
    if not isinstance(query, str) or len(query) > 2048:
        raise ValueError("查找内容最多 2048 个字符。")
    match = None
    start = offset
    if query:
        match = _find(source, query, offset)
        if match < 0:
            return dict(start=offset, end=offset, total=total, text="", match=-1, prev=0, next=None)
        start = max(0, match - 200)
        source.seek(0)
    _skip(source, start)
    text = source.read(min(RECALL_PAGE_CHARS, total - start))
    if match is not None and start > 0:
        boundary = text.find("\n", 0, match - start) + 1
        start += boundary
        text = text[boundary:]
    end = start + len(text)
    return dict(start=start, end=end, total=total, text=text, match=match,
                prev=max(0, start - RECALL_PAGE_CHARS) if start else None,
                next=end if end < total else None)


def _check_range(offset, limit, query):
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative character offset")
    if type(limit) is not int or not 1 <= limit <= RECALL_MAX_CHARS:
        raise ValueError(f"limit must be between 1 and {RECALL_MAX_CHARS} characters")
    if query is not None and (not isinstance(query, str) or not query):
        raise ValueError("query must be a non-empty literal string")


def recall_index(ref: str, rows: Iterable[str], offset: int, limit: int, query: str | None) -> str:
    """Page a filtered list without joining an entire long session in memory."""
    _check_range(offset, limit, query)
    position, end = 0, offset + limit
    chunks = []
    for row in rows:
        line = row + "\n"
        if position + len(line) > offset:
            chunks.append(line[max(0, offset - position):end - position])
        position += len(line)
        if position > end:
            break
    if position < offset:
        raise ValueError(f"offset exceeds {ref} index length {position}")
    if not position:
        return f"[No matching entries in {ref}]"
    hint = ""
    if position > end:
        literal = f" query={json.dumps(query, ensure_ascii=False)}" if query is not None else ""
        hint = f"\n[More: recall ref={ref}{literal} offset={end}]"
    return f"[Index {ref}; characters {offset}:{min(position, end)}]\n" + "".join(chunks) + hint


def recall_text(
    source: TextIO, total: int, ref: str, kind: str,
    offset: int, limit: int, query: str | None,
) -> str:
    """Read from a fresh stream; offsets count Unicode characters, including CRLF."""
    _check_range(offset, limit, query)
    if offset > total:
        raise ValueError(f"offset exceeds {kind} length {total}")

    title = {"request": "user request", "execution input": "frozen execution input", "output": "tool output"}[kind]
    if query is None:
        end = min(total, offset + limit)
        _skip(source, offset)
        text = source.read(end - offset)
        result = f"[Original {title} {ref}; characters {offset}:{end} of {total}]\n" + text
        if end < total:
            result += f"\n[More {kind} text: recall ref={ref} offset={end}]"
        return result

    match = _find(source, query, offset)
    quoted = json.dumps(query, ensure_ascii=False)
    if match < 0:
        return f"[No match for query={quoted} in {ref}; characters {offset}:{total} of {total}]"

    # Context before a hit must not displace the literal itself.
    start = max(0, match - min(200, limit // 4, max(0, limit - len(query))))
    source.seek(0)
    _skip(source, start)
    prefix = source.read(match - start)
    line_start = max(prefix.rfind("\n"), prefix.rfind("\r")) + 1
    start += line_start
    prefix = prefix[line_start:]
    text = prefix + source.read(limit - len(prefix))
    line_end = len(text)
    for newline in ("\r", "\n"):
        position = text.find(newline, len(prefix) + len(query))
        if position >= 0:
            line_end = min(line_end, position)
    text = text[:line_end]
    end = start + len(text)
    next_offset = match + len(query)
    return (
        f"[Original {title} {ref}; match at character {match}; characters {start}:{end} of {total}]\n"
        + text
        + f"\n[Continue search: recall ref={ref} offset={next_offset} query={quoted}]"
    )
