import asyncio
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from agents import FunctionTool
from agents.mcp import MCPServerStreamableHttp
from agents.tool_context import ToolContext
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

from por import plugins, tools
from por.config import ConfigurationError, Settings
from por.data_platform import evidence
from por.data_platform.evidence import load_case
from por.harness import Invocation, RunMemory


def context(name, invocation, arguments="{}"):
    return ToolContext(
        context=invocation,
        tool_name=name,
        tool_call_id="fixture-call",
        tool_arguments=arguments,
    )


def memory(settings, role="public_web"):
    return Invocation(
        RunMemory(str(uuid4()), settings, load_case("xibei-2025-09")),
        role,
        "fixture-agent",
    )


def test_tool_settings_are_opt_in_and_validated(monkeypatch):
    monkeypatch.delenv("POR_ENABLE_TAVILY", raising=False)
    monkeypatch.delenv("POR_MCP_PLUGINS", raising=False)
    settings = Settings.from_env()
    assert (
        settings.l1_enabled
        and not settings.tavily_enabled
        and settings.mcp_plugins == ()
    )
    for value in (
        "unrecognized",
        "social-research,social-research",
        "enterprise-research,",
    ):
        monkeypatch.setenv("POR_MCP_PLUGINS", value)
        with pytest.raises(ConfigurationError):
            Settings.from_env()


def test_short_results_already_inline_need_no_reads(monkeypatch):
    invocation = memory(Settings(provider="deepseek", model="fixture"), "manager")
    record = invocation.memory.case.evidence[0]
    research_id = str(uuid4())
    monkeypatch.setattr(RunMemory, "save", lambda _memory, _records: None)

    def unexpected_read(*args, **kwargs):
        pytest.fail("A fully inline result needs no storage read.")

    monkeypatch.setattr(RunMemory, "records", unexpected_read)
    monkeypatch.setattr(tools.runs, "agent_result", unexpected_read)

    async def run():
        (preview,) = json.loads(await invocation.collect([record]))
        assert preview["text"] == record.text and preview["next_offset"] is None
        invocation.memory.specialists[research_id] = "public_web"
        invocation.show_page(research_id, evidence.page("短专业成果", 0, 900))
        for tool, ref, key in (
            (tools.read_evidence, record.id, "id"),
            (tools.read_research, research_id, "research_id"),
        ):
            wrapped = context(tool.name, invocation)
            assert not tool.is_enabled(wrapped, None)
            result = await tool.on_invoke_tool(wrapped, json.dumps({"ref": ref}))
            assert json.loads(result) == {key: ref, "status": "already_inline"}

    asyncio.run(run())


@pytest.mark.parametrize("research", [False, True])
def test_page_coverage_merges_gaps_and_accepts_more_than_three_reads(
    monkeypatch, research
):
    invocation = memory(Settings(provider="deepseek", model="fixture"), "manager")
    source = invocation.memory.case.evidence[0].model_copy(update={"text": "证" * 450})
    if research:
        tool, ref = tools.read_research, str(uuid4())
        invocation.memory.specialists[ref] = "public_web"
        monkeypatch.setattr(
            tools.runs, "agent_result", lambda *_: {"result": source.text}
        )
    else:
        tool, ref = tools.read_evidence, source.id
        invocation.grant([ref])
        monkeypatch.setattr(RunMemory, "records", lambda *_: [source])

    async def run():
        invocation.show_page(ref, evidence.page(source.text, 0, 80))
        wrapped = context(tool.name, invocation)
        for offset in (390, 80, 144, 208, 272, 336):
            assert tool.is_enabled(wrapped, None)
            arguments = json.dumps({"ref": ref, "offset": offset, "limit": 64})
            page = json.loads(await tool.on_invoke_tool(wrapped, arguments))
            assert page["text"] == source.text[offset : offset + 64]
            if offset == 390:
                assert page["next_offset"] is None and ref not in invocation.inline_refs
        assert ref in invocation.inline_refs
        assert not tool.is_enabled(wrapped, None)

    asyncio.run(run())


def test_mcp_native_tools_preserve_allowlist_and_canonical_result(monkeypatch):
    opened = []
    calls = []
    saved = []

    class FakeServer(MCPServerStreamableHttp):
        async def __aenter__(self):
            opened.append(self.name)
            return self

        async def __aexit__(self, *_):
            pass

        async def list_tools(self, **_):
            schema = {"type": "object", "properties": {"limit": {"type": "integer"}}}
            if self.name == "apify":
                return [
                    Tool(name=name, inputSchema=schema)
                    for name in (
                        "get-dataset-items",
                        "get-actor-run",
                        "unapproved-actor",
                    )
                ]
            return [
                Tool(name="lookup", inputSchema=schema),
                Tool(
                    name="write",
                    inputSchema=schema,
                    annotations=ToolAnnotations(readOnlyHint=False),
                ),
            ]

        async def call_tool(self, tool_name, arguments, **_):
            calls.append((self.name, tool_name, arguments))
            return CallToolResult(
                content=[TextContent(type="text", text="长内容" * 600)],
                structuredContent={
                    "id": "actor-run",
                    "status": "SUCCEEDED",
                    "defaultDatasetId": "dataset",
                },
            )

    @asynccontextmanager
    async def no_db_meter(ctx, *, search):
        assert not search and ctx.context.role == "public_web"
        yield

    def save(_memory, records):
        saved.extend(records)

    async def run():
        base = Settings(provider="deepseek", model="fixture", evidence_preview_chars=80)
        async with plugins.public_mcp_tools(base) as default:
            assert default == [] and opened == []
        enabled = base.model_copy(
            update={"mcp_plugins": ("social-research", "enterprise-research")}
        )
        with pytest.raises(ConfigurationError, match="APIFY_TOKEN"):
            async with plugins.public_mcp_tools(enabled):
                raise AssertionError("unexpected MCP connection")
        monkeypatch.setenv("APIFY_TOKEN", "fixture-apify-key")
        monkeypatch.setenv("QCC_API_KEY", "fixture-qcc-key")
        async with plugins.public_mcp_tools(enabled) as configured:
            by_name = {tool.name: tool for tool in configured}
            assert set(by_name) == {
                "apify_get-dataset-items",
                "apify_get-actor-run",
                "qcc-company_lookup",
                "qcc-risk_lookup",
            }
            lookup = by_name["apify_get-dataset-items"]
            assert isinstance(lookup, FunctionTool) and lookup.params_json_schema[
                "properties"
            ]["limit"] == {"type": "integer"}
            result = json.loads(
                await lookup.on_invoke_tool(
                    context(lookup.name, memory(enabled)), '{"limit":200}'
                )
            )
            assert result["actor"]["datasetId"] == "dataset"
            assert result["evidence"][0]["next_offset"] == 80
            assert len(result["evidence"][0]["text"]) == 80
            with pytest.raises(Exception, match="public research role"):
                await lookup.on_invoke_tool(
                    context(lookup.name, memory(enabled, "knowledge_base")), "{}"
                )

    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    monkeypatch.delenv("QCC_API_KEY", raising=False)
    monkeypatch.setattr(plugins, "MCPServerStreamableHttp", FakeServer)
    monkeypatch.setattr(plugins, "tool_call", no_db_meter)
    monkeypatch.setattr(RunMemory, "save", save)
    asyncio.run(run())
    assert calls == [("apify", "get-dataset-items", {"limit": 25})]
    assert opened == ["apify", "qcc-company", "qcc-risk"]
    payload = json.loads(saved[0].text)
    assert (
        payload["content"]["text"] == "长内容" * 600
        and payload["structured_content"]["id"] == "actor-run"
    )
    assert saved[0].kind == "tool_output" and saved[0].id.startswith("MCP-")


def test_tavily_uses_approved_window_and_keeps_full_evidence(monkeypatch):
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
        command = '{"query":"西贝","max_results":3}'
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
            "query": "西贝",
            "max_results": 3,
            "include_raw_content": "markdown",
            "start_date": "2025-09-10",
            "end_date": "2025-09-30",
        }
    ]
    assert saved[0].text == "原文" * 500 and saved[0].id.startswith("WEB-")
