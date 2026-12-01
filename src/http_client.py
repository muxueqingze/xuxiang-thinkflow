"""HTTP 客户端构造 helpers。

httpx 默认读取环境代理变量（trust_env=True），并在构造 AsyncClient 时
急切解析 NO_PROXY 等条目；当条目畸形（例如某些容器/VM 环境里的
``[::1]``）时，构造期直接抛 httpx.InvalidURL，agent 还没发第一个
请求就崩溃。这里统一兜底：构造失败时退回 trust_env=False 重试，
保证 agent 在代理环境异常时仍能直连启动。
"""

import httpx


def make_async_client(**kwargs) -> httpx.AsyncClient:
    try:
        return httpx.AsyncClient(**kwargs)
    except (httpx.InvalidURL, ValueError):
        kwargs["trust_env"] = False
        return httpx.AsyncClient(**kwargs)


def make_sync_client(**kwargs) -> httpx.Client:
    try:
        return httpx.Client(**kwargs)
    except (httpx.InvalidURL, ValueError):
        kwargs["trust_env"] = False
        return httpx.Client(**kwargs)
