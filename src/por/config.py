"""Non-secret settings shared by the API, CLI and research runtime."""

import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, PositiveInt

Provider = Literal["deepseek", "volcengine"]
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
    settled_token_limit: PositiveInt | None = None
    manager_max_turns: PositiveInt = 6
    specialist_max_turns: PositiveInt = 4
    agent_output_tokens: PositiveInt = 1200
    plan_output_tokens: PositiveInt = 1200
    report_output_tokens: PositiveInt = 2500
    interaction_timeout_seconds: PositiveInt = 86400
    temperature: float = 0.1
    request_timeout_seconds: PositiveInt = 90

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.environ.get("POR_PROVIDER", "").strip() or "deepseek"
        if provider not in _DEFAULT_MODELS:
            raise ConfigurationError("POR_PROVIDER must be deepseek or volcengine.")
        return cls(
            provider=provider,
            model=os.environ.get("POR_MODEL", "").strip() or _DEFAULT_MODELS[provider],
            settled_token_limit=positive_env("POR_TOKEN_LIMIT"),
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


def database_url() -> str:
    value = os.environ.get("POR_DATABASE_URL", "").strip()
    if not value.startswith("postgresql+psycopg://"):
        raise ConfigurationError("Set POR_DATABASE_URL to a postgresql+psycopg URL.")
    return value
