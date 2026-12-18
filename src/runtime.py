"""Public runtime assembly: shared by CLI, desktop and embedded hosts."""
from copy import deepcopy
from dataclasses import asdict
import os
from .agent_loop import AgentConfig, AgentLoop, RUN_LIMIT_FIELDS
from .compaction import CompactionConfig
from .configuration import migrate_legacy_thinking_settings, validate_runtime_settings
from .interfaces import InterfaceConfig
from .model_registry import PROFILE_FIELDS, as_mapping, choose_model, config_list, merge_active_provider
from .prompts import BUILTIN_SYSTEM_PROMPT
from .provider import ProviderConfig, ProviderProfileConfig
from .runtime_context import WORKSPACE_CONTEXT_FILENAMES, build_context_prompt
from .security import SecurityPolicy, normalize_security_profile
from .skills import SkillConfig


def _context_options(config: dict) -> dict:
    """Normalize both prompt inputs and the effective configuration shown by the CLI."""
    context = config.get("context") or {}
    return {**context, "enabled": context.get("enabled", True), "files": config_list(context.get("files")),
            "max_chars": int(context.get("max_chars", 80_000))}


def resolve_system_prompt(
    config: dict,
    system_prompt_path: str = None,
    use_builtin: bool = False,
    disable_system_prompt: bool = False,
    cwd: str = ".",
) -> str:
    """Resolve optional engineering/user guidance and workspace context.

    AgentLoop injects its own protocol independently. Custom content replaces
    only the recommended engineering guidance, never the execution contract.
    """
    disabled = disable_system_prompt or bool(config.get("disable_system_prompt", False))
    parts = []
    if not disabled:
        if system_prompt_path:
            with open(system_prompt_path, "r", encoding="utf-8") as f:
                parts.append(f.read())
        elif config.get("system_prompt"):
            parts.append(str(config["system_prompt"]))
        elif use_builtin or config.get("use_builtin_system_prompt", True):
            parts.append(BUILTIN_SYSTEM_PROMPT)

    context_config = _context_options(config)
    if context_config["enabled"]:
        context_text = build_context_prompt(
            cwd,
            extra_paths=context_config["files"],
            max_chars=context_config["max_chars"],
        )
        if context_text:
            parts.append(context_text)

    return "\n\n".join(part for part in parts if part and part.strip())


def _runtime_provider_config(config: dict) -> dict:
    """SDK callers can supply raw profiles or the resolved CLI configuration."""
    if not config.get("providers"):
        return config
    merged = merge_active_provider(config)
    if "_provider_defaults" in config or "_provider_defaults" not in merged:
        return merged
    profile = as_mapping(config["providers"][str(config["active_provider"])])
    # Preserve explicit flat SDK settings, including a host clearing a tool list.
    # Resolve connection fields together. A profile's empty tool lists clear defaults.
    for key in config:
        if key in ("provider", "base_url", "api_path", "api_key"):
            continue
        if key in ("native_tools", "disabled_native_tools") and profile.get(key) == []:
            continue
        merged[key] = config[key]
    return merged


def _provider_options(config: dict, available: list[str], default_preference=None) -> dict:
    """Shared settings for the live connection and switchable profiles."""
    config = migrate_legacy_thinking_settings(config)
    discovery = as_mapping(config.get("model_discovery"))
    model = str(config.get("model") or "")
    if available and model.lower() == "auto":
        model = choose_model(available, config_list(config.get("model_preference") or default_preference))
    return dict(
        format=str(config.get("provider") or "openai"),
        base_url=str(config.get("base_url") or ""),
        api_path=str(config.get("api_path") or ""),
        api_key=str(config.get("api_key") or ""),
        model=model,
        thinking_budget=int(config.get("thinking_budget") or 0),
        thinking_mode=config.get("thinking_mode", "disabled"),
        reasoning_effort=config.get("reasoning_effort", "high"),
        max_tokens=config.get("max_tokens"),
        prompt_cache_key=config.get("prompt_cache_key"),
        anthropic_prompt_cache=config.get("anthropic_prompt_cache", False),
        stream_options_include_usage=bool(config.get("stream_options_include_usage")),
        enable_native_tools=bool(config.get("enable_native_tools")),
        native_tools=config_list(config.get("native_tools")),
        disabled_native_tools=config_list(config.get("disabled_native_tools")),
        model_discovery_enabled=bool(discovery.get("enabled")),
        model_discovery_path=str(discovery.get("path") or ""),
    )


def build_provider_profiles(config: dict) -> list[ProviderProfileConfig]:
    return _provider_profiles(_runtime_provider_config(config))


def _provider_profiles(config: dict) -> list[ProviderProfileConfig]:
    providers = as_mapping(config.get("providers"))
    active = str(config.get("active_provider") or "")
    models = config_list(config.get("_resolved_models") or config.get("models"))
    source = str(config.get("_resolved_model_source") or "configured")
    if not providers:
        return [ProviderProfileConfig(name=active or "default", models=models, model_source=source,
                                      **_provider_options(config, models))]

    defaults = config.get("_provider_defaults", config)
    profiles = []
    for name, raw in providers.items():
        profile = as_mapping(raw).copy()
        available = config_list(profile.get("models"))
        if str(name) == active:
            # An explicit empty list or null can clear an inherited option.
            for key in PROFILE_FIELDS:
                if key not in config or key in ("models", "model_preference"):
                    continue
                if key in ("api_key", "max_tokens", "native_tools", "disabled_native_tools",
                           "prompt_cache_key", "anthropic_prompt_cache") or config[key] not in ("", None, [], {}):
                    profile[key] = config[key]
            available = models or available
        else:
            profile.setdefault("provider", defaults.get("provider"))
            if not profile.get("api_key"):
                profile["api_key"] = defaults.get("api_key")
            for key in ("native_tools", "disabled_native_tools"):
                profile.setdefault(key, defaults.get(key))
        options = _provider_options(profile, available, defaults.get("model_preference"))
        profiles.append(ProviderProfileConfig(name=str(name), models=available,
                                              model_source=source if str(name) == active else "configured",
                                              **options))
    return profiles


def build_agent_config(config: dict, system_prompt: str | None = None, cwd: str = None) -> AgentConfig:
    config = migrate_legacy_thinking_settings(_runtime_provider_config(config))
    validate_runtime_settings(config)
    effective_cwd = os.path.abspath(os.path.expanduser(cwd or config.get("cwd", ".")))
    if system_prompt is None:
        system_prompt = resolve_system_prompt(config, cwd=effective_cwd)
    models = config_list(config.get("_resolved_models") or config.get("models"))
    provider_config = ProviderConfig(
        profile_name=str(config.get("active_provider") or ""),
        available_models=models,
        model_source=config.get("_resolved_model_source", ""),
        provider_profiles=_provider_profiles(config),
        **_provider_options(config, models),
    )

    return AgentConfig(
        provider=provider_config,
        system_prompt=system_prompt,
        cwd=effective_cwd,
        verbose=config.get("verbose", False),
        max_read_chars=config.get("max_read_chars", 200_000),
        security=SecurityPolicy.from_config(config, effective_cwd),
        compaction=CompactionConfig.from_config(config),
        interfaces=InterfaceConfig.from_config(config),
        skills=SkillConfig.from_config(config),
        allow_legacy_tool_tags=bool((config.get("tool_protocol", {}) or {}).get("allow_legacy_tags", False)),
        max_retries=int(config.get("max_retries", 2)),
        retry_backoff_seconds=float(config.get("retry_backoff_seconds", 1.0)),
        delivery_verify=bool(config.get("delivery_verify", False)),
        require_final_response=bool((config.get('tool_protocol') or {}).get('require_final_response', True)),
        auto_verify_runnable_artifacts=bool(config.get("auto_verify_runnable_artifacts", False)),
        max_delivery_fix_attempts=int(config.get("max_delivery_fix_attempts", 3)),
        **{name: config[name] for name in RUN_LIMIT_FIELDS if name in config},
    )


def create_agent(config: dict, system_prompt: str | None = None, cwd: str = None, *,
                 event_sink=None, approval_handler=None, session_store=None, steering_source=None,
                 client_factory=None) -> AgentLoop:
    agent = AgentLoop(build_agent_config(config, system_prompt, cwd), event_sink=event_sink,
                      approval_handler=approval_handler, steering_source=steering_source, client_factory=client_factory)
    context = _context_options(config)
    if context["enabled"] and context["max_chars"] > 0:
        agent.workspace_guides = {agent.executor.write_key(name): context["max_chars"]
                                  for name in WORKSPACE_CONTEXT_FILENAMES
                                  if os.path.isfile(os.path.join(agent.executor.cwd, name))}
    if session_store is not None:
        session_store.bind(agent)
    return agent


def effective_config(config: dict, cwd: str = None) -> dict:
    """Preview defaults through actual runtime construction, without loading context or opening HTTP."""
    runtime = build_agent_config(config, system_prompt='', cwd=cwd)
    result = deepcopy(config)
    result.pop('_provider_defaults', None)
    provider = asdict(runtime.provider)
    for key in ('base_url', 'api_path', 'api_key', 'model', 'thinking_budget', 'thinking_mode',
                'reasoning_effort', 'max_tokens', 'stream_options_include_usage',
                'enable_native_tools', 'native_tools', 'disabled_native_tools', 'prompt_cache_key', 'anthropic_prompt_cache'):
        result[key] = provider[key]
    result['provider'] = provider['format']
    result['active_provider'] = provider['profile_name']
    for key in ('max_read_chars', 'verbose', 'max_retries', 'retry_backoff_seconds', *RUN_LIMIT_FIELDS,
                'delivery_verify', 'auto_verify_runnable_artifacts', 'max_delivery_fix_attempts'):
        result[key] = getattr(runtime, key)
    result['security'] = {**asdict(runtime.security),
                          'profile': normalize_security_profile((config.get('security') or {}).get('profile', 'balanced'))}
    result['compaction'] = asdict(runtime.compaction)
    result['interfaces'] = {**asdict(runtime.interfaces), 'skills': asdict(runtime.skills)}
    result['tool_protocol'] = {'allow_legacy_tags': runtime.allow_legacy_tool_tags,
                               'require_final_response': runtime.require_final_response}
    result['context'] = _context_options(config)
    result.setdefault('system_prompt', '')
    result.setdefault('use_builtin_system_prompt', True)
    result.setdefault('disable_system_prompt', False)
    return result
