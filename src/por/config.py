"""Non-secret settings shared by the API, CLI and research runtime."""

import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

Provider = Literal["deepseek", "volcengine"]
Plugin = Literal["social-research", "enterprise-research"]
PLUGINS = {"social-research", "enterprise-research"}
_DEFAULT_MODELS = {
    "deepseek": "deepseek-flash",
    "volcengine": "doubao-seed-2-0-mini-260428",
}


class ConfigurationError(ValueError):
    """An operator setting is missing or invalid."""


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: Provider
    model: str
    vision_provider: Provider | None = None
    vision_model: str | None = None
    settled_token_limit: PositiveInt | None = None
    max_model_calls: PositiveInt = 32
    max_tool_calls: PositiveInt = 16
    max_search_calls: PositiveInt = 8
    l1_enabled: bool = True
    l2_enabled: bool = True
    l2_trigger_tokens: PositiveInt = 8192
    l2_keep_recent_turns: PositiveInt = 3
    l2_summary_target_tokens: PositiveInt = 1500
    evidence_preview_chars: int = Field(default=360, ge=64, le=1600)
    research_preview_chars: int = Field(default=900, ge=64, le=2400)
    tavily_enabled: bool = False
    mcp_plugins: tuple[Plugin, ...] = ()
    manager_max_turns: PositiveInt = 8
    specialist_max_turns: PositiveInt = 8
    agent_output_tokens: PositiveInt = 1200
    plan_output_tokens: PositiveInt = 1200
    report_output_tokens: PositiveInt = 2500
    interaction_timeout_seconds: PositiveInt = 86400
    temperature: float = 0.1
    request_timeout_seconds: PositiveInt = 90

    @model_validator(mode="after")
    def unique_plugins(self) -> "Settings":
        if len(set(self.mcp_plugins)) != len(self.mcp_plugins):
            raise ValueError("MCP plugins must be listed once.")
        return self

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.environ.get("POR_PROVIDER", "").strip() or "deepseek"
        if provider not in _DEFAULT_MODELS:
            raise ConfigurationError("POR_PROVIDER must be deepseek or volcengine.")
        vision_provider = os.environ.get("POR_VISION_PROVIDER", "").strip() or None
        vision_model = os.environ.get("POR_VISION_MODEL", "").strip() or None
        if vision_provider is not None and (
            vision_provider not in _DEFAULT_MODELS or not vision_model
        ):
            raise ConfigurationError(
                "POR_VISION_PROVIDER requires a supported provider and POR_VISION_MODEL."
            )
        configured = os.environ.get("POR_MCP_PLUGINS", "").strip()
        plugins = (
            tuple(item.strip() for item in configured.split(",")) if configured else ()
        )
        if set(plugins) - PLUGINS or len(set(plugins)) != len(plugins):
            raise ConfigurationError(
                "POR_MCP_PLUGINS accepts social-research and enterprise-research once each."
            )
        evidence_preview = positive_env("POR_EVIDENCE_PREVIEW_CHARS", 360)
        research_preview = positive_env("POR_RESEARCH_PREVIEW_CHARS", 900)
        if not 64 <= evidence_preview <= 1600 or not 64 <= research_preview <= 2400:
            raise ConfigurationError(
                "Preview sizes must be between 64 and the configured page bounds."
            )
        return cls(
            provider=provider,
            model=os.environ.get("POR_MODEL", "").strip() or _DEFAULT_MODELS[provider],
            vision_provider=vision_provider,
            vision_model=vision_model,
            settled_token_limit=positive_env("POR_TOKEN_LIMIT"),
            max_model_calls=positive_env("POR_MAX_MODEL_CALLS", 32),
            max_tool_calls=positive_env("POR_MAX_TOOL_CALLS", 16),
            max_search_calls=positive_env("POR_MAX_SEARCH_CALLS", 8),
            l1_enabled=flag_env("POR_L1_ENABLED", True),
            l2_enabled=flag_env("POR_L2_ENABLED", True),
            l2_trigger_tokens=positive_env("POR_L2_TRIGGER_TOKENS", 8192),
            l2_keep_recent_turns=positive_env("POR_L2_KEEP_RECENT_TURNS", 3),
            l2_summary_target_tokens=positive_env("POR_L2_SUMMARY_TARGET_TOKENS", 1500),
            evidence_preview_chars=evidence_preview,
            research_preview_chars=research_preview,
            tavily_enabled=flag_env("POR_ENABLE_TAVILY", False),
            mcp_plugins=plugins,
            interaction_timeout_seconds=positive_env("POR_INTERACTION_SECONDS", 86400),
        )


def positive_env(name: str, default: int | None = None) -> int | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        result = int(value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a positive integer.") from exc
    if result < 1:
        raise ConfigurationError(f"{name} must be a positive integer.")
    return result


def flag_env(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value not in {"true", "false", "1", "0"}:
        raise ConfigurationError(f"{name} must be true or false.")
    return value in {"true", "1"}


def database_url() -> str:
    value = os.environ.get("POR_DATABASE_URL", "").strip()
    if not value.startswith("postgresql+psycopg://"):
        raise ConfigurationError("Set POR_DATABASE_URL to a postgresql+psycopg URL.")
    return value
