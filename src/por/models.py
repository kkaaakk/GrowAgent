"""Provider connection and physical model call admission and settlement."""

import os

from agents import ModelResponse, OpenAIChatCompletionsModel
from openai import AsyncOpenAI

from por import budget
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
        self, client: AsyncOpenAI, model: str, shared: budget.Budget, component: str
    ):
        super().__init__(model=model, openai_client=client)
        self.shared = shared
        self.component = component

    async def get_response(self, *args, **kwargs) -> ModelResponse:
        async with self.shared.call(self.component) as usage:
            response = await super().get_response(*args, **kwargs)
            usage.update(budget.tokens(response.raw_usage))
            return response

    async def stream_response(self, *args, **kwargs):
        async with self.shared.call(self.component) as usage:
            async for event in super().stream_response(*args, **kwargs):
                if event.type in (
                    "response.completed",
                    "response.incomplete",
                    "response.failed",
                ):
                    usage.update(budget.tokens(event.response.usage))
                yield event
