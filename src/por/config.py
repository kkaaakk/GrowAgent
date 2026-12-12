"""Non-secret settings shared by the API, CLI and research runtime."""

import os
from pathlib import Path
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
    run_dir: Path = Path(".runs")
    settled_token_limit: PositiveInt | None = None
    manager_max_turns: PositiveInt = 6
    specialist_max_turns: PositiveInt = 4
    agent_output_tokens: PositiveInt = 1200
    report_output_tokens: PositiveInt = 2500
    temperature: float = 0.1
    request_timeout_seconds: PositiveInt = 90

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.environ.get("POR_PROVIDER", "").strip() or "deepseek"
        if provider not in _DEFAULT_MODELS:
            raise ConfigurationError("POR_PROVIDER must be deepseek or volcengine.")
        limit = os.environ.get("POR_TOKEN_LIMIT", "").strip()
        if limit and (not limit.isascii() or not limit.isdecimal()):
            raise ConfigurationError("POR_TOKEN_LIMIT must be a positive integer.")
        try:
            tokens = int(limit) if limit else None
        except ValueError as exc:
            raise ConfigurationError(
                "POR_TOKEN_LIMIT must be a positive integer."
            ) from exc
        if tokens is not None and tokens < 1:
            raise ConfigurationError("POR_TOKEN_LIMIT must be a positive integer.")
        return cls(
            provider=provider,
            model=os.environ.get("POR_MODEL", "").strip() or _DEFAULT_MODELS[provider],
            run_dir=Path(os.environ.get("POR_RUN_DIR", "").strip() or ".runs"),
            settled_token_limit=tokens,
        )
