"""Generic evidence tools: paginated re-reads and real web search."""

import asyncio
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from agents.tool_context import ToolContext

from por import tools
from por.config import ConfigurationError, Settings
from por.data_platform import evidence
from por.harness import Invocation, RunMemory


def context(name, invocation, arguments="{}"):
    return ToolContext(
        context=invocation,
        tool_name=name,
        tool_call_id="fixture-call",
        tool_arguments=arguments,
    )


def memory(settings):
    return Invocation(RunMemory(str(uuid4()), settings, "owner", str(uuid4())))


def record(text="证据正文"):
    return evidence.record_result("tool_output", "工具结果", text, "fixture")


def test_tool_settings_defaults_and_preview_bound(monkeypatch):
    monkeypatch.delenv("POR_ENABLE_TAVILY", raising=False)
    settings = Settings.from_env()
    assert settings.l1_enabled and not settings.tavily_enabled
    monkeypatch.setenv("POR_EVIDENCE_PREVIEW_CHARS", "32")
    with pytest.raises(ConfigurationError):
        Settings.from_env()


def test_short_results_already_inline_need_no_reads(monkeypatch):
    invocation = memory(Settings(provider="deepseek", model="fixture"))
    source = record("短结果")
    monkeypatch.setattr(RunMemory, "save", lambda _memory, _records: None)

    def unexpected_read(*args, **kwargs):
        pytest.fail("A fully inline result needs no storage read.")

    monkeypatch.setattr(RunMemory, "records", unexpected_read)

    async def run():
        (preview,) = json.loads(await invocation.collect([source]))
        assert preview["text"] == source.text and preview["next_offset"] is None
        wrapped = context(tools.read_evidence.name, invocation)
        assert not tools.read_evidence.is_enabled(wrapped, None)
        result = await tools.read_evidence.on_invoke_tool(
            wrapped, json.dumps({"ref": source.id})
        )
        assert json.loads(result) == {"id": source.id, "status": "already_inline"}

    asyncio.run(run())


def test_page_coverage_merges_gaps_and_accepts_more_than_three_reads(monkeypatch):
    invocation = memory(Settings(provider="deepseek", model="fixture"))
    source = record("证" * 450)
    invocation.grant([source.id])
    monkeypatch.setattr(RunMemory, "records", lambda *_: [source])

    async def run():
        invocation.show_page(source.id, evidence.page(source.text, 0, 80))
        wrapped = context(tools.read_evidence.name, invocation)
        for offset in (390, 80, 144, 208, 272, 336):
            assert tools.read_evidence.is_enabled(wrapped, None)
            arguments = json.dumps({"ref": source.id, "offset": offset, "limit": 64})
            page = json.loads(
                await tools.read_evidence.on_invoke_tool(wrapped, arguments)
            )
            assert page["text"] == source.text[offset : offset + 64]
            if offset == 390:
                assert (
                    page["next_offset"] is None
                    and source.id not in invocation.inline_refs
                )
        assert invocation.memory.budget.counts["tool_calls"] == 6
        assert source.id in invocation.inline_refs
        assert not tools.read_evidence.is_enabled(wrapped, None)

    asyncio.run(run())


def test_read_evidence_rejects_refs_outside_the_run(monkeypatch):
    invocation = memory(Settings(provider="deepseek", model="fixture"))
    monkeypatch.setattr(RunMemory, "records", lambda *_: pytest.fail("no read"))

    async def run():
        wrapped = context(tools.read_evidence.name, invocation)
        result = await tools.read_evidence.on_invoke_tool(
            wrapped, json.dumps({"ref": record().id})
        )
        assert "unavailable" in result

    asyncio.run(run())


def test_tavily_is_role_neutral_and_keeps_full_evidence(monkeypatch):
    sent = []
    saved = []
    original = httpx.AsyncClient

    def reply(request):
        assert str(request.url) == "https://api.tavily.com/search"
        assert request.headers["Authorization"] == "Bearer fixture-tavily-key"
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://example.org/fact",
                        "title": "来源",
                        "raw_content": "原文" * 500,
                    }
                ]
            },
        )

    @asynccontextmanager
    async def no_db_meter(_context, *, search):
        assert search
        yield

    def save(_memory, records):
        saved.extend(records)

    async def run():
        base = Settings(provider="deepseek", model="fixture", evidence_preview_chars=80)
        command = '{"query":"企业回应","max_results":3}'
        blocked = await tools.tavily_search.on_invoke_tool(
            context("tavily_search", memory(base)), command
        )
        assert "not enabled" in blocked and sent == []
        enabled = base.model_copy(update={"tavily_enabled": True})
        result = json.loads(
            await tools.tavily_search.on_invoke_tool(
                context("tavily_search", memory(enabled)), command
            )
        )
        assert result[0]["next_offset"] == 80 and result[0]["total_chars"] == 1000
        isolated = await tools.read_evidence.on_invoke_tool(
            context("read_evidence", memory(enabled)),
            json.dumps({"ref": result[0]["id"]}),
        )
        assert "unavailable" in isolated

    monkeypatch.setenv("TAVILY_API_KEY", "fixture-tavily-key")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(reply), **kwargs),
    )
    monkeypatch.setattr(tools, "tool_call", no_db_meter)
    monkeypatch.setattr(RunMemory, "save", save)
    asyncio.run(run())
    assert sent == [
        {
            "query": "企业回应",
            "max_results": 3,
            "include_raw_content": "markdown",
        }
    ]
    assert saved[0].text == "原文" * 500 and saved[0].id.startswith("WEB-")


def test_tavily_bad_request_is_a_counted_tool_error(monkeypatch):
    original = httpx.AsyncClient
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-key")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(400, json={"detail": "bad query"})
            )
        ),
    )

    async def run():
        invocation = memory(
            Settings(provider="dashscope", model="test", tavily_enabled=True)
        )
        result = await tools.tavily_search.on_invoke_tool(
            context("tavily_search", invocation), '{"query":"site:example.org"}'
        )
        assert "error" in json.loads(result)
        usage = await invocation.memory.budget.finish()
        assert usage["search_calls"] == usage["tool_calls"] == 1
        assert usage["receipts"][0]["status"] == "failed"
        assert usage["receipts"][0]["http_status"] == 400

    asyncio.run(run())
