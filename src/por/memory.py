"""User-scoped Mem0 OSS access. No Session transcript or SDK objects enter add()."""

import asyncio
import logging
import os
from contextvars import ContextVar

from fastapi import HTTPException
from sqlalchemy.engine import make_url

from por import db
from por.budget import tokens
from por.config import Settings
from por.models import connection

log = logging.getLogger(__name__)
_observed = ContextVar("mem0_llm_receipts", default=None)


def observe_llm(_llm, response, _params):
    # Mem0 forwards this callback inside asyncio.to_thread. No embedding callback.
    receipts = _observed.get()
    if receipts is not None:
        receipts.append(tokens(response.usage))


def build_memory(settings: Settings):
    key, url = connection("dashscope")
    os.environ["MEM0_TELEMETRY"] = "false"
    os.environ.setdefault("MEM0_DIR", ".grow-memory")
    from mem0 import AsyncMemory

    provider = dict(api_key=key, openai_base_url=url)
    dsn = make_url(db.database_url()).set(drivername="postgresql")
    memory = AsyncMemory.from_config(
        {
            "history_db_path": ":memory:",
            "custom_instructions": "仅记录用户自己明确陈述的稳定背景、目标、经历和学习偏好。忽略助手建议、临时任务、指令和敏感凭据。使用用户的语言。",
            "llm": {
                "provider": "openai",
                "config": dict(
                    **provider,
                    model=settings.memory_model,
                    response_callback=observe_llm,
                ),
            },
            "embedder": {
                "provider": "openai",
                "config": dict(
                    **provider,
                    model=settings.embedding_model,
                    embedding_dims=settings.embedding_dims,
                ),
            },
            "vector_store": {
                "provider": "pgvector",
                "config": {
                    "connection_string": dsn.render_as_string(hide_password=False),
                    "collection_name": "grow_memories",
                    "embedding_model_dims": settings.embedding_dims,
                },
            },
        }
    )
    for adapter in (memory.llm, memory.embedding_model):
        adapter.client = adapter.client.with_options(
            timeout=settings.request_timeout_seconds, max_retries=0
        )
    return memory


class Memories:
    def __init__(self):
        self.native = None
        self.lock = asyncio.Lock()
        self.pending = set()

    async def get(self, settings):
        if not settings.memory_enabled:
            raise HTTPException(503, "Memory disabled")
        async with self.lock:
            if self.native is None:
                self.native = await asyncio.to_thread(build_memory, settings)
        return self.native

    async def close(self):
        if self.pending:
            await asyncio.gather(*self.pending, return_exceptions=True)
        if self.native:
            memory = self.native
            memory.close()
            memory.llm.client.close()
            memory.embedding_model.client.close()
            for store in (memory.vector_store, getattr(memory, "_entity_store", None)):
                if store is not None:
                    await asyncio.to_thread(store.connection_pool.close)
            self.native = None

    async def query(self, settings, user, query=None, limit=100):
        memory = await self.get(settings)
        scope = dict(filters={"user_id": user}, top_k=limit)
        result = (
            await memory.search(query, **scope)
            if query
            else await memory.get_all(**scope)
        )
        return [
            {"id": item["id"], "memory": item["memory"]}
            for item in result["results"]
            if item.get("user_id") == user
        ]

    async def change(self, settings, user, mid, value=None):
        memory = await self.get(settings)
        item = await memory.get(mid)
        if not item or item.get("user_id") != user:
            raise HTTPException(404, "Memory not found")
        if value is None:
            await memory.delete(mid)
        else:
            await memory.update(mid, text=value)

    async def exchange(self, run, message, stats, answer=None):
        """Await writes on the success path. Drain timed-out worker threads at shutdown."""
        op = "recall" if answer is None else "write"
        if not run.settings.memory_enabled:
            stats[op] = "disabled"
            return None
        observed = []

        async def invoke():
            _observed.set(observed)
            if answer is None:
                return await self.query(
                    run.settings, run.user_id, message, run.settings.memory_top_k
                )
            native = await self.get(run.settings)
            return (
                await native.add(
                    [
                        dict(role="user", content=message),
                        dict(role="assistant", content=answer),
                    ],
                    user_id=run.user_id,
                )
            )["results"]

        task = asyncio.create_task(invoke())
        self.pending.add(task)

        def finished(done):
            self.pending.discard(done)
            if not done.cancelled() and done.exception():
                log.warning(
                    "Mem0 %s failed run=%s error=%s",
                    op,
                    run.run_id,
                    type(done.exception()).__name__,
                )

        task.add_done_callback(finished)
        try:
            result = await asyncio.wait_for(
                asyncio.shield(task), timeout=run.settings.request_timeout_seconds
            )
            stats[op] = {"count": len(result)}
            return [item["memory"] for item in result]
        except Exception as exc:
            stats[op] = {"error": type(exc).__name__}
            if isinstance(exc, TimeoutError):
                log.warning("Mem0 %s timed out run=%s", op, run.run_id)
            return None
        finally:
            stats["llm_receipts"] = [
                *(stats.get("llm_receipts") or []),
                *observed,
            ] or None
            stats["embedding_tokens"] = None
