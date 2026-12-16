"""The application supplies only scoped messages and treats recall failures as unknown."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from por.config import Settings
from por.harness import RunMemory
from por.memory import Memories


def test_identity_and_fault_boundary():
    async def check():
        service = Memories()
        memory = service.native = AsyncMock()
        settings = Settings(provider="dashscope", model="fixture")
        run = RunMemory("r", settings, "alice", "s")
        stats = {}
        memory.search.return_value = {
            "results": [
                {"id": "1", "user_id": "alice", "memory": "prefers examples"},
                {"id": "2", "user_id": "bob", "memory": "private"},
            ]
        }
        memory.add.return_value = {"results": []}
        assert await service.exchange(run, "today", stats) == ["prefers examples"]
        memory.search.assert_awaited_once_with(
            "today", filters={"user_id": "alice"}, top_k=5
        )
        await service.exchange(run, "today", stats, "done")
        memory.add.assert_awaited_once_with(
            [
                {"role": "user", "content": "today"},
                {"role": "assistant", "content": "done"},
            ],
            user_id="alice",
        )
        assert stats["llm_receipts"] is None and stats["embedding_tokens"] is None
        memory.get.return_value = {"user_id": "bob"}
        for change in (None, "changed"):
            with pytest.raises(HTTPException) as error:
                await service.change(settings, "alice", "2", change)
            assert error.value.status_code == 404
        memory.update.assert_not_awaited()
        memory.delete.assert_not_awaited()
        memory.search.side_effect = ConnectionError()
        memory.add.side_effect = TimeoutError()
        assert await service.exchange(run, "next", stats) is None
        assert await service.exchange(run, "next", stats, "done") is None
        assert stats["recall"] == {"error": "ConnectionError"}
        assert stats["write"] == {"error": "TimeoutError"}
        assert not service.pending

    asyncio.run(check())
