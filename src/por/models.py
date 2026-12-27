"""Provider connection and physical model call admission and settlement."""

import os
from dataclasses import replace

from agents import ModelResponse, OpenAIChatCompletionsModel
from openai import AsyncOpenAI

from por import budget, observability
from por.config import ConfigurationError, Settings

_CONNECTIONS = {
    "dashscope": (
        "DASHSCOPE_API_KEY",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    ),
    "deepseek": ("DEEPSEEK_API_KEY", "https://api.deepseek.com"),
    "volcengine": ("ARK_API_KEY", "https://ark.cn-beijing.volces.com/api/v3"),
}


def connection(provider: str):
    key_name, base_url = _CONNECTIONS[provider]
    key = os.environ.get(key_name, "").strip()
    if not key:
        raise ConfigurationError(f"Set {key_name} before calling the model.")
    return key, base_url


def model_client(settings: Settings) -> AsyncOpenAI:
    key, base_url = connection(settings.provider)
    return AsyncOpenAI(
        api_key=key,
        base_url=base_url,
        timeout=settings.request_timeout_seconds,
        max_retries=0,
    )


class MeteredChatModel(OpenAIChatCompletionsModel):
    def __init__(
        self,
        client: AsyncOpenAI,
        model: str,
        shared: budget.Budget,
        component: str,
        run=None,
    ):
        super().__init__(model=model, openai_client=client)
        self.model_name = model
        self.shared = shared
        self.component = component
        self.run = run

    def _forced(self, args, kwargs):
        """On a retrieval-guard retry, require a tool call for the first steps."""
        run = self.run
        if (
            run is None
            or not run.retrieval_forced
            or run.knowledge_calls > 0
            or run.forced_calls >= 2
        ):
            return args, kwargs
        if "model_settings" in kwargs and kwargs["model_settings"] is not None:
            run.forced_calls += 1
            kwargs = {
                **kwargs,
                "model_settings": replace(kwargs["model_settings"], tool_choice="required"),
            }
        elif len(args) >= 3 and args[2] is not None:
            run.forced_calls += 1
            args = (*args[:2], replace(args[2], tool_choice="required"), *args[3:])
        return args, kwargs

    async def get_response(self, *args, **kwargs) -> ModelResponse:
        async with self.shared.call(self.component, model=self.model_name) as usage:
            args, kwargs = self._forced(args, kwargs)
            response = await super().get_response(*args, **kwargs)
            usage.update(budget.tokens(response.raw_usage))
            return response

    async def stream_response(self, *args, **kwargs):
        args, kwargs = self._forced(args, kwargs)
        async with self.shared.call(self.component, model=self.model_name) as usage:
            async for event in super().stream_response(*args, **kwargs):
                if event.type == "response.output_text.delta":
                    delta = getattr(event, "delta", None)
                    if isinstance(delta, str) and delta.strip():
                        observability.mark_generation_first_token()
                if event.type in (
                    "response.completed",
                    "response.incomplete",
                    "response.failed",
                ):
                    usage.update(budget.tokens(event.response.usage))
                yield event
