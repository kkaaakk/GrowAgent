"""Provider connection and physical model call admission and settlement."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TypeVar

from agents import ModelResponse, OpenAIChatCompletionsModel
from openai import AsyncOpenAI

from por import runs
from por.config import ConfigurationError, Settings
from por.harness import current_invocation

_CONNECTIONS = {
    "deepseek": ("DEEPSEEK_API_KEY", "https://api.deepseek.com"),
    "volcengine": ("ARK_API_KEY", "https://ark.cn-beijing.volces.com/api/v3"),
}
THINKING_DISABLED = {"thinking": {"type": "disabled"}}
T = TypeVar("T")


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


class ModelMeter:
    """Meter provider calls inside their recovery boundary, including child Runner calls."""

    def __init__(self, run_id: str, limit: int | None) -> None:
        self.run_id = run_id
        self.limit = limit
        self._inflight: set[asyncio.Task] = set()
        self._closing = False

    async def call(self, component: str, invoke: Callable[[], Awaitable[T]]) -> T:
        if self._closing:
            raise runs.RunCancelled("The invocation is closing.")
        task = asyncio.create_task(self._call(component, invoke))
        self._inflight.add(task)
        try:
            # A rejected sibling may unwind the SDK loop while this call is admitted.
            return await asyncio.shield(task)
        finally:
            if task.done():
                self._inflight.discard(task)

    async def _call(self, component: str, invoke: Callable[[], Awaitable[T]]) -> T:
        context = current_invocation.get()
        call_id = await asyncio.to_thread(
            runs.admit_model,
            self.run_id,
            component,
            self.limit,
            context.id if context else None,
        )
        try:
            result = await invoke()
        except BaseException:
            await asyncio.to_thread(
                runs.settle_model, self.run_id, call_id, "unconfirmed", None
            )
            raise

        if isinstance(result, ModelResponse):
            raw = result.raw_usage or {}
        else:
            raw = result.usage.model_dump() if result.usage is not None else {}
        usage = {
            field: _token_count(raw.get(source))
            for field, source in (
                ("input_tokens", "prompt_tokens"),
                ("output_tokens", "completion_tokens"),
                ("total_tokens", "total_tokens"),
            )
        }
        await asyncio.to_thread(
            runs.settle_model, self.run_id, call_id, "returned", usage
        )
        return result

    async def drain(self) -> None:
        self._closing = True
        if self._inflight:
            await asyncio.gather(*self._inflight, return_exceptions=True)
            self._inflight.clear()


class MeteredChatModel(OpenAIChatCompletionsModel):
    def __init__(
        self, client: AsyncOpenAI, model: str, meter: ModelMeter, component: str
    ):
        super().__init__(model=model, openai_client=client)
        self._meter = meter
        self._component = component

    async def get_response(self, *args, **kwargs) -> ModelResponse:
        invoke = super().get_response
        context = current_invocation.get()
        tools = kwargs.get("tools", ())
        handoffs = kwargs.get("handoffs", ())
        concluding = context is not None and context.concluding
        if "model_settings" in kwargs and not handoffs and (not tools or concluding):
            if concluding:
                kwargs["tools"] = []
            kwargs["model_settings"] = replace(
                kwargs["model_settings"], tool_choice="none"
            )
        return await self._meter.call(self._component, lambda: invoke(*args, **kwargs))


def _token_count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None
