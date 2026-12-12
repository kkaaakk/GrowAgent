"""Provider connection and observed Usage shared by Agent runs and report calls."""

import os
from typing import Any, Literal

from agents import Agent, ModelResponse, RunContextWrapper, RunHooks, TResponseInputItem
from agents.exceptions import AgentsException
from openai import AsyncOpenAI
from pydantic import BaseModel

from por.config import ConfigurationError, Settings
from por.data_platform.evidence import EvidenceStore

_CONNECTIONS = {
    "deepseek": ("DEEPSEEK_API_KEY", "https://api.deepseek.com"),
    "volcengine": ("ARK_API_KEY", "https://ark.cn-beijing.volces.com/api/v3"),
}
THINKING_DISABLED = {"thinking": {"type": "disabled"}}


def model_client(settings: Settings) -> AsyncOpenAI:
    key_name, base_url = _CONNECTIONS[settings.provider]
    key = os.environ.get(key_name, "").strip()
    if not key:
        raise ConfigurationError(f"Set {key_name} before starting a research Run.")
    return AsyncOpenAI(
        api_key=key,
        base_url=base_url,
        timeout=settings.request_timeout_seconds,
        max_retries=0,
    )


class TokenLimitReached(AgentsException):
    """The Run has reached its settled-token threshold."""


class UsageReceipt(BaseModel):
    component: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


class UsageSummary(BaseModel):
    calls_started: int
    calls_returned: int
    complete: bool
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    receipts: list[UsageReceipt]


class UsageLog(RunHooks[EvidenceStore]):
    """Apply the threshold to settled usage and retain one receipt per model response."""

    def __init__(self, token_limit: int | None) -> None:
        self._limit = token_limit
        self._started = 0
        self._receipts: list[UsageReceipt] = []

    def start_call(self) -> None:
        if (
            self._limit is not None
            and (self._sum_reported("total_tokens") or 0) >= self._limit
        ):
            raise TokenLimitReached("Settled tokens reached the configured threshold.")
        self._started += 1

    def settle(self, component: str, raw_usage: dict[str, Any] | None) -> None:
        raw = raw_usage or {}
        self._receipts.append(
            UsageReceipt(
                component=component,
                input_tokens=_token_count(raw.get("prompt_tokens")),
                output_tokens=_token_count(raw.get("completion_tokens")),
                total_tokens=_token_count(raw.get("total_tokens")),
            )
        )

    async def on_llm_start(
        self,
        context: RunContextWrapper[EvidenceStore],
        agent: Agent[EvidenceStore],
        system_prompt: str | None,
        input_items: list[TResponseInputItem],
    ) -> None:
        self.start_call()

    async def on_llm_end(
        self,
        context: RunContextWrapper[EvidenceStore],
        agent: Agent[EvidenceStore],
        response: ModelResponse,
    ) -> None:
        self.settle(agent.name, response.raw_usage)

    def summary(self) -> UsageSummary:
        return UsageSummary(
            calls_started=self._started,
            calls_returned=len(self._receipts),
            complete=self._started == len(self._receipts)
            and all(
                None
                not in (
                    receipt.input_tokens,
                    receipt.output_tokens,
                    receipt.total_tokens,
                )
                for receipt in self._receipts
            ),
            input_tokens=self._sum_reported("input_tokens"),
            output_tokens=self._sum_reported("output_tokens"),
            total_tokens=self._sum_reported("total_tokens"),
            receipts=self._receipts.copy(),
        )

    def _sum_reported(
        self, field: Literal["input_tokens", "output_tokens", "total_tokens"]
    ) -> int | None:
        values = [getattr(receipt, field) for receipt in self._receipts]
        reported = [value for value in values if value is not None]
        return sum(reported) if reported else None


def _token_count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None
