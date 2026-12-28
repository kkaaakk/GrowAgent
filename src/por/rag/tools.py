"""The two personal-knowledge tools exposed to business agents."""

from __future__ import annotations

import asyncio
import json
from typing import Annotated

from agents import function_tool
from agents.tool_context import ToolContext
from pydantic import Field

from por import observability
from por.data_platform import evidence
from por.data_platform.documents import DocumentError, DocumentNotFound
from por.harness import Invocation, tool_call

DocumentId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")]
ChunkId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,159}$")]
Offset = Annotated[int, Field(ge=0)]
PageLimit = Annotated[int, Field(ge=64, le=2400)]


def _error(code: str, detail: str | None = None) -> str:
    payload = {"error": code}
    if detail:
        payload["detail"] = detail
    return json.dumps(payload, ensure_ascii=False)


def _source(result: dict) -> str:
    locator = result.get("locator") or {}
    parts = [f"个人资料 {result.get('document_title', result.get('document_id', ''))}"]
    pages = locator.get("pages") or ([locator["page"]] if locator.get("page") else [])
    if pages:
        parts.append("第 " + "/".join(str(page) for page in pages) + " 页")
    section = locator.get("section")
    if section:
        parts.append(f"章节 {section}")
    spans = locator.get("spans") or []
    if spans:
        parts.append(f"字符 {spans[0].get('char_start')}-{spans[-1].get('char_end')}")
    parts.append(f"chunk {result.get('chunk_id', '')}")
    return " · ".join(str(part) for part in parts)


def _read_locator(title: str, locator: dict, chunk_id: str | None = None) -> str:
    parts = [f"个人资料 {title}"]
    pages = locator.get("pages") or ([locator["page"]] if locator.get("page") else [])
    if pages:
        parts.append("第 " + "/".join(str(page) for page in pages) + " 页")
    section = locator.get("section")
    if section:
        parts.append(f"章节 {section}")
    spans = locator.get("spans") or []
    if spans:
        parts.append(f"字符 {spans[0].get('char_start')}-{spans[-1].get('char_end')}")
    elif "offset" in locator:
        parts.append(f"字符 {locator.get('offset')}-{locator.get('end')}")
    if chunk_id:
        parts.append(f"chunk {chunk_id}")
    return " · ".join(str(part) for part in parts)


@function_tool(strict_mode=False, failure_error_function=None)
async def search_knowledge(
    context: ToolContext[Invocation],
    query: Annotated[str, Field(min_length=1, max_length=400)],
    limit: Annotated[int, Field(ge=1, le=10)] = 5,
) -> str:
    """检索当前用户上传的个人资料（课程、简历、项目文档等），返回真实文档与来源位置。"""
    invocation = context.context
    run = invocation.memory
    if not run.settings.rag_enabled:
        return _error("rag_disabled", "Personal knowledge retrieval is disabled.")
    if not run.retrieval_personal:
        return _error(
            "retrieval_disabled",
            "Personal knowledge retrieval is disabled for this Run.",
        )
    if run.rag_searches >= 3:
        return _error(
            "search_limit",
            "本次 Run 已检索 3 次。请使用已有证据，直接回答或完成 Wiki 沉淀，不要重复检索。",
        )
    scope = None
    if run.attachments:
        scope = [
            a["document_id"]
            for a in run.attachments
            if a["processing_status"] == "ready"
        ]
        if not scope:
            return _error("attachments_pending", "附件暂不可检索，请等待索引完成或重试")
    from por.rag.service import search_documents

    try:
        async with tool_call(context, search=True):
            run.rag_searches += 1
            run.knowledge_calls += 1
            rag_handle = observability.rag_search_start(
                run,
                context.tool_call_id,
                backend="cloud_zilliz" if run.settings.cloud else "local_milvus",
                scope_kind="attachments" if run.attachments else "all",
                scope_document_count=len(scope) if scope else 0,
                top_k=limit,
            )
            metrics = {} if rag_handle is not None else None
            if metrics is not None:
                metrics["stage"] = "setup"
            options = {"top_k": limit, "document_ids": scope}
            if metrics is not None:
                options["metrics"] = metrics
            try:
                outcome = await asyncio.to_thread(
                    search_documents,
                    run.settings,
                    run.user_id,
                    query,
                    **options,
                )
            except BaseException as exc:
                observability.rag_search_end(
                    run,
                    rag_handle,
                    status=(
                        "cancelled"
                        if isinstance(exc, asyncio.CancelledError)
                        else "failed"
                    ),
                    metrics=metrics,
                    error_type=type(exc).__name__,
                )
                raise
            observability.rag_search_end(
                run,
                rag_handle,
                status=(
                    "degraded" if (metrics or {}).get("rerank_degraded") else "ok"
                ),
                metrics=metrics,
            )
            records = []
            for result in outcome["results"]:
                records.append(
                    evidence.record_result(
                        "synthetic_internal",
                        f"{result['document_title']} · {result['chunk_id']}",
                        result["text"],
                        _source(result),
                        document_id=result["document_id"],
                        chunk_id=result["chunk_id"],
                    )
                )
            if getattr(run, "telemetry", None) is not None:
                previews = json.loads(
                    await invocation.collect(records, tool_call_id=context.tool_call_id)
                )
            else:
                previews = json.loads(await invocation.collect(records))
    except DocumentError as exc:
        return _error("knowledge_error", str(exc))
    except Exception:
        return _error(
            "rag_error", "知识库服务暂不可用，请检查连接或集群是否休眠，稍后重试"
        )
    rows = []
    for preview, result in zip(previews, outcome["results"], strict=False):
        rows.append(
            {
                "evidence_id": preview["id"],
                "document_id": result["document_id"],
                "document_title": result["document_title"],
                "file_type": result["file_type"],
                "chunk_id": result["chunk_id"],
                "chunk_index": result["chunk_index"],
                "locator": result["locator"],
                "score": result["score"],
                "retrieval": result["retrieval"],
                "text": preview["text"],
                "total_chars": preview["total_chars"],
                "next_offset": preview["next_offset"],
            }
        )
    return json.dumps(
        {
            "query": query,
            "results": rows,
            "returned": len(rows),
            "candidate_k": outcome["candidate_k"],
            "latency_ms": outcome["latency_ms"],
            "note": "以下仅是相似度最高的候选片段，不保证包含答案。证据已被本 Run 授权；需要全文时调用 read_evidence 或 read_document。若候选不支持结论，必须明确说明资料不足，不得把无关候选当作依据，也不得把资料未记载推断为事实否定；引用只使用真正支持结论的 evidence_id。",
        },
        ensure_ascii=False,
    )


@function_tool(strict_mode=False, failure_error_function=None)
async def read_document(
    context: ToolContext[Invocation],
    document_id: DocumentId,
    chunk_id: ChunkId | None = None,
    offset: Offset = 0,
    limit: PageLimit = 1200,
) -> str:
    """按文档与真实来源位置回查个人资料原文；chunk_id 与 offset 至少理解其一。"""
    invocation = context.context
    run = invocation.memory
    if not run.settings.rag_enabled:
        return _error("rag_disabled", "Personal knowledge retrieval is disabled.")
    if not run.retrieval_personal:
        return _error(
            "retrieval_disabled",
            "Personal knowledge retrieval is disabled for this Run.",
        )
    if run.attachments and document_id not in {
        a["document_id"] for a in run.attachments if a["processing_status"] == "ready"
    }:
        return _error("out_of_scope", "只能回查本轮指定附件")
    from por.rag.service import read_document as read_personal

    try:
        async with tool_call(context, search=False):
            run.knowledge_calls += 1
            read_handle = observability.rag_read_start(
                run,
                context.tool_call_id,
                read_mode="chunk" if chunk_id else "page",
                offset=offset,
                limit=limit,
            )
            try:
                result = await asyncio.to_thread(
                    read_personal,
                    run.settings,
                    run.user_id,
                    document_id,
                    chunk_id=chunk_id,
                    offset=offset,
                    limit=limit,
                )
            except BaseException as exc:
                observability.rag_read_end(
                    run,
                    read_handle,
                    status=(
                        "cancelled"
                        if isinstance(exc, asyncio.CancelledError)
                        else "failed"
                    ),
                    error_type=type(exc).__name__,
                )
                raise
            observability.rag_read_end(
                run,
                read_handle,
                status="ok",
                returned_chars=len(result.get("text") or ""),
            )
            document = result["document"]
            record = evidence.record_result(
                "synthetic_internal",
                f"{document['title']} · 原文",
                result["text"],
                _read_locator(
                    document["title"], result["locator"], result.get("chunk_id")
                ),
                document_id=document["document_id"],
                chunk_id=result.get("chunk_id"),
            )
            if getattr(run, "telemetry", None) is not None:
                preview = json.loads(
                    await invocation.collect([record], tool_call_id=context.tool_call_id)
                )[0]
            else:
                preview = json.loads(await invocation.collect([record]))[0]
    except DocumentNotFound as exc:
        return _error("not_found", str(exc))
    except DocumentError as exc:
        return _error("document_error", str(exc))
    except Exception as exc:
        return _error("rag_error", type(exc).__name__)
    return json.dumps(
        {
            "evidence_id": preview["id"],
            "document_id": document["document_id"],
            "document_title": document["title"],
            "file_type": document["file_type"],
            "chunk_id": result["chunk_id"],
            "locator": result["locator"],
            "text": preview["text"],
            "offset": result["offset"],
            "total_chars": result["total_chars"],
            "next_offset": result["next_offset"],
            "note": "全文通过 read_evidence 分页读取。",
        },
        ensure_ascii=False,
    )
