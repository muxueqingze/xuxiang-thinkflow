"""Deterministic normalization for proxy environment variables used by httpx."""
from __future__ import annotations

import ipaddress
import os


NO_PROXY_KEYS = ("NO_PROXY", "no_proxy")


def normalize_no_proxy(value: str, variable: str = "NO_PROXY") -> str:
    """Rewrite bracketed IPv6 NO_PROXY entries into the unbracketed form httpx accepts.

    Only entries matching ``[<valid IPv6>]`` are rewritten. Other entries (IPv4,
    domains, wildcards, unbracketed IPv6) are preserved in order. Bracketed
    entries that are not valid IPv6 fail with a diagnosable ValueError naming
    the variable and the original entry.
    """
    if not isinstance(value, str):
        raise ValueError(f"{variable} 须为文本")
    entries = []
    for raw in value.split(","):
        entry = raw.strip()
        if "[" in entry or "]" in entry:
            if entry.startswith("[") and entry.endswith("]") and len(entry) > 2:
                inner = entry[1:-1]
                try:
                    ipaddress.IPv6Address(inner)
                except ValueError:
                    raise ValueError(f"{variable} 条目 {entry!r} 不是合法的 IPv6 地址") from None
                entries.append(inner)
                continue
            raise ValueError(f"{variable} 条目 {entry!r} 含无法解析的方括号")
        entries.append(entry)
    return ",".join(entries)


def normalize_no_proxy_environment(env=None) -> bool:
    """Normalize NO_PROXY and no_proxy in ``env`` (default os.environ). Returns whether changed.

    Both variables are validated before either is written, so malformed input
    leaves the environment unchanged.
    """
    environment = os.environ if env is None else env
    updates = {}
    for variable in NO_PROXY_KEYS:
        if variable not in environment:
            continue
        original = environment[variable]
        normalized = normalize_no_proxy(original, variable)
        if normalized != original:
            updates[variable] = normalized
    for variable, normalized in updates.items():
        environment[variable] = normalized
    return bool(updates)
