"""
ThinkFlow Provider — API Provider 适配

P0 支持 Anthropic 和 OpenAI 兼容格式。
"""

from dataclasses import dataclass, field
import hashlib
from typing import Optional
from urllib.parse import urlsplit

import httpx


DEEPSEEK_EFFORTS = ("low", "high", "max")
OPENAI_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
DEEPSEEK_EFFORT_ALIASES = {"minimal": "low", "medium": "high", "xhigh": "high", "ultra": "max"}


def normalize_max_tokens(value) -> Optional[int]:
    """None/zero delegate the output budget to the provider; negatives are invalid."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("max_tokens must be a non-negative integer or null")
    try:
        budget = int(value)
    except ValueError as exc:
        raise ValueError("max_tokens must be a non-negative integer or null") from exc
    if budget < 0:
        raise ValueError("max_tokens must be a non-negative integer or null")
    return budget or None


def output_budget_options(config, provider_format: Optional[str] = None) -> dict:
    budget = normalize_max_tokens(config.max_tokens)
    if budget is None:
        if (provider_format or config.format) == "anthropic":
            raise ValueError("Anthropic requires an explicit positive max_tokens; no unlimited output mode is available")
        return {}
    return {"max_tokens": budget}


def validate_prompt_cache_settings(config) -> None:
    if config.prompt_cache_key is not None and not isinstance(config.prompt_cache_key, str):
        raise ValueError('prompt_cache_key must be a string or null')
    if type(config.anthropic_prompt_cache) is not bool:
        raise ValueError('anthropic_prompt_cache must be boolean')


def _is_official_openai_endpoint(base_url: str) -> bool:
    """True only for OpenAI-operated hosts, where prompt_cache_key is a
    first-party field. Third-party OpenAI-compatible gateways stay untouched:
    they may reject fields they do not know. Regional data-residency hosts
    (eu.api.openai.com) count; for Azure only the newer unified /openai/v1
    shape carries the field, versioned Chat Completions deployments
    (api-version=...) reject it as an unknown argument."""
    parts = urlsplit(base_url or '')
    host = (parts.hostname or '').lower()
    if host == 'api.openai.com' or host.endswith('.api.openai.com'):
        return True
    if host.endswith('.openai.azure.com'):
        return '/openai/v1' in parts.path.lower()
    return False


def _derived_prompt_cache_key(config) -> str:
    """Stable per-endpoint-and-model routing key, derived when the user has
    not configured one. Stable across sessions so repeated runs keep landing
    on the same cache shard for the same conversation prefix. The endpoint is
    normalized the same way host matching is (case, trailing slash), so
    spelling variants of one endpoint share a key instead of fragmenting."""
    parts = urlsplit(config.base_url or '')
    origin = f"{parts.scheme.lower()}://{(parts.hostname or '').lower()}"
    if parts.port:
        origin += f":{parts.port}"
    # Canonicalize equivalent API roots: api.openai.com and api.openai.com/v1
    # both reach /v1/chat/completions, so they must hash to the same key.
    path = parts.path.rstrip('/')
    if path.endswith('/v1'):
        path = path[:-3]
    origin += path
    material = f"{origin}\n{config.model or ''}"
    return 'thinkflow-' + hashlib.sha256(material.encode('utf-8')).hexdigest()[:24]


def prompt_cache_options(config, provider_format: str) -> dict:
    if provider_format == 'openai':
        key = config.prompt_cache_key
        if key and key.strip():
            return {'prompt_cache_key': key}
        # None means "never configured": on OpenAI's own endpoint, supply the
        # derived key so GPT workloads get cache routing without opt-in
        # archaeology. An explicit empty string is a deliberate clear and
        # keeps the field off the wire, as does any non-official endpoint.
        if key is None and _is_official_openai_endpoint(config.base_url):
            return {'prompt_cache_key': _derived_prompt_cache_key(config)}
    if provider_format == 'anthropic' and config.anthropic_prompt_cache is True:
        return {'cache_control': {'type': 'ephemeral'}}
    return {}


@dataclass
class ProviderProfileConfig:
    """Named provider profile summary used by runtime model switching."""
    name: str = ""
    format: str = "openai"
    base_url: str = ""
    api_path: str = ""
    api_key: str = ""
    model: str = ""
    thinking_budget: int = 0
    thinking_mode: str = "disabled"
    reasoning_effort: str = "high"
    max_tokens: Optional[int] = None
    stream_options_include_usage: bool = False
    enable_native_tools: bool = True
    native_tools: list[str] = field(default_factory=list)
    disabled_native_tools: list[str] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    model_source: str = ""
    model_discovery_enabled: bool = False
    model_discovery_path: str = ""
    prompt_cache_key: str | None = None
    anthropic_prompt_cache: bool = False

    def __post_init__(self):
        self.max_tokens = normalize_max_tokens(self.max_tokens)
        validate_prompt_cache_settings(self)


@dataclass
class ProviderConfig:
    """Provider 配置"""
    profile_name: str = ""
    base_url: str = ""
    api_path: str = ""
    api_key: str = ""
    model: str = ""
    format: str = "openai"  # "anthropic" or "openai"
    thinking_budget: int = 0  # provider-specific thinking budget, disabled by default
    thinking_mode: str = "disabled"
    reasoning_effort: str = "high"
    max_tokens: Optional[int] = None
    stream_options_include_usage: bool = False
    enable_native_tools: bool = True
    native_tools: list[str] = field(default_factory=list)
    disabled_native_tools: list[str] = field(default_factory=list)
    available_models: list[str] = field(default_factory=list)
    model_source: str = ""
    model_discovery_enabled: bool = False
    model_discovery_path: str = ""
    provider_profiles: list[ProviderProfileConfig] = field(default_factory=list)
    prompt_cache_key: str | None = None
    anthropic_prompt_cache: bool = False

    def __post_init__(self):
        self.max_tokens = normalize_max_tokens(self.max_tokens)
        validate_prompt_cache_settings(self)


class AnthropicProvider:
    """Anthropic API 适配"""

    def __init__(self, config: ProviderConfig):
        self.config = config
        self.client = httpx.AsyncClient(
            base_url=config.base_url,
            headers={
                "x-api-key": config.api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            timeout=httpx.Timeout(300.0, connect=30.0),
        )

    async def stream_create(
        self,
        messages: list[dict],
        system: str,
        tools: Optional[list[dict]] = None,
    ) -> httpx.Response:
        """创建流式请求，返回 httpx Response（用于流式读取）。"""
        body = {
            "model": self.config.model,
            **output_budget_options(self.config, "anthropic"),
            **prompt_cache_options(self.config, "anthropic"),
            "messages": messages,
            "stream": True,
        }

        body.update(anthropic_thinking_options(self.config))

        if system:
            body["system"] = system

        if tools:
            body["tools"] = tools

        return await self.client.send(
            self.client.build_request(
                "POST",
                self.config.api_path or "/v1/messages",
                json=body,
            ),
            stream=True,
        )

    async def close(self):
        await self.client.aclose()


class OpenAIProvider:
    """OpenAI 兼容 API 适配（也适用于 fake-z 等代理）"""

    def __init__(self, config: ProviderConfig):
        self.config = config
        self.client = httpx.AsyncClient(
            base_url=config.base_url,
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "content-type": "application/json",
            },
            timeout=httpx.Timeout(300.0, connect=30.0),
        )

    async def stream_create(
        self,
        messages: list[dict],
        system: str,
        tools: Optional[list[dict]] = None,
    ) -> httpx.Response:
        """创建流式请求。"""
        # OpenAI 格式：system 放 messages 开头
        full_messages = []
        if system:
            full_messages.append({"role": "system", "content": system})
        full_messages.extend(messages)

        body = {
            "model": self.config.model,
            **output_budget_options(self.config, "openai"),
            **prompt_cache_options(self.config, "openai"),
            "messages": full_messages,
            "stream": True,
        }

        body.update(openai_thinking_options(self.config))

        if self.config.stream_options_include_usage:
            body["stream_options"] = {"include_usage": True}

        if tools and self.config.enable_native_tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        elif is_deepseek(self.config):
            body["tool_choice"] = "none"

        return await self.client.send(
            self.client.build_request(
                "POST",
                self.config.api_path or "/v1/chat/completions",
                json=body,
            ),
            stream=True,
        )

    async def close(self):
        await self.client.aclose()


def create_provider(config: ProviderConfig):
    """根据 format 创建 provider。"""
    if config.format == "anthropic":
        return AnthropicProvider(config)
    elif config.format == "openai":
        return OpenAIProvider(config)
    else:
        raise ValueError(f"未知 format: {config.format}")


def _is_deepseek_endpoint(config: ProviderConfig) -> bool:
    return urlsplit(config.base_url).hostname == 'api.deepseek.com'


def is_deepseek(config: ProviderConfig) -> bool:
    model = config.model.rsplit('/', 1)[-1].lower()
    return _is_deepseek_endpoint(config) or model == 'deepseek' or model.startswith('deepseek-')


def thinking_kind(config: ProviderConfig) -> str:
    if config.format == "anthropic":
        return "anthropic"
    return "deepseek" if is_deepseek(config) else "openai"


def thinking_setting(config: ProviderConfig) -> str | int:
    """Return the budget or effort that applies to the selected wire format."""
    kind = thinking_kind(config)
    if kind == "anthropic":
        return config.thinking_budget
    if kind == "deepseek":
        if config.thinking_mode == "disabled":
            return "off"
        if config.thinking_mode != "enabled":
            return config.thinking_mode
        effort = DEEPSEEK_EFFORT_ALIASES.get(config.reasoning_effort, config.reasoning_effort)
        return "off" if effort == "none" else effort
    return config.reasoning_effort if config.thinking_mode == "enabled" else "default"


def thinking_label(config: ProviderConfig) -> str:
    setting = thinking_setting(config)
    if setting == 0 or setting == "off":
        return "关闭"
    if setting == "default":
        return "模型默认"
    if isinstance(setting, int):
        return f"{setting:,} tokens"
    return setting


def validate_thinking_budget(config: ProviderConfig, budget: int) -> None:
    if budget == 0:
        return
    if budget < 1024:
        raise ValueError("Anthropic 思考预算至少为 1024 tokens，关闭时使用 0")
    if config.max_tokens is None or budget >= config.max_tokens:
        raise ValueError("Anthropic 思考预算必须小于 max_tokens")


def anthropic_thinking_options(config: ProviderConfig) -> dict:
    budget = config.thinking_budget
    validate_thinking_budget(config, budget)
    return {"thinking": {"type": "enabled", "budget_tokens": budget}} if budget else {}


def openai_thinking_options(config: ProviderConfig) -> dict:
    mode = config.thinking_mode
    effort = config.reasoning_effort
    if mode == "enabled" and is_deepseek(config):
        effort = DEEPSEEK_EFFORT_ALIASES.get(effort, effort)
        if effort == "none":
            mode = "disabled"
    if _is_deepseek_endpoint(config):
        options = {"thinking": {"type": mode}}
    else:
        options = {}
    if mode == "enabled":
        options["reasoning_effort"] = effort
    elif mode == "disabled" and is_deepseek(config) and not _is_deepseek_endpoint(config):
        options["reasoning_effort"] = "none"
    return options
