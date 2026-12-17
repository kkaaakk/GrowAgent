"""Non-secret settings shared by tools, the API and the knowledge platform."""

import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

Provider = Literal["deepseek", "volcengine", "dashscope"]
_DEFAULT_MODELS = {
    "dashscope": "qwen-plus",
    "deepseek": "deepseek-flash",
    "volcengine": "doubao-seed-2-0-mini-260428",
}


class ConfigurationError(ValueError):
    """An operator setting is missing or invalid."""


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: Provider
    model: str
    router_model: str = "qwen-flash"
    summary_model: str = "qwen-flash"
    recent_turns: PositiveInt = 4
    summary_threshold_chars: PositiveInt = 12000
    memory_enabled: bool = True
    memory_model: str = "qwen-flash"
    memory_profile_chars: PositiveInt = 6000
    memory_progress_chars: PositiveInt = 8000
    workspace_dir: str = ".workspace"
    file_max_bytes: PositiveInt = 262144
    file_read_chars: PositiveInt = 6000
    file_search_results: PositiveInt = 20
    file_list_limit: PositiveInt = 200
    settled_token_limit: PositiveInt | None = None
    max_model_calls: PositiveInt = 32
    max_tool_calls: PositiveInt = 16
    max_search_calls: PositiveInt = 8
    l1_enabled: bool = True
    evidence_preview_chars: int = Field(default=360, ge=64, le=1600)
    tavily_enabled: bool = False
    request_timeout_seconds: PositiveInt = 90

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.environ.get("POR_PROVIDER", "").strip() or "dashscope"
        if provider not in _DEFAULT_MODELS:
            raise ConfigurationError(
                "POR_PROVIDER must be dashscope, deepseek or volcengine."
            )
        evidence_preview = positive_env("POR_EVIDENCE_PREVIEW_CHARS", 360)
        if not 64 <= evidence_preview <= 1600:
            raise ConfigurationError(
                "POR_EVIDENCE_PREVIEW_CHARS must be between 64 and 1600."
            )
        light = "qwen-flash" if provider == "dashscope" else _DEFAULT_MODELS[provider]
        return cls(
            provider=provider,
            model=os.environ.get("POR_MODEL", "").strip() or _DEFAULT_MODELS[provider],
            router_model=os.getenv("POR_ROUTER_MODEL") or light,
            summary_model=os.getenv("POR_SUMMARY_MODEL") or light,
            recent_turns=positive_env("POR_RECENT_TURNS", 4),
            summary_threshold_chars=positive_env("POR_SUMMARY_THRESHOLD_CHARS", 12000),
            memory_enabled=flag_env("POR_ENABLE_MEMORY", True),
            memory_model=os.getenv("POR_MEMORY_MODEL") or "qwen-flash",
            memory_profile_chars=positive_env("POR_MEMORY_PROFILE_CHARS", 6000),
            memory_progress_chars=positive_env("POR_MEMORY_PROGRESS_CHARS", 8000),
            workspace_dir=os.getenv("POR_WORKSPACE_DIR", "").strip() or ".workspace",
            file_max_bytes=positive_env("POR_FILE_MAX_BYTES", 262144),
            file_read_chars=positive_env("POR_FILE_READ_CHARS", 6000),
            file_search_results=positive_env("POR_FILE_SEARCH_RESULTS", 20),
            file_list_limit=positive_env("POR_FILE_LIST_LIMIT", 200),
            request_timeout_seconds=positive_env("POR_REQUEST_TIMEOUT_SECONDS", 90),
            settled_token_limit=positive_env("POR_TOKEN_LIMIT"),
            max_model_calls=positive_env("POR_MAX_MODEL_CALLS", 32),
            max_tool_calls=positive_env("POR_MAX_TOOL_CALLS", 16),
            max_search_calls=positive_env("POR_MAX_SEARCH_CALLS", 8),
            l1_enabled=flag_env("POR_L1_ENABLED", True),
            evidence_preview_chars=evidence_preview,
            tavily_enabled=flag_env("POR_ENABLE_TAVILY", False),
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
