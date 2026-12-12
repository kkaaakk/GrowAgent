"""Native SDK research tools, with one canonical evidence and pagination path."""

import asyncio
import json
import os
from typing import Annotated, Literal

import httpx
from agents import RunContextWrapper, function_tool
from agents.tool_context import ToolContext
from pydantic import Field, ValidationError

from por import runs
from por.config import ConfigurationError
from por.data_platform import evidence
from por.data_platform.evidence import EvidenceTopic, SourceKind
from por.harness import READS_PER_INVOCATION, Invocation, tool_call

EvidenceId = Annotated[str, Field(pattern=evidence.REFERENCE_PATTERN)]
ResultId = Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
Offset = Annotated[int, Field(ge=0)]
PageLimit = Annotated[int, Field(ge=64, le=2400)]


def needs_replay(context: RunContextWrapper[Invocation], agent: object) -> bool:
    return not context.context.replay_loaded


def can_read_evidence(context: RunContextWrapper[Invocation], agent: object) -> bool:
    invocation = context.context
    return invocation.reads < READS_PER_INVOCATION and bool(
        invocation.memory.evidence_ids - invocation.inline_evidence
    )


def can_read_research(context: RunContextWrapper[Invocation], agent: object) -> bool:
    invocation = context.context
    return invocation.reads < READS_PER_INVOCATION and bool(
        invocation.memory.specialists.keys() - invocation.inline_research
    )


async def _retrieve(
    context: ToolContext[Invocation], kind: SourceKind, topic: EvidenceTopic
) -> str:
    async with tool_call(context, search=True):
        invocation = context.context
        records = [
            item
            for item in invocation.memory.case.evidence
            if item.kind == kind and (topic == "all" or topic in item.topics)
        ]
        output = await invocation.collect(records)
        invocation.replay_loaded = bool(records)
        return output


@function_tool(strict_mode=False, failure_error_function=None, is_enabled=needs_replay)
async def search_public_evidence(
    context: ToolContext[Invocation], topic: EvidenceTopic = "all"
) -> str:
    """检索固定样本的公开报道和监管发布，返回证据 ID 和预览。"""
    return await _retrieve(context, "public_web", topic)


@function_tool(strict_mode=False, failure_error_function=None, is_enabled=needs_replay)
async def search_knowledge_evidence(
    context: ToolContext[Invocation], topic: EvidenceTopic = "all"
) -> str:
    """检索固定样本中标注为合成资料的内部规程。"""
    return await _retrieve(context, "synthetic_internal", topic)


@function_tool(
    strict_mode=False, failure_error_function=None, is_enabled=can_read_evidence
)
async def read_evidence(
    context: ToolContext[Invocation],
    ref: EvidenceId,
    offset: Offset = 0,
    limit: PageLimit = 1200,
) -> str:
    """按字符偏移回查当前 Run 已授权的证据原文。用 next_offset 继续翻页。"""
    invocation = context.context
    if ref not in invocation.memory.evidence_ids:
        return '{"error":"Evidence unavailable in this Run."}'
    if invocation.reads >= READS_PER_INVOCATION:
        return '{"error":"Page reading limit reached. Finish with available evidence."}'
    invocation.reads += 1
    (record,) = await asyncio.to_thread(invocation.memory.records, [ref])
    invocation.grant([ref])
    return json.dumps(
        {"id": ref, **evidence.page(record.text, offset, limit)}, ensure_ascii=False
    )


@function_tool(
    strict_mode=False, failure_error_function=None, is_enabled=can_read_research
)
async def read_research(
    context: ToolContext[Invocation],
    ref: ResultId,
    offset: Offset = 0,
    limit: PageLimit = 1600,
) -> str:
    """按字符偏移读取已提交的专业研究成果。"""
    invocation = context.context
    memory = invocation.memory
    if invocation.role != "manager" or ref not in memory.specialists:
        return '{"error":"Research result unavailable in this invocation."}'
    if invocation.reads >= READS_PER_INVOCATION:
        return '{"error":"Page reading limit reached. Finish with available research."}'
    invocation.reads += 1
    row = await asyncio.to_thread(runs.agent_result, memory.run_id, ref)
    return json.dumps(
        {"research_id": ref, **evidence.page(row["result"], offset, limit)},
        ensure_ascii=False,
    )


@function_tool(strict_mode=False, failure_error_function=None)
async def tavily_search(
    context: ToolContext[Invocation],
    query: Annotated[str, Field(min_length=1, max_length=400)],
    max_results: Literal[1, 2, 3, 4, 5] = 4,
) -> str:
    """在获批案例时间窗内检索真实公开网页，保留 URL 和提供方返回的正文。"""
    invocation = context.context
    if invocation.role != "public_web" or not invocation.memory.settings.tavily_enabled:
        return '{"error":"Tavily is not enabled for this Agent."}'
    key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not key:
        raise ConfigurationError(
            "Set TAVILY_API_KEY in the worker when Tavily is enabled."
        )
    case = invocation.memory.case
    async with tool_call(context, search=True):
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                "https://api.tavily.com/search",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "query": query,
                    "max_results": max_results,
                    "include_raw_content": "markdown",
                    "start_date": case.start.isoformat(),
                    "end_date": case.end.isoformat(),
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
