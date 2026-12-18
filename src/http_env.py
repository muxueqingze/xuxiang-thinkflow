"""Validate NO_PROXY entries and build httpx clients without mutating os.environ."""
from __future__ import annotations

import ipaddress
import os

import httpx


NO_PROXY_KEYS = ("NO_PROXY", "no_proxy")
_ORIGINAL_ASYNC_CLIENT = httpx.AsyncClient
_ORIGINAL_CLIENT = httpx.Client


def _mount_key(entry: str) -> str:
    """Translate one validated NO_PROXY entry to the mount key httpx uses."""
    if "://" in entry:
        return entry
    if entry.startswith("[") and entry.endswith("]"):
        return f"all://{entry}"
    hostname = entry.split("/")[0]
    try:
        ipaddress.IPv4Address(hostname)
        return f"all://{entry}"
    except ValueError:
        pass
    try:
        ipaddress.IPv6Address(hostname)
        return f"all://[{entry}]"
    except ValueError:
        pass
    if entry.lower() == "localhost":
        return f"all://{entry}"
    return f"all://*{entry}"


def _validate_entry(entry: str, variable: str) -> None:
    if "://" in entry:
        try:
            httpx.URL(entry)
        except Exception:
            raise ValueError(f"{variable} 条目 {entry!r} 不是合法的 URL") from None
        return
    if "[" in entry or "]" in entry:
        if entry.startswith("[") and entry.endswith("]") and len(entry) > 2:
            inner = entry[1:-1]
            try:
                ipaddress.IPv6Address(inner)
            except ValueError:
                raise ValueError(f"{variable} 条目 {entry!r} 不是合法的 IPv6 地址") from None
            return
        raise ValueError(f"{variable} 条目 {entry!r} 含无法解析的方括号")


def normalize_no_proxy(value: str, variable: str = "NO_PROXY") -> str:
    """Validate NO_PROXY entries and preserve the original text unchanged.

    Httpx-valid entries (including ``http://[::1]:8787`` URLs) pass through as-is.
    Bare bracketed IPv6 entries such as ``[::1]`` are accepted too; they are
    translated into explicit client mounts when a client is constructed so
    httpx never parses the raw environment entry.
    """
    if not isinstance(value, str):
        raise ValueError(f"{variable} 须为文本")
    for raw in value.split(","):
        entry = raw.strip()
        if entry:
            _validate_entry(entry, variable)
    return value


def _collect_no_proxy(environment=None) -> list[tuple[str, str]]:
    environment = os.environ if environment is None else environment
    validated: dict[str, list[tuple[str, str]]] = {}
    for variable in NO_PROXY_KEYS:
        if variable not in environment:
            continue
        value = normalize_no_proxy(environment[variable], variable)
        validated[variable] = [(variable, entry) for entry in
                               (raw.strip() for raw in value.split(",")) if entry]
    # Both variables are validated above; urllib uses the lowercase variable when
    # it exists (even when empty) and falls back to the uppercase one otherwise.
    effective = "no_proxy" if "no_proxy" in environment else "NO_PROXY"
    return validated.get(effective, [])


def normalize_no_proxy_environment(env=None) -> bool:
    """Validate NO_PROXY/no_proxy in ``env`` without changing any value.

    Kept for callers that used the old normalizer; it now only validates.
    """
    _collect_no_proxy(env)
    return False


def _needs_explicit_mounts(entries: list[tuple[str, str]]) -> bool:
    return any(("[" in entry or "]" in entry) and "://" not in entry
               for _, entry in entries)


def _environment_mount_specs(environment, entries: list[tuple[str, str]]) -> dict[str, str | None]:
    if any(entry == "*" for _, entry in entries):
        return {}
    specs: dict[str, str | None] = {}
    proxy_info = getproxies()
    for scheme in ("http", "https", "all"):
        if proxy_info.get(scheme):
            hostname = proxy_info[scheme]
            specs[f"{scheme}://"] = hostname if "://" in hostname else f"http://{hostname}"
    for _, entry in entries:
        if entry != "*":
            specs[_mount_key(entry)] = None
    return specs


def getproxies() -> dict[str, str]:
    from urllib.request import getproxies as urllib_getproxies

    return urllib_getproxies()


def _safe_client(client_class, transport_class, kwargs):
    kwargs = dict(kwargs)
    entries = _collect_no_proxy()
    if (not _needs_explicit_mounts(entries) or kwargs.get("trust_env") is False
            or kwargs.get("transport") is not None or kwargs.get("proxy") is not None):
        return client_class(**kwargs)

    verify = kwargs.get("verify", True)
    cert = kwargs.get("cert")
    trust_env = kwargs.get("trust_env", True)
    http1 = kwargs.get("http1", True)
    http2 = kwargs.get("http2", False)
    limits = kwargs.get("limits") or httpx.Limits()

    def make_transport(proxy_url=None):
        options = dict(verify=verify, cert=cert, trust_env=trust_env,
                       http1=http1, http2=http2, limits=limits)
        if proxy_url is not None:
            options["proxy"] = httpx.Proxy(proxy_url)
        return transport_class(**options)

    mounts = {}
    for key, url in _environment_mount_specs(os.environ, entries).items():
        mounts[key] = None if url is None else make_transport(url)
    explicit_mounts = kwargs.pop("mounts", None)
    if explicit_mounts:
        mounts.update(explicit_mounts)
    kwargs["transport"] = make_transport()
    kwargs["mounts"] = mounts
    return client_class(**kwargs)


def safe_client(**kwargs) -> httpx.Client:
    """Construct an httpx.Client with sanitized NO_PROXY mounts, keeping os.environ intact."""
    _collect_no_proxy()
    if httpx.Client is not _ORIGINAL_CLIENT:
        return httpx.Client(**kwargs)
    return _safe_client(_ORIGINAL_CLIENT, httpx.HTTPTransport, kwargs)


def safe_async_client(**kwargs) -> httpx.AsyncClient:
    """Construct an httpx.AsyncClient with sanitized NO_PROXY mounts, keeping os.environ intact."""
    _collect_no_proxy()
    if httpx.AsyncClient is not _ORIGINAL_ASYNC_CLIENT:
        return httpx.AsyncClient(**kwargs)
    return _safe_client(_ORIGINAL_ASYNC_CLIENT, httpx.AsyncHTTPTransport, kwargs)
