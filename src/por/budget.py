"""One executor owns a Run. Store its receipts together when the Run ends."""

import asyncio
from contextlib import asynccontextmanager
from time import perf_counter

import httpx
from agents import AgentsException

from por.config import Settings


class BudgetExceeded(AgentsException):
    pass


def tokens(usage) -> dict:
    if not usage:
        return {}
    if not isinstance(usage, dict):
        usage = usage.model_dump()
    counts = {}
    for name, alias in (
        ("input_tokens", "prompt_tokens"),
        ("output_tokens", "completion_tokens"),
        ("total_tokens", "total_tokens"),
    ):
        value = usage.get(name, usage.get(alias))
        if type(value) is int and value >= 0:
            counts[name] = value
    # Keep provider-reported cache hits when available for evaluation records.
    cached = None
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict) and type(details.get("cached_tokens")) is int:
            cached = details["cached_tokens"]
            break
    if cached is None and type(usage.get("prompt_cache_hit_tokens")) is int:
        cached = usage["prompt_cache_hit_tokens"]
    if cached is not None and cached >= 0:
        counts["cached_tokens"] = cached
    return counts


class Budget:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.lock = asyncio.Lock()
        self.receipts = []
        self.counts = dict(model_calls=0, tool_calls=0, search_calls=0)
        self.settled = 0
        self.closed = False

    @asynccontextmanager
    async def call(self, component: str, *, tool_id: str | None = None, search=False):
        kind = "model" if tool_id is None else "tool"
        keys = [kind + "_calls"]
        if search:
            keys.append("search_calls")
        async with self.lock:
            if self.closed:
                raise BudgetExceeded("Run closed")
            limit = self.settings.settled_token_limit
            if limit and self.settled >= limit:
                raise BudgetExceeded("settled_token_limit")
            for key in keys:
                if self.counts[key] >= getattr(self.settings, "max_" + key):
                    raise BudgetExceeded(key)
            for key in keys:
                self.counts[key] += 1
            receipt = dict(kind=kind, component=component, status="admitted")
            if tool_id is not None:
                receipt.update(call_id=tool_id, search=search)
            self.receipts.append(receipt)
        start = perf_counter()
        usage = {}
        status = "unconfirmed"
        try:
            yield usage
            status = "returned"
        except httpx.HTTPStatusError as exc:
            status = "failed"
            usage["http_status"] = exc.response.status_code
            raise
        finally:
            async with self.lock:
                if receipt["status"] == "admitted":
                    receipt.update(
                        usage, status=status, ms=round((perf_counter() - start) * 1000)
                    )
                    self.settled += usage.get("total_tokens", 0)

    @asynccontextmanager
    async def auxiliary(self, component: str):
        """Meter a system call made after the user-facing Run has settled."""
        receipt = dict(kind="model", component=component, status="admitted")
        async with self.lock:
            self.receipts.append(receipt)
        start = perf_counter()
        usage = {}
        status = "unconfirmed"
        try:
            yield usage
            status = "returned"
        except httpx.HTTPStatusError as exc:
            status = "failed"
            usage["http_status"] = exc.response.status_code
            raise
        finally:
            async with self.lock:
                receipt.update(
                    usage, status=status, ms=round((perf_counter() - start) * 1000)
                )
                self.settled += usage.get("total_tokens", 0)

    async def finish(self) -> dict:
        async with self.lock:
            self.closed = True
            for row in self.receipts:
                if row["status"] == "admitted":
                    row["status"] = "unconfirmed"
            models = [r for r in self.receipts if r["kind"] == "model"]
            totals = {}
            for key in ("input_tokens", "output_tokens", "total_tokens"):
                values = [r[key] for r in models if key in r]
                totals[key] = sum(values) if values else None
            return {
                **self.counts,
                **totals,
                "unknown_model_usage": sum("total_tokens" not in r for r in models),
                "receipts": self.receipts,
            }
