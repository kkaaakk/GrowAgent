"""Generic MCP discovery, wrapping and result externalization."""

import asyncio
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from agents import FunctionTool
from agents.mcp import MCPServerStreamableHttp
from agents.tool_context import ToolContext
from mcp.types import CallToolResult, TextContent, Tool

from por import plugins
from por.config import ConfigurationError, Settings
from por.harness import Invocation, RunMemory


def memory(settings):
    return Invocation(RunMemory(str(uuid4()), settings, "owner", str(uuid4())))


def context(name, invocation):
    return ToolContext(
        context=invocation,
        tool_name=name,
        tool_call_id="fixture-call",
        tool_arguments="{}",
    )


def test_mcp_servers_are_configured_wrapped_and_externalized(monkeypatch):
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
            return [
                Tool(name="lookup", inputSchema=schema),
                Tool(name="fetch", inputSchema=schema),
            ]

        async def call_tool(self, tool_name, arguments, **_):
            calls.append((self.name, tool_name, arguments))
            return CallToolResult(
                content=[TextContent(type="text", text="长内容" * 600)],
                structuredContent={"id": "row"},
            )

    @asynccontextmanager
    async def no_db_meter(_context, *, search):
        assert search
        yield

    def save(_memory, records):
        saved.extend(records)

    async def run():
        base = Settings(provider="deepseek", model="fixture", evidence_preview_chars=80)
        with pytest.raises(
            ConfigurationError, match="DEMO_MCP_TOKEN"
        ):
            async with plugins.mcp_tools(
                (plugins.McpServer("demo", "https://mcp.test/demo", "DEMO_MCP_TOKEN"),)
            ):
                raise AssertionError("unexpected MCP connection")
        monkeypatch.setenv("DEMO_MCP_TOKEN", "fixture-token")
        async with plugins.mcp_tools(
            (plugins.McpServer("demo", "https://mcp.test/demo", "DEMO_MCP_TOKEN"),)
        ) as configured:
            by_name = {tool.name: tool for tool in configured}
            assert set(by_name) == {"demo_lookup", "demo_fetch"}
            lookup = by_name["demo_lookup"]
            assert isinstance(lookup, FunctionTool)
            assert lookup.params_json_schema["properties"]["limit"] == {
                "type": "integer"
            }
            result = json.loads(
                await lookup.on_invoke_tool(
                    context(lookup.name, memory(base)), '{"limit":200}'
                )
            )
            assert result[0]["next_offset"] == 80
            assert len(result[0]["text"]) == 80

    monkeypatch.delenv("DEMO_MCP_TOKEN", raising=False)
    monkeypatch.setattr(plugins, "MCPServerStreamableHttp", FakeServer)
    monkeypatch.setattr(plugins, "tool_call", no_db_meter)
    monkeypatch.setattr(RunMemory, "save", save)
    asyncio.run(run())
    assert calls == [("demo", "lookup", {"limit": 200})]
    assert opened == ["demo"]
    assert saved[0].kind == "tool_output" and saved[0].id.startswith("MCP-")
