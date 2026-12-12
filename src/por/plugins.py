"""The two optional, public-research MCP integrations from the original POR project."""

import json
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace

from agents import FunctionTool
from agents.exceptions import ModelBehaviorError
from agents.mcp import MCPServerStreamableHttp
from agents.mcp.util import MCPToolCustomDataContext, MCPUtil
from agents.tool_context import ToolContext

from por.config import ConfigurationError, Settings
from por.data_platform import evidence
from por.harness import Invocation, tool_call

_ACTORS = (
    "zen-studio/douyin-search-scraper",
    "zen-studio/rednote-search-scraper",
    "zhorex/weibo-scraper",
    "get-actor-run",
    "get-dataset-items",
)
_APIFY_TOOLS = {name.replace("/", "--") for name in _ACTORS}
_APIFY_READS = {"get-actor-run", "get-dataset-items"}
_SERVERS = {
    "social-research": (
        ("apify", "https://mcp.apify.com?tools=" + ",".join(_ACTORS), "APIFY_TOKEN"),
    ),
    "enterprise-research": (
        ("qcc-company", "https://agent.qcc.com/mcp/company/stream", "QCC_API_KEY"),
        ("qcc-risk", "https://agent.qcc.com/mcp/risk/stream", "QCC_API_KEY"),
    ),
}
_current_result: ContextVar[dict | None] = ContextVar("por_mcp_result", default=None)


def _capture_result(event: MCPToolCustomDataContext) -> None:
    target = _current_result.get()
    if target is not None:
        target.update(content=event.tool_output, is_error=event.is_error)
        if event.structured_content is not None:
            target["structured_content"] = dict(event.structured_content)


@asynccontextmanager
async def public_mcp_tools(settings: Settings):
    servers = []
    for plugin in settings.mcp_plugins:
        for name, url, env in _SERVERS[plugin]:
            credential = os.environ.get(env, "").strip()
            if not credential:
                raise ConfigurationError(
                    f"Set {env} in the worker when {plugin} is enabled."
                )
            servers.append((name, url, credential))

    async with AsyncExitStack() as stack:
        tools = []
        seen = set()
        for name, url, credential in servers:
            server = await stack.enter_async_context(
                MCPServerStreamableHttp(
                    name=name,
                    params={
                        "url": url,
                        "headers": {"Authorization": f"Bearer {credential}"},
                        "timeout": 30,
                    },
                    client_session_timeout_seconds=30,
                    use_structured_content=False,
                    custom_data_extractor=_capture_result,
                )
            )
            for item in await server.list_tools():
                tool_name = item.name.replace("/", "--")
                if name == "apify" and tool_name not in _APIFY_TOOLS:
                    continue
                if (
                    name != "apify"
                    and getattr(item.annotations, "read_only_hint", None) is False
                ):
                    continue
                public_name = re.sub(r"[^a-zA-Z0-9_-]", "_", f"{name}_{tool_name}")[:64]
                if public_name in seen:
                    raise ConfigurationError(
                        "Enabled MCP tools must have distinct names."
                    )
                seen.add(public_name)
                native = MCPUtil.to_function_tool(
                    item,
                    server,
                    False,
                    failure_error_function=None,
                    tool_name_override=public_name,
                )
                tools.append(_externalize(native, name, tool_name))
        yield tools


def _externalize(tool: FunctionTool, server: str, method: str) -> FunctionTool:
    async def invoke(context: ToolContext[Invocation], arguments: str) -> str:
        invocation = context.context
        if invocation.role != "public_web":
            raise ModelBehaviorError("This MCP tool requires the public research role.")
        if (
            server == "apify"
            and method == "get-dataset-items"
            and "limit" in tool.params_json_schema.get("properties", {})
        ):
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                raise ModelBehaviorError("Expected a JSON object.")
            limit = args.get("limit", 25)
            if type(limit) is not int or limit < 1:
                raise ModelBehaviorError("Dataset limit must be a positive integer.")
            arguments = json.dumps({**args, "limit": min(limit, 25)})

        async with tool_call(
            context, search=server != "apify" or method not in _APIFY_READS
        ):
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
            result = await invocation.collect([record])
            # Actor routing metadata remains visible even when the body is paged.
            if server == "apify":
                hint = _actor_progress(captured)
                if hint:
                    return json.dumps(
                        {"evidence": json.loads(result), "actor": hint},
                        ensure_ascii=False,
                    )
            return result

    return replace(tool, on_invoke_tool=invoke)


def _actor_progress(result: dict) -> dict:
    payload = result.get("structured_content")
    content = result.get("content")
    text = content.get("text") if isinstance(content, dict) else content
    if not payload and isinstance(text, str):
        try:
            payload = json.loads(text)
        except ValueError:
            return {}
    if not isinstance(payload, dict):
        return {}
    if isinstance(payload.get("data"), dict):
        payload = payload["data"]
    return {
        key: value
        for key, value in {
            "runId": payload.get("runId") or payload.get("id"),
            "status": payload.get("status") or payload.get("actorStatus"),
            "datasetId": payload.get("datasetId") or payload.get("defaultDatasetId"),
        }.items()
        if isinstance(value, str)
    }
