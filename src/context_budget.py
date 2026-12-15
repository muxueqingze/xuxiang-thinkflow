"""Estimate tokens from the compact UTF-8 representation of provider input."""

from __future__ import annotations

import json
from typing import Any

# CJK text is ~1 token per character; UTF-8 bytes/4 underestimates it by ~25%.
_CJK_RANGES = (
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0x3040, 0x30FF),
    (0xAC00, 0xD7AF),
)


def _is_cjk(character: str) -> bool:
    code = ord(character)
    return any(low <= code <= high for low, high in _CJK_RANGES)


def clip_excerpt(text: str, max_chars: int, *, label: str = "THINKFLOW") -> str:
    """Keep both ends within the cap, counting the separator. Zero is unlimited."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    marker = f"\n...[{label} CLIPPED {{}} CHARS]...\n" if label else " ...[clipped]... "
    # Reserve enough digits for the original length. Never slice with -0.
    room = max_chars - len(marker.format(len(text)))
    if room < 2:
        return text[:max_chars]
    head = min(max_chars // 2, room - 1)
    return text[:head] + marker.format(len(text) - room) + text[-(room - head):]


def estimate_request_tokens(body: dict[str, Any]) -> int:
    """Estimate tokens for the input fields in a request, excluding generation options."""
    inputs = {key: body[key] for key in ("messages", "system", "tools") if key in body}
    return _estimate_json_tokens(inputs)


def estimate_message_tokens(message: dict[str, Any]) -> int:
    """Estimate one retained message; CJK characters count as one token each."""
    return _estimate_json_tokens(message)


def _estimate_json_tokens(value: Any) -> int:
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    cjk_chars = 0
    other_bytes = 0
    for character in serialized:
        if _is_cjk(character):
            cjk_chars += 1
        else:
            other_bytes += len(character.encode("utf-8"))
    return cjk_chars + (other_bytes + 3) // 4
