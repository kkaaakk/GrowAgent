"""Generic evidence tools: paginated re-reads and real web search."""

import asyncio
import json
import os
from typing import Annotated, Literal

import httpx
from agents import RunContextWrapper, function_tool
from agents.tool_context import ToolContext
from pydantic import Field, ValidationError

from por.config import ConfigurationError
from por.data_platform import evidence
from por.harness import Invocation, tool_call
from por.workspace import Workspace, WorkspaceError

EvidenceId = Annotated[str, Field(pattern=evidence.REFERENCE_PATTERN)]
Offset = Annotated[int, Field(ge=0)]
PageLimit = Annotated[int, Field(ge=64, le=2400)]
FilePath = Annotated[str, Field(min_length=1, max_length=500)]
FileContent = Annotated[str, Field(max_length=200000)]
FileVersion = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def workspace(context: ToolContext[Invocation]):
    run = context.context.memory
    return Workspace.get(run.settings).user(run.user_id)


def failure(error: WorkspaceError) -> str:
    return json.dumps(
        {"error": error.code, "detail": str(error)}, ensure_ascii=False
    )


@function_tool(strict_mode=False, failure_error_function=None)
async def list_files(
    context: ToolContext[Invocation],
    path: Annotated[str, Field(min_length=1, max_length=500)] = ".",
    recursive: bool = False,
) -> str:
    """列出用户工作空间中的文件或目录。path 使用相对路径；只能访问 memory/、wiki/、documents/。"""
    try:
        async with tool_call(context, search=False):
            result = await asyncio.to_thread(
                workspace(context).list, path, recursive=recursive
            )
    except WorkspaceError as exc:
        return failure(exc)
    return json.dumps(result, ensure_ascii=False)


@function_tool(strict_mode=False, failure_error_function=None)
async def search_files(
    context: ToolContext[Invocation],
    query: Annotated[str, Field(min_length=1, max_length=200)],
    path: Annotated[str, Field(min_length=1, max_length=500)] = ".",
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
) -> str:
    """按关键词搜索文件名和文本内容，返回匹配行。path 使用相对路径。"""
    try:
        async with tool_call(context, search=False):
            result = await asyncio.to_thread(
                workspace(context).search, query, path, limit=limit
            )
    except WorkspaceError as exc:
        return failure(exc)
    return json.dumps(result, ensure_ascii=False)


@function_tool(strict_mode=False, failure_error_function=None)
async def read_file(
    context: ToolContext[Invocation],
    path: FilePath,
    offset: Offset = 0,
    limit: Annotated[int, Field(ge=0, le=24000)] = 0,
) -> str:
    """读取指定文本文件，可按字符偏移分段读取。返回内容、总长度、下一偏移和 version。"""
    try:
        async with tool_call(context, search=False):
            result = await asyncio.to_thread(
                workspace(context).read, path, offset, limit or None
            )
    except WorkspaceError as exc:
        return failure(exc)
    return json.dumps(result, ensure_ascii=False)


@function_tool(strict_mode=False, failure_error_function=None)
async def write_file(
    context: ToolContext[Invocation],
    path: FilePath,
    content: FileContent,
) -> str:
    """在 wiki/ 创建新文件。已存在的文件请先 read_file 再用 edit_file。memory/ 与 documents/ 只读。"""
    try:
        async with tool_call(context, search=False):
            space = workspace(context)
            async with space.writing():
                result = await asyncio.to_thread(space.create, path, content)
    except WorkspaceError as exc:
        return failure(exc)
    return json.dumps(result, ensure_ascii=False)


@function_tool(strict_mode=False, failure_error_function=None)
async def edit_file(
    context: ToolContext[Invocation],
    path: FilePath,
    content: FileContent,
    expected_version: FileVersion,
) -> str:
    """修改 wiki/ 已有文件。expected_version 必须来自最近一次 read_file，避免覆盖并发修改。"""
    try:
        async with tool_call(context, search=False):
            space = workspace(context)
            async with space.writing():
                result = await asyncio.to_thread(
                    space.edit, path, content, expected_version
                )
    except WorkspaceError as exc:
        return failure(exc)
    return json.dumps(result, ensure_ascii=False)


def can_read_evidence(context: RunContextWrapper[Invocation], agent: object) -> bool:
    invocation = context.context
    return bool(invocation.memory.evidence_ids - invocation.inline_refs)


@function_tool(
    strict_mode=False, failure_error_function=None, is_enabled=can_read_evidence
)
async def read_evidence(
    context: ToolContext[Invocation],
    ref: EvidenceId,
    offset: Offset = 0,
    limit: PageLimit = 1200,
) -> str:
    """仅在已有证据不足以核对关键事实时，按字符偏移回查原文。next_offset 为 null 表示页已到末尾。"""
    invocation = context.context
    if ref not in invocation.memory.evidence_ids:
        return '{"error":"Evidence unavailable in this Run. Search again."}'
    if ref in invocation.inline_refs:
        return json.dumps({"id": ref, "status": "already_inline"})
    async with tool_call(context, search=False):
        try:
            (record,) = await asyncio.to_thread(invocation.memory.records, [ref])
        except LookupError:
            return '{"error":"Evidence unavailable in this Run. Search again."}'
    invocation.grant([ref])
    page = evidence.page(record.text, offset, limit)
    invocation.show_page(ref, page)
    return json.dumps({"id": ref, **page}, ensure_ascii=False)


def search_error(_context, error):
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 400:
        return '{"error":"Search rejected. Use descriptive keywords instead of a bare URL or site filter."}'
    raise error


@function_tool(strict_mode=False, failure_error_function=search_error)
async def tavily_search(
    context: ToolContext[Invocation],
    query: Annotated[str, Field(min_length=1, max_length=400)],
    max_results: Literal[1, 2, 3, 4, 5] = 4,
) -> str:
    """用主题关键词检索公开网页，不要只传 URL 或 site 限定符。保留 URL 和提供方返回的正文。"""
    invocation = context.context
    if not invocation.memory.settings.tavily_enabled:
        return '{"error":"Tavily is not enabled."}'
    key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not key:
        raise ConfigurationError("Set TAVILY_API_KEY when Tavily is enabled.")
    async with tool_call(context, search=True):
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                "https://api.tavily.com/search",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "query": query,
                    "max_results": max_results,
                    "include_raw_content": "markdown",
                },
            )
            response.raise_for_status()
        records = []
        for item in response.json().get("results", []):
            text = item.get("raw_content") or item.get("content")
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                records.append(
                    evidence.record_result(
                        "public_web",
                        item.get("title") or "Tavily 网页结果",
                        text,
                        "Tavily 网页检索",
                        url=item.get("url"),
                    )
                )
            except ValidationError:
                continue
        return await invocation.collect(records)
