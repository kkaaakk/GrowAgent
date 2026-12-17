"""Run-local admission, settlement and cancellation."""

import asyncio

import pytest

from por.budget import Budget, BudgetExceeded, tokens
from por.config import Settings


def test_tokens_preserves_provider_cache_hits():
    assert tokens(
        {
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "total_tokens": 12,
            "prompt_tokens_details": {"cached_tokens": 4},
        }
    ) == {
        "input_tokens": 10,
        "output_tokens": 2,
        "total_tokens": 12,
        "cached_tokens": 4,
    }
    assert tokens(
        {
            "input_tokens": 5,
            "output_tokens": 1,
            "total_tokens": 6,
            "input_tokens_details": {"cached_tokens": 2},
        }
    )["cached_tokens"] == 2
    assert tokens(
        {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6, "prompt_cache_hit_tokens": 3}
    )["cached_tokens"] == 3
    assert "cached_tokens" not in tokens({"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6})


def test_concurrent_admission_is_shared_and_atomic():
    async def check():
        b = Budget(
            Settings(
                provider="dashscope",
                model="test",
                max_model_calls=3,
                max_tool_calls=4,
                max_search_calls=2,
                settled_token_limit=10,
            )
        )
        gate = asyncio.Event()

        async def request(i, **kwargs):
            try:
                async with b.call(str(i), **kwargs) as usage:
                    await gate.wait()
                    if not kwargs:
                        usage.update(total_tokens=7)
                return 1
            except BudgetExceeded:
                return 0

        jobs = [
            asyncio.create_task(request(i, **params))
            for params in [{}, dict(tool_id="s", search=True), dict(tool_id="t")]
            for i in range(20)
        ]
        await asyncio.sleep(0)
        gate.set()
        assert sum(await asyncio.gather(*jobs)) == 7
        with pytest.raises(BudgetExceeded, match="settled_token_limit"):
            async with b.call("manager"):
                pytest.fail()
        usage = await b.finish()
        assert (
            usage["model_calls"] == 3
            and usage["tool_calls"] == 4
            and usage["search_calls"] == 2
        )
        assert usage["total_tokens"] == 21  # already in flight at threshold crossing
        assert await b.finish() == usage

    asyncio.run(check())


def test_cancelled_call_keeps_unknown_usage():
    async def check():
        b = Budget(Settings(provider="dashscope", model="test", max_model_calls=1))
        with pytest.raises(asyncio.CancelledError):
            async with b.call("learning"):
                raise asyncio.CancelledError()
        with pytest.raises(BudgetExceeded, match="model_calls"):
            async with b.call("router"):
                pytest.fail()
        usage = await b.finish()
        assert usage["receipts"][0]["status"] == "unconfirmed"
        assert usage["total_tokens"] is None and usage["unknown_model_usage"] == 1

    asyncio.run(check())


def test_auxiliary_after_settlement_is_metered():
    async def check():
        b = Budget(Settings(provider="dashscope", model="test", max_model_calls=1))
        async with b.call("learning") as usage:
            usage.update(total_tokens=5, input_tokens=4, output_tokens=1)
        first = await b.finish()
        with pytest.raises(BudgetExceeded):
            async with b.call("manager"):
                pytest.fail()
        async with b.auxiliary("memory") as usage:
            usage.update(total_tokens=7, input_tokens=6, output_tokens=1)
        second = await b.finish()
        assert second["total_tokens"] == 12
        assert second["model_calls"] == first["model_calls"] == 1
        assert second["receipts"][-1]["component"] == "memory"
        assert second["receipts"][-1]["status"] == "returned"

    asyncio.run(check())
