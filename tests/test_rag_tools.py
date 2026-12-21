"""RAG tools reuse Run budgets, evidence previews and authenticated ownership."""

import asyncio
import json
from uuid import uuid4

from agents.tool_context import ToolContext

from por.config import Settings
from por.harness import Invocation, RunMemory
from por.rag import service, tools


def invocation(tmp_path):
    settings = Settings(
        provider="dashscope",
        model="fixture",
        workspace_dir=str(tmp_path),
        rag_enabled=True,
    )
    value = Invocation(RunMemory(str(uuid4()), settings, "alice", str(uuid4())))

    async def collect(items):
        value.grant([item.id for item in items])
        return json.dumps(
            [
                {
                    "id": item.id,
                    "kind": item.kind,
                    "title": item.title,
                    "locator": item.locator,
                    "text": item.text[:20],
                    "offset": 0,
                    "total_chars": len(item.text),
                    "next_offset": 20 if len(item.text) > 20 else None,
                }
                for item in items
            ],
            ensure_ascii=False,
        )

    value.collect = collect
    return value


def context(name, value, arguments):
    return ToolContext(
        context=value,
        tool_name=name,
        tool_call_id="call-" + name,
        tool_arguments=arguments,
    )


def call(tool, value, **arguments):
    return json.loads(
        asyncio.run(
            tool.on_invoke_tool(
                context(tool.name, value, json.dumps(arguments, ensure_ascii=False)),
                json.dumps(arguments, ensure_ascii=False),
            )
        )
    )


def test_search_knowledge_returns_real_sources_and_uses_budget(tmp_path, monkeypatch):
    value = invocation(tmp_path)
    seen = {}

    def fake_search(settings, user_id, query, **kwargs):
        seen["user"] = user_id
        seen["query"] = query
        return {
            "query": query,
            "results": [
                {
                    "rank": 1,
                    "chunk_id": "doc-0000-abc",
                    "document_id": "doc",
                    "document_title": "PulseFlow 设计",
                    "file_type": "md",
                    "chunk_index": 0,
                    "text": "使用 MySQL 唯一键和本地事务实现事件幂等入库。",
                    "locator": {
                        "spans": [{"char_start": 0, "char_end": 20}],
                        "headings": ["已确认方案"],
                        "page": None,
                        "section": "已确认方案",
                    },
                    "score": 0.5,
                    "retrieval": "hybrid_rrf",
                    "token_count": 12,
                }
            ],
            "candidate_k": 20,
            "returned": 1,
            "latency_ms": 12.0,
        }

    monkeypatch.setattr(service, "search_documents", fake_search)
    result = call(tools.search_knowledge, value, query="事件幂等", limit=5)
    assert result["returned"] == 1
    row = result["results"][0]
    assert row["document_id"] == "doc"
    assert row["chunk_id"] == "doc-0000-abc"
    assert row["locator"]["section"] == "已确认方案"
    assert row["evidence_id"].startswith("KB-")
    assert seen == {"user": "alice", "query": "事件幂等"}
    usage = asyncio.run(value.memory.budget.finish())
    assert usage["tool_calls"] == 1 and usage["search_calls"] == 1


def test_read_document_pages_and_rejects_unknown_owner(tmp_path, monkeypatch):
    value = invocation(tmp_path)
    seen = {}

    def fake_read(settings, user_id, document_id, **kwargs):
        seen["user"] = user_id
        return {
            "document": {
                "document_id": document_id,
                "title": "简历",
                "file_type": "pdf",
            },
            "chunk_id": kwargs.get("chunk_id"),
            "locator": {"page": 2, "spans": [{"char_start": 100, "char_end": 220}]},
            "text": "负责数据仓库建设，支撑 12 个业务报表。",
            "offset": 100,
            "total_chars": 400,
            "next_offset": 220,
        }

    monkeypatch.setattr(service, "read_document", fake_read)
    result = call(
        tools.read_document,
        value,
        document_id="doc",
        chunk_id="doc-0000-abc",
    )
    assert result["document_title"] == "简历"
    assert result["locator"]["page"] == 2
    assert result["evidence_id"].startswith("KB-")
    assert seen["user"] == "alice"

    def missing(settings, user_id, document_id, **kwargs):
        from por.data_platform.documents import DocumentNotFound

        raise DocumentNotFound("Knowledge document not found.")

    monkeypatch.setattr(service, "read_document", missing)
    denied = call(tools.read_document, value, document_id="other")
    assert denied["error"] == "not_found"


def test_attachments_scope_and_cloud_failure(tmp_path, monkeypatch):
    value = invocation(tmp_path)
    value.memory.attachments = [{"document_id": "one", "processing_status": "pending"}]
    calls = []

    def search(*args, **kwargs):
        calls.append(kwargs["document_ids"])
        raise TimeoutError("private detail")

    monkeypatch.setattr(service, "search_documents", search)
    assert (
        call(tools.search_knowledge, value, query="test")["error"]
        == "attachments_pending"
    )
    assert not calls
    value.memory.attachments[0]["processing_status"] = "ready"
    err = call(tools.search_knowledge, value, query="test")
    assert err["error"] == "rag_error" and "private detail" not in str(err)
    assert calls == [["one"]]
    assert (
        call(tools.read_document, value, document_id="two")["error"] == "out_of_scope"
    )
    value.memory.retrieval_personal = False
    assert (
        call(tools.search_knowledge, value, query="test")["error"]
        == "retrieval_disabled"
    )
    assert len(calls) == 1
