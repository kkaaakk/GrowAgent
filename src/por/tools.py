"""Generic evidence tools: paginated re-reads and real web search."""

import asyncio
import json
import os
from pathlib import Path
from typing import Annotated, Literal

import httpx
from agents import RunContextWrapper, function_tool
from agents.tool_context import ToolContext
from pydantic import Field, ValidationError

from por import observability, wiki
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


def _index_warning(index: dict) -> dict:
    if index.get("error"):
        return {"index_updated": False, "index_error": index["error"]}
    return {"index_updated": True, "index_pages": index.get("pages")}


def _authorised_text(run) -> str:
    parts = [getattr(run, "user_message", "") or ""]
    try:
        if run.evidence_ids:
            parts.extend(record.text for record in run.records(list(run.evidence_ids)))
    except Exception:
        # The current Run still has the user message and page body; a failed
        # evidence lookup must not turn a legitimate write into a crash.
        pass
    return "\n\n".join(parts)


def _create_wiki(space, path: str, content: str, run, call_id=None) -> dict:
    relative = wiki.member_path(path)
    prepared = wiki.prepare_page(
        content, run=run, fallback_title=Path(relative).stem
    )
    wiki.validate_metrics(prepared, _authorised_text(run))
    result = space.create(wiki.workspace_path(relative), prepared)
    persisted = run.record_wiki_change(
        relative,
        wiki.parse_metadata(prepared)["title"],
        "created",
        result.get("version"),
    )
    try:
        index = wiki.refresh_index(space)
    except Exception as exc:
        index = {"error": f"{type(exc).__name__}"}
    observability.record_wiki_operation(
        run,
        call_id,
        operation="create",
        changed=True,
        version_updated=bool(result.get("version")),
        index_updated=not bool(index.get("error")),
        persist_ok=bool(persisted),
        deferred=not bool(persisted),
    )
    return {**result, "path": f"wiki/{relative}", **_index_warning(index)}


def _edit_wiki(space, path: str, content: str, expected: str, run, call_id=None) -> dict:
    relative = wiki.member_path(path)
    existing = space.read(wiki.workspace_path(relative))["content"]
    prepared = wiki.prepare_page(
        content,
        run=run,
        existing=existing,
        fallback_title=Path(relative).stem,
    )
    wiki.validate_metrics(prepared, _authorised_text(run))
    result = space.edit(wiki.workspace_path(relative), prepared, expected)
    persisted = run.record_wiki_change(
        relative,
        wiki.parse_metadata(prepared)["title"],
        "updated",
        result.get("version"),
    )
    try:
        index = wiki.refresh_index(space)
    except Exception as exc:
        index = {"error": f"{type(exc).__name__}"}
    new_version = result.get("version")
    updated = bool(new_version) and new_version != expected
    observability.record_wiki_operation(
        run,
        call_id,
        operation="update",
        changed=updated,
        version_updated=updated,
        index_updated=not bool(index.get("error")),
        persist_ok=bool(persisted),
        deferred=not bool(persisted),
    )
    return {**result, "path": f"wiki/{relative}", **_index_warning(index)}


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
    invocation = context.context
    run = invocation.memory
    target = path.strip()
    if target.startswith("./"):
        target = target[2:]
    is_wiki = target == "wiki" or target.startswith("wiki/")
    try:
        async with tool_call(context, search=False):
            result = await asyncio.to_thread(
                workspace(context).read, path, offset, limit or None
            )
    except WorkspaceError as exc:
        if is_wiki:
            observability.record_wiki_operation(
                run,
                context.tool_call_id,
                operation="read",
                error_code=getattr(exc, "code", "workspace_error"),
                failed=True,
            )
        return failure(exc)
    if is_wiki:
        observability.record_wiki_operation(
            run, context.tool_call_id, operation="read"
        )
    return json.dumps(result, ensure_ascii=False)


@function_tool(strict_mode=False, failure_error_function=None)
async def write_file(
    context: ToolContext[Invocation],
    path: FilePath,
    content: FileContent,
) -> str:
    """在 wiki/ 创建新 Wiki 页面，必须包含 YAML Front Matter（title、summary、tags）。"""
    invocation = context.context
    run = invocation.memory
    if not invocation.wiki_write:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="create",
            error_code="write_forbidden",
            failed=True,
        )
        return '{"error":"write_forbidden","detail":"Delegated agents cannot write the Wiki."}'
    if run.wiki_no_save:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="create",
            error_code="wiki_no_save",
            failed=True,
        )
        return '{"error":"wiki_no_save","detail":"The user asked not to save in this turn."}'
    if not run.wiki_auto_save and not run.wiki_explicit_save:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="create",
            error_code="wiki_auto_save_disabled",
            failed=True,
        )
        return '{"error":"wiki_auto_save_disabled","detail":"Only an explicit user request can write the Wiki now."}'
    try:
        async with tool_call(context, search=False):
            space = workspace(context)
            async with space.writing():
                result = await asyncio.to_thread(
                    _create_wiki,
                    space,
                    path,
                    content,
                    invocation.memory,
                    context.tool_call_id,
                )
    except wiki.WikiPathError as exc:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="create",
            error_code="path_denied",
            failed=True,
        )
        return json.dumps(
            {"error": "path_denied", "detail": str(exc)}, ensure_ascii=False
        )
    except wiki.WikiMetadataError as exc:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="create",
            error_code="wiki_metadata_invalid",
            failed=True,
        )
        return json.dumps(
            {"error": "wiki_metadata_invalid", "detail": str(exc)},
            ensure_ascii=False,
        )
    except WorkspaceError as exc:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="create",
            error_code=getattr(exc, "code", "workspace_error"),
            failed=True,
        )
        return failure(exc)
    return json.dumps(result, ensure_ascii=False)


@function_tool(strict_mode=False, failure_error_function=None)
async def edit_file(
    context: ToolContext[Invocation],
    path: FilePath,
    content: FileContent,
    expected_version: FileVersion,
) -> str:
    """修改 wiki/ 已有页面。expected_version 必须来自最近一次 read_file。"""
    invocation = context.context
    run = invocation.memory
    if not invocation.wiki_write:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="update",
            error_code="write_forbidden",
            failed=True,
        )
        return '{"error":"write_forbidden","detail":"Delegated agents cannot write the Wiki."}'
    if run.wiki_no_save:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="update",
            error_code="wiki_no_save",
            failed=True,
        )
        return '{"error":"wiki_no_save","detail":"The user asked not to save in this turn."}'
    if not run.wiki_auto_save and not run.wiki_explicit_save:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="update",
            error_code="wiki_auto_save_disabled",
            failed=True,
        )
        return '{"error":"wiki_auto_save_disabled","detail":"Only an explicit user request can write the Wiki now."}'
    try:
        async with tool_call(context, search=False):
            space = workspace(context)
            async with space.writing():
                result = await asyncio.to_thread(
                    _edit_wiki,
                    space,
                    path,
                    content,
                    expected_version,
                    invocation.memory,
                    context.tool_call_id,
                )
    except wiki.WikiPathError as exc:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="update",
            error_code="path_denied",
            failed=True,
        )
        return json.dumps(
            {"error": "path_denied", "detail": str(exc)}, ensure_ascii=False
        )
    except wiki.WikiMetadataError as exc:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="update",
            error_code="wiki_metadata_invalid",
            failed=True,
        )
        return json.dumps(
            {"error": "wiki_metadata_invalid", "detail": str(exc)},
            ensure_ascii=False,
        )
    except WorkspaceError as exc:
        observability.record_wiki_operation(
            run,
            context.tool_call_id,
            operation="update",
            error_code=getattr(exc, "code", "workspace_error"),
            failed=True,
        )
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
    observability.record_evidence_page_read(invocation.memory, offset)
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
    if not invocation.memory.retrieval_web:
        return '{"error":"retrieval_disabled","detail":"Web retrieval is disabled for this Run."}'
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
        if getattr(invocation.memory, "telemetry", None) is not None:
            return await invocation.collect(
                records, tool_call_id=context.tool_call_id
            )
        return await invocation.collect(records)
