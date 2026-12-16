"""MCP server connections, tool discovery and externalized tool results."""

import json
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace

from agents import FunctionTool
from agents.exceptions import ModelBehaviorError
from agents.mcp import MCPServerStreamableHttp
from agents.mcp.util import MCPToolCustomDataContext, MCPUtil
from agents.tool_context import ToolContext

from por.config import ConfigurationError
from por.data_platform import evidence
from por.harness import Invocation, tool_call

_current_result: ContextVar[dict | None] = ContextVar("por_mcp_result", default=None)


@dataclass(frozen=True)
class McpServer:
    """One Streamable HTTP MCP server and the environment variable holding its token."""

    name: str
    url: str
    token_env: str


def _capture_result(event: MCPToolCustomDataContext) -> None:
    target = _current_result.get()
    if target is not None:
        target.update(content=event.tool_output, is_error=event.is_error)
        if event.structured_content is not None:
            target["structured_content"] = dict(event.structured_content)


@asynccontextmanager
async def mcp_tools(servers: tuple[McpServer, ...]):
    """Connect the given MCP servers and expose their tools as SDK function tools."""
    async with AsyncExitStack() as stack:
        tools = []
        seen = set()
        for server in servers:
            credential = os.environ.get(server.token_env, "").strip()
            if not credential:
                raise ConfigurationError(
                    f"Set {server.token_env} before connecting MCP server {server.name}."
                )
            session = await stack.enter_async_context(
                MCPServerStreamableHttp(
                    name=server.name,
                    params={
                        "url": server.url,
                        "headers": {"Authorization": f"Bearer {credential}"},
                        "timeout": 30,
                    },
                    client_session_timeout_seconds=30,
                    use_structured_content=False,
                    custom_data_extractor=_capture_result,
                )
            )
            for item in await session.list_tools():
                public_name = re.sub(
                    r"[^a-zA-Z0-9_-]", "_", f"{server.name}_{item.name}"
                )[:64]
                if public_name in seen:
                    raise ConfigurationError(
                        "Connected MCP servers must expose distinct tool names."
                    )
                seen.add(public_name)
                native = MCPUtil.to_function_tool(
                    item,
                    session,
                    False,
                    failure_error_function=None,
                    tool_name_override=public_name,
                )
                tools.append(_externalize(native, server.name, item.name))
        yield tools


def _externalize(tool: FunctionTool, server: str, method: str) -> FunctionTool:
    async def invoke(context: ToolContext[Invocation], arguments: str) -> str:
        invocation = context.context
        async with tool_call(context, search=True):
            captured: dict = {}
            token = _current_result.set(captured)
            try:
                returned = await tool.on_invoke_tool(context, arguments)
            finally:
                _current_result.reset(token)
            if captured.get("is_error"):
                raise ModelBehaviorError("The MCP server returned a tool error.")
            if not captured:
                captured = {"content": returned}
            full_text = json.dumps(captured, ensure_ascii=False)
            record = evidence.record_result(
                "tool_output", tool.name, full_text, f"MCP {server}/{method}"
            )
            return await invocation.collect([record])

    return replace(tool, on_invoke_tool=invoke)
