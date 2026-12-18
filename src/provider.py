"""
ThinkFlow Provider — API Provider 适配

P0 支持 Anthropic 和 OpenAI 兼容格式。
"""

from copy import copy
from dataclasses import dataclass, field, fields, replace
from typing import Optional, cast
from urllib.parse import urlsplit

import httpx


DEEPSEEK_EFFORTS = ("low", "high", "max")
OPENAI_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
DEEPSEEK_EFFORT_ALIASES = {"none": "off", "minimal": "low", "medium": "high", "xhigh": "high", "ultra": "max"}
ADAPTIVE_EFFORTS = ("low", "medium", "high", "max")
THINKING_MODES = ("disabled", "enabled", "adaptive")
_UNSET_THINKING_MODE = cast(str, object())
THINKING_PRESETS = [
    ("off", 0, "关闭手动思考预算"),
    ("light", 1024, "轻量思考"),
    ("medium", 4096, "中等思考"),
    ("deep", 8192, "深度思考"),
    ("max", 16384, "高预算思考"),
]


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


def _normalize_provider_settings(config) -> None:
    config.max_tokens = normalize_max_tokens(config.max_tokens)
    if config.thinking_mode is _UNSET_THINKING_MODE:
        # Legacy SDK callers selected manual Anthropic thinking by budget alone.
        config.thinking_mode = "enabled" if config.format == "anthropic" and config.thinking_budget > 0 else "disabled"
    if config.thinking_mode == "disabled":
        config.thinking_budget = 0
    validate_thinking_settings(config)
    if config.prompt_cache_key is not None and not isinstance(config.prompt_cache_key, str):
        raise ValueError('prompt_cache_key must be a string or null')
    if type(config.anthropic_prompt_cache) is not bool:
        raise ValueError('anthropic_prompt_cache must be boolean')


def prompt_cache_options(config, provider_format: str) -> dict:
    if provider_format == 'openai' and config.prompt_cache_key and config.prompt_cache_key.strip():
        return {'prompt_cache_key': config.prompt_cache_key}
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
    thinking_mode: str = _UNSET_THINKING_MODE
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
        _normalize_provider_settings(self)


# Command-line selection keeps the active object and its full profile list.
_PROFILE_OPTIONS = tuple(f.name for f in fields(ProviderProfileConfig) if f.name not in {"name", "models"})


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
    thinking_mode: str = _UNSET_THINKING_MODE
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
        _normalize_provider_settings(self)

    def as_profile(self, name: str) -> ProviderProfileConfig:
        return ProviderProfileConfig(name=name, models=list(self.available_models),
                                     **{key: copy(getattr(self, key)) for key in _PROFILE_OPTIONS})

    def update_catalog(self, profile: ProviderProfileConfig, models: list[str], source: str) -> None:
        profile.models, profile.model_source = list(models), source
        self.available_models, self.model_source = list(models), source

    def select_profile(self, profile: ProviderProfileConfig, model: str) -> None:
        # Revalidate mutable profile settings before changing the live connection.
        profile = replace(profile)
        self.profile_name = profile.name
        self.available_models = list(profile.models)
        for key in _PROFILE_OPTIONS:
            setattr(self, key, copy(getattr(profile, key)))
        self.model = model


def request_path(config: ProviderConfig | dict, provider_format: Optional[str] = None) -> str:
    """Resolve the inference path relative to the configured HTTP client base."""
    if isinstance(config, dict):  # Desktop connection probe uses the saved settings.
        base, path, protocol = config['base_url'], config.get('api_path'), config.get('provider')
    else:
        base, path, protocol = config.base_url, config.api_path, config.format
    if path:
        return path
    suffix = '/messages' if (provider_format or protocol) == 'anthropic' else '/chat/completions'
    return suffix if urlsplit(base).path.rstrip('/').endswith('/v1') else '/v1' + suffix


def request_headers(protocol: str, api_key: str) -> dict:
    headers = {"content-type": "application/json"}
    if protocol == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        if api_key:
            headers["x-api-key"] = api_key
    elif api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def stream_body(config: ProviderConfig, protocol: str, messages: list[dict], system: str,
                tools: list[dict] | None) -> dict:
    """Assemble a request from already projected history, without mutating it."""
    body = {
        "model": config.model,
        **output_budget_options(config, protocol),
        **prompt_cache_options(config, protocol),
        "messages": messages,
        "stream": True,
    }
    if protocol == "anthropic":
        body.update(anthropic_thinking_options(config))
        if tools:
            body["tools"] = tools
        if system:
            body["system"] = system
        return body

    body.update(openai_thinking_options(config))
    deepseek = is_deepseek(config)
    if deepseek:
        # Old snapshots and cross-provider messages may have no compatible reasoning.
        messages = [({**m, "reasoning_content": m.get("reasoning_content", "")} if m.get("role") == "assistant" else m)
                    for m in messages]
    if system:
        messages = [{"role": "system", "content": system}, *messages]
    body["messages"] = messages
    if config.stream_options_include_usage:
        body["stream_options"] = {"include_usage": True}
    if tools and config.enable_native_tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    elif deepseek:
        body["tool_choice"] = "none"
    return body


class _StreamProvider:
    protocol: str

    def __init__(self, config: ProviderConfig):
        self.config = config
        self.client = httpx.AsyncClient(
            base_url=config.base_url, headers=request_headers(self.protocol, config.api_key),
            timeout=httpx.Timeout(300.0, connect=30.0),
        )

    async def stream_create(self, messages: list[dict], system: str,
                            tools: list[dict] | None = None) -> httpx.Response:
        body = stream_body(self.config, self.protocol, messages, system, tools)
        request = self.client.build_request("POST", request_path(self.config, self.protocol), json=body)
        return await self.client.send(request, stream=True)

    async def close(self):
        await self.client.aclose()


class AnthropicProvider(_StreamProvider):
    protocol = "anthropic"


class OpenAIProvider(_StreamProvider):
    protocol = "openai"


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


def thinking_choices(config: ProviderConfig) -> list[str | int]:
    """Values selectable for this endpoint, including a custom active budget."""
    kind = thinking_kind(config)
    if kind == "anthropic":
        choices = [n for _, n, _ in THINKING_PRESETS if not n or config.max_tokens and n < config.max_tokens]
        if config.thinking_budget not in choices:
            choices.append(config.thinking_budget)
        choices.extend(f"adaptive:{effort}" for effort in ADAPTIVE_EFFORTS)
        return choices
    return ["off", *DEEPSEEK_EFFORTS] if kind == "deepseek" else ["default", *OPENAI_EFFORTS]


def thinking_setting(config: ProviderConfig) -> str | int:
    """Return the budget or effort that applies to the selected wire format."""
    kind = thinking_kind(config)
    if kind == "anthropic":
        if config.thinking_mode == "disabled":
            return 0
        if config.thinking_mode == "adaptive":
            return normalize_thinking_effort(config.reasoning_effort)
        return config.thinking_budget
    if kind == "deepseek":
        if config.thinking_mode == "disabled":
            return "off"
        return DEEPSEEK_EFFORT_ALIASES.get(config.reasoning_effort, config.reasoning_effort)
    return config.reasoning_effort if config.thinking_mode == "enabled" else "default"


def thinking_label(config: ProviderConfig) -> str:
    setting = thinking_setting(config)
    if thinking_kind(config) == "anthropic" and config.thinking_mode == "adaptive":
        return f"adaptive · {setting}"
    if setting == 0 or setting == "off":
        return "关闭"
    if setting == "default":
        return "模型默认"
    if isinstance(setting, int):
        return f"{setting:,} tokens"
    return setting


def normalize_thinking_effort(value) -> str:
    effort = str(value or "").strip().lower()
    if effort not in ADAPTIVE_EFFORTS:
        raise ValueError("Anthropic adaptive 思考强度须为 " + "/".join(ADAPTIVE_EFFORTS))
    return effort


def validate_thinking_effort(config: ProviderConfig) -> None:
    normalize_thinking_effort(config.reasoning_effort)


def validate_thinking_settings(config) -> None:
    if config.thinking_mode not in THINKING_MODES:
        raise ValueError("thinking_mode 须为 disabled、enabled 或 adaptive")
    if config.thinking_mode == "adaptive":
        if config.format != "anthropic":
            raise ValueError("thinking_mode=adaptive 仅支持 anthropic 协议")
        validate_thinking_effort(config)


def validate_thinking_budget(config: ProviderConfig, budget: int) -> None:
    if budget == 0:
        return
    if budget < 1024:
        raise ValueError("Anthropic 思考预算至少为 1024 tokens，关闭时使用 0")
    if config.max_tokens is None or budget >= config.max_tokens:
        raise ValueError("Anthropic 思考预算必须小于 max_tokens")


def anthropic_thinking_options(config: ProviderConfig) -> dict:
    if config.format != "anthropic":
        raise ValueError("Anthropic thinking options require anthropic format")
    if config.thinking_mode == "disabled":
        return {}
    if config.thinking_mode == "adaptive":
        effort = normalize_thinking_effort(config.reasoning_effort)
        return {"thinking": {"type": "adaptive"}, "output_config": {"effort": effort}}
    budget = config.thinking_budget
    validate_thinking_budget(config, budget)
    return {"thinking": {"type": "enabled", "budget_tokens": budget}} if budget else {}


def openai_thinking_options(config: ProviderConfig) -> dict:
    mode = config.thinking_mode
    effort = config.reasoning_effort
    if mode == "enabled" and is_deepseek(config):
        effort = DEEPSEEK_EFFORT_ALIASES.get(effort, effort)
        if effort == "off":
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
