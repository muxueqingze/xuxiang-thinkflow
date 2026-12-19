"""Keep HTTPX's proxy selection and transport defaults for bracketed IPv6 hosts."""

import httpx


class _IPv6NoProxy:
    def _get_proxy_map(self, *args, **kwargs):
        # HTTPX 0.27–0.29 treats NO_PROXY=[::1] as a domain and adds a wildcard.
        # Only correct bare [addr] entries. Leave URL and port matching to HTTPX.
        routes = {}
        for pattern, proxy in super()._get_proxy_map(*args, **kwargs).items():
            if proxy is None and pattern.startswith("all://*[") and pattern.endswith("]"):
                pattern = pattern.replace("*", "", 1)
            routes[pattern] = proxy
        return routes


class Client(_IPv6NoProxy, httpx.Client):
    pass


class AsyncClient(_IPv6NoProxy, httpx.AsyncClient):
    pass
