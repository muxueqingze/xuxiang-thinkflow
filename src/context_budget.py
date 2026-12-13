"""Estimate tokens from the compact UTF-8 representation of provider input."""

from __future__ import annotations

import json
from typing import Any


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
    """Estimate one retained message using the same bytes-per-token heuristic."""
    return _estimate_json_tokens(message)


def _estimate_json_tokens(value: Any) -> int:
    size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return (size + 3) // 4
