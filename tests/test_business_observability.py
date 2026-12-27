"""Phase 05.2 business-module observability: RAG, worker, context, memory, wiki."""

import asyncio
import hashlib
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
from agents.tool_context import ToolContext
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from por import agents, db, models, observability
from por.config import Settings
from por.harness import Invocation, RunMemory
from por.memory import FileMemory
from por.rag import service
from por.rag.tools import read_document as rag_read_document
from por.rag.tools import search_knowledge
from por.tools import read_file, write_file

ALICE = {"Authorization": "Bearer alice-business-observability"}


def _enable(monkeypatch, exporter, **overrides):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LANGFUSE_TRACING_ENVIRONMENT", "test")
    options = dict(
        provider="dashscope",
        model="qwen-plus",
        observability_enabled=True,
        max_model_calls=32,
        max_tool_calls=16,
        max_search_calls=8,
    )
    options.update(overrides)
    settings = Settings(**options)
    observability.reset()
    assert observability.configure(settings, span_exporter=exporter)
    return settings


@pytest.fixture
def exporter():
    span_exporter = InMemorySpanExporter()
    observability.reset()
    yield span_exporter
    observability.reset()


def _take(exporter):
    observability.flush()
    spans = list(exporter.get_finished_spans())
    exporter.clear()
    return spans


def _meta(span, key):
    raw = span.attributes.get(f"langfuse.observation.metadata.{key}")
    return None if raw is None else json.loads(raw)


def _named(spans, name):
    return [span for span in spans if span.name == name]


def _root(spans):
    roots = [span for span in spans if span.name == "growagent.run"]
    assert len(roots) == 1
    return roots[0]


def _fake_run(settings):
    return RunMemory(str(uuid4()), settings, "alice", str(uuid4()))


def _tool_context(tool_name, invocation, call_id, arguments):
    return ToolContext(
        context=invocation,
        tool_name=tool_name,
        tool_call_id=call_id,
        tool_arguments=arguments,
    )


def test_disabled_business_hooks_are_safe(monkeypatch):
    observability.reset()
    monkeypatch.delenv("OBSERVABILITY_ENABLED", raising=False)
    settings = Settings(provider="dashscope", model="qwen-plus")
    run = _fake_run(settings)
    assert observability.start_run(run) is None
    assert observability.rag_search_start(
        run, "call", backend="cloud_zilliz", scope_kind="all",
        scope_document_count=0, top_k=5,
    ) is None
    observability.rag_search_end(run, None, status="ok", metrics={"mode": "hybrid_rrf"})
    assert observability.rag_read_start(
        run, "call", read_mode="chunk", offset=0, limit=1200
    ) is None
    observability.rag_read_end(run, None, status="ok", returned_chars=10)
    observability.context_compress_start(
        run, history_messages=0, kept_messages=0, history_turns=0,
        kept_turns=0, chars_before=0,
    )
    observability.record_context_skip(run, "skipped_turns")
    observability.record_input_filter(run, summary=True, memory=True)
    observability.note_tool_externalization(
        run, "call", externalized=True, original_chars=10,
        first_returned_chars=5, externalized_chars=5, save_ms=1, save_failed=False,
    )
    observability.record_evidence_page_read(run, 1200)
    os_read = observability.memory_read_start(run)
    observability.memory_read_end(run, os_read, status="ok", chars=0)
    upd = observability.memory_update_start(run)
    observability.memory_update_end(run, upd, status="unchanged")
    comp = observability.memory_compress_start(run)
    observability.memory_compress_end(run, comp, status="ok")
    observability.record_wiki_operation(run, "call", operation="create", failed=True)
    observability.record_wiki_preference(run, True)
    observability.record_wiki_backfill(run, 1)
    observability.record_wiki_persist_failure(run)
    cite = observability.citation_start(run, evidence_count=0)
    observability.citation_end(run, cite, status="empty", no_answer=True)
    assert observability.start_worker_task(
        settings, document_id="doc", attempt_key="doc:gen"
    ) is None


def test_rag_tool_spans_externalization_and_privacy(monkeypatch, exporter, tmp_path):
    settings = _enable(
        monkeypatch,
        exporter,
        rag_enabled=True,
        workspace_dir=str(tmp_path),
        evidence_preview_chars=64,
    )
    run = _fake_run(settings)
    run.save = lambda items: None
    telemetry = observability.start_run(run)
    assert telemetry is not None
    invocation = Invocation(run)

    def fake_search(settings_arg, user_id, query, **kwargs):
        metrics = kwargs.get("metrics")
        if metrics is not None:
            metrics.update(
                {
                    "stage": "complete",
                    "mode": "hybrid_rrf",
                    "embedding_ms": 4.4,
                    "search_ms": 7.6,
                    "validation_ms": 1.2,
                    "rerank_ms": 0.0,
                    "candidate_k": 20,
                    "rrf_k": 60,
                    "candidate_count": 3,
                    "validated_count": 1,
                    "filtered_count": 2,
                    "returned_count": 1,
                    "empty_recall": False,
                    "empty_result": False,
                    "rerank_degraded": False,
                }
            )
        return {
            "query": query,
            "results": [
                {
                    "rank": 1,
                    "chunk_id": "SECRET_CHUNK",
                    "document_id": "SECRET_DOC",
                    "document_title": "SECRET_TITLE",
                    "file_type": "txt",
                    "chunk_index": 0,
                    "text": "SECRET_BODY " * 30,
                    "locator": {"page": 1},
                    "score": 0.8,
                    "retrieval": "hybrid_rrf",
                    "token_count": 60,
                }
            ],
            "candidate_k": 20,
            "returned": 1,
            "embedding_ms": 4.4,
            "search_ms": 7.6,
            "validation_ms": 1.2,
            "rerank_ms": 0.0,
            "latency_ms": 13.2,
        }

    def fake_read(settings_arg, user_id, document_id, **kwargs):
        return {
            "document": {
                "document_id": document_id,
                "title": "SECRET_READ_TITLE",
                "file_type": "txt",
            },
            "chunk_id": kwargs.get("chunk_id"),
            "locator": {"page": 2},
            "text": "SECRET_READ_BODY " * 10,
            "offset": 0,
            "total_chars": 180,
            "next_offset": 180,
        }

    monkeypatch.setattr(service, "search_documents", fake_search)
    monkeypatch.setattr(service, "read_document", fake_read)

    async def scenario():
        telemetry.agent_started("learning")
        telemetry.tool_started("learning", "search_knowledge", "call_search")
        arguments = json.dumps({"query": "SECRET_QUERY_TEXT", "limit": 5})
        ctx = _tool_context("search_knowledge", invocation, "call_search", arguments)
        payload = json.loads(
            await search_knowledge.on_invoke_tool(ctx, arguments)
        )
        assert payload["returned"] == 1
        assert payload["query"] == "SECRET_QUERY_TEXT"
        telemetry.tool_finished("call_search", failed=False)

        telemetry.tool_started("learning", "read_document", "call_read")
        read_args = json.dumps({"document_id": "SECRET_DOC", "chunk_id": "CHUNK_1"})
        read_ctx = _tool_context(
            "read_document", invocation, "call_read", read_args
        )
        read_payload = json.loads(
            await rag_read_document.on_invoke_tool(read_ctx, read_args)
        )
        assert read_payload["document_id"] == "SECRET_DOC"
        telemetry.tool_finished("call_read", failed=False)
        telemetry.agent_finished("learning")
        usage = await run.budget.finish()
        observability.finish_run(
            run,
            telemetry,
            status="completed",
            usage=usage,
            route="learning",
            agent="learning",
        )

    asyncio.run(scenario())
    spans = _take(exporter)
    root = _root(spans)
    assert _meta(root, "externalizedCalls") == 2
    tool_search = _named(spans, "tool.search_knowledge")[0]
    rag_search = _named(spans, "rag.search")[0]
    assert rag_search.parent.span_id == tool_search.context.span_id
    assert _meta(rag_search, "ragBackend") == "local_milvus"
    assert _meta(rag_search, "scopeKind") == "all"
    assert _meta(rag_search, "topK") == 5
    assert _meta(rag_search, "retrievalMode") == "hybrid_rrf"
    assert _meta(rag_search, "embeddingMs") == 4
    assert _meta(rag_search, "searchMs") == 8
    assert _meta(rag_search, "validationMs") == 1
    assert _meta(rag_search, "candidateCount") == 3
    assert _meta(rag_search, "validatedCount") == 1
    assert _meta(rag_search, "filteredCount") == 2
    assert _meta(rag_search, "returnedCount") == 1
    assert _meta(rag_search, "emptyRecall") is False
    assert _meta(rag_search, "emptyResult") is False
    assert _meta(rag_search, "rerankDegraded") is False
    assert _meta(rag_search, "status") == "ok"

    assert _meta(tool_search, "externalized") is True
    assert _meta(tool_search, "originalChars") >= 360
    assert _meta(tool_search, "firstReturnedChars") == 64
    assert _meta(tool_search, "externalizedChars") == (
        _meta(tool_search, "originalChars") - 64
    )
    assert _meta(tool_search, "saveFailed") is False
    assert isinstance(_meta(tool_search, "saveMs"), int)

    tool_read = _named(spans, "tool.read_document")[0]
    rag_read = _named(spans, "rag.read")[0]
    assert rag_read.parent.span_id == tool_read.context.span_id
    assert _meta(rag_read, "readMode") == "chunk"
    assert _meta(rag_read, "returnedChars") == len("SECRET_READ_BODY " * 10)
    assert _meta(rag_read, "status") == "ok"
    assert _meta(tool_read, "externalized") is True

    payload = json.dumps([dict(span.attributes) for span in spans])
    for marker in (
        "SECRET_QUERY_TEXT",
        "SECRET_CHUNK",
        "SECRET_DOC",
        "SECRET_TITLE",
        "SECRET_BODY",
        "SECRET_READ_TITLE",
        "SECRET_READ_BODY",
    ):
        assert marker not in payload


def test_rag_tool_failure_stage_and_empty_result_spans(monkeypatch, exporter, tmp_path):
    settings = _enable(
        monkeypatch,
        exporter,
        rag_enabled=True,
        workspace_dir=str(tmp_path),
    )
    run = _fake_run(settings)
    run.save = lambda items: None
    telemetry = observability.start_run(run)
    invocation = Invocation(run)

    def failing_search(settings_arg, user_id, query, **kwargs):
        metrics = kwargs.get("metrics")
        if metrics is not None:
            metrics["stage"] = "embedding"
        raise TimeoutError("SECRET_FAILURE_DETAIL")

    monkeypatch.setattr(service, "search_documents", failing_search)

    async def scenario():
        telemetry.agent_started("learning")
        telemetry.tool_started("learning", "search_knowledge", "call_fail")
        arguments = json.dumps({"query": "anything"})
        ctx = _tool_context("search_knowledge", invocation, "call_fail", arguments)
        payload = json.loads(await search_knowledge.on_invoke_tool(ctx, arguments))
        assert payload["error"] == "rag_error"
        assert "SECRET_FAILURE_DETAIL" not in json.dumps(payload)
        telemetry.tool_finished("call_fail", failed=True)
        telemetry.agent_finished("learning")
        usage = await run.budget.finish()
        observability.finish_run(
            run, telemetry, status="completed", usage=usage,
            route="learning", agent="learning",
        )

    asyncio.run(scenario())
    spans = _take(exporter)
    _root(spans)
    rag_search = _named(spans, "rag.search")[0]
    tool_span = _named(spans, "tool.search_knowledge")[0]
    assert rag_search.parent.span_id == tool_span.context.span_id
    assert _meta(rag_search, "status") == "failed"
    assert _meta(rag_search, "failureStage") == "embedding"
    assert _meta(rag_search, "errorType") == "TimeoutError"
    assert "SECRET_FAILURE_DETAIL" not in json.dumps(
        [dict(s.attributes) for s in spans]
    )


def test_search_documents_metrics_modes_and_failures(monkeypatch):
    settings = Settings(
        provider="dashscope",
        model="qwen-plus",
        rag_enabled=True,
        rag_reranker_enabled=True,
        rag_top_k=2,
        rag_candidate_k=20,
    )

    class Docs:
        def ready_documents(self, user_id, ids):
            return {
                "doc": {"document_id": "doc", "title": "SECRET_TITLE",
                        "file_type": "txt"},
            } if "doc" in ids else {}

        def chunk_rows(self, ids):
            rows = {}
            for chunk_id in ids:
                if chunk_id == "bad":
                    continue
                rows[chunk_id] = {
                    "chunk_id": chunk_id,
                    "document_id": "doc",
                    "user_id": "alice",
                    "chunk_index": 0,
                    "text": "SECRET_TEXT",
                    "locator": {"page": 1},
                    "token_count": 2,
                }
            return rows

    hits = [
        {"chunk_id": "c1", "document_id": "doc", "score": 0.9},
        {"chunk_id": "c2", "document_id": "doc", "score": 0.8},
        {"chunk_id": "bad", "document_id": "doc", "score": 0.1},
    ]
    state = {"hits": hits, "rerank_error": False}

    class Index:
        def ensure_collection(self, create=True):
            return self

        def search(self, user_id, vector, query, **kwargs):
            return {
                "results": list(state["hits"]),
                "candidate_count": 20,
                "search_ms": 3.5,
            }

    class Embedder:
        def encode_query(self, query):
            return np.zeros(4, dtype=np.float32)

    class Reranker:
        def score(self, query, texts):
            if state["rerank_error"]:
                raise RuntimeError("SECRET_RERANK_ERROR")
            return [0.7, 0.2]

    monkeypatch.setattr(service, "_documents", lambda s, lib: Docs())
    monkeypatch.setattr(service, "embedder", lambda s: Embedder())
    monkeypatch.setattr(service, "index", lambda s: Index())
    monkeypatch.setattr(service, "reranker", lambda s: Reranker())

    metrics = {}
    outcome = service.search_documents(
        settings, "alice", "SECRET_QUERY", top_k=2, metrics=metrics
    )
    assert outcome["returned"] == 2
    assert metrics["mode"] == "hybrid_rrf_rerank"
    assert metrics["candidate_count"] == 3
    assert metrics["validated_count"] == 2
    assert metrics["filtered_count"] == 1
    assert metrics["returned_count"] == 2
    assert metrics["empty_recall"] is False
    assert metrics["empty_result"] is False
    assert metrics["rerank_degraded"] is False
    assert metrics["stage"] == "complete"
    assert "SECRET_QUERY" not in json.dumps(metrics)

    state["rerank_error"] = True
    metrics = {}
    outcome = service.search_documents(settings, "alice", "q", metrics=metrics)
    assert metrics["rerank_degraded"] is True
    assert metrics["mode"] == "hybrid_rrf"
    assert outcome["returned"] == 2

    state["rerank_error"] = False
    state["hits"] = []
    metrics = {}
    service.search_documents(settings, "alice", "q", metrics=metrics)
    assert metrics["empty_recall"] is True
    assert metrics["empty_result"] is True
    assert metrics["candidate_count"] == 0

    class FailingEmbedder:
        def encode_query(self, query):
            raise RuntimeError("SECRET_EMBED_ERROR")

    monkeypatch.setattr(service, "embedder", lambda s: FailingEmbedder())
    metrics = {}
    with pytest.raises(RuntimeError):
        service.search_documents(settings, "alice", "q", metrics=metrics)
    assert metrics["stage"] == "embedding"

    def broken_docs(settings_arg, library):
        raise RuntimeError("SECRET_DOC_ERROR")

    monkeypatch.setattr(service, "_documents", broken_docs)
    metrics = {}
    with pytest.raises(RuntimeError):
        service.search_documents(settings, "alice", "q", metrics=metrics)
    assert metrics["stage"] == "setup"


class _FakeChatCompletions:
    def __init__(self, responses):
        self.responses = responses

    async def create(self, **kwargs):
        value = self.responses.pop(0)
        if isinstance(value, BaseException):
            raise value
        return SimpleNamespace(
            usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=value), finish_reason="stop"
                )
            ],
        )


class _FakeChatClient:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=_FakeChatCompletions(responses))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def test_context_compression_span_outcomes_and_degrade(monkeypatch, exporter):
    settings = _enable(
        monkeypatch, exporter, recent_turns=1, summary_threshold_chars=1
    )
    run = _fake_run(settings)
    telemetry = observability.start_run(run)
    turn = SimpleNamespace(memory=run, summary="", boundary=0)
    history = [
        {"role": "user", "content": "SECRET_OLD_USER"},
        {"role": "assistant", "content": "SECRET_OLD_ASSISTANT"},
        {"role": "user", "content": "SECRET_NEW_USER"},
        {"role": "assistant", "content": "SECRET_NEW_ASSISTANT"},
    ]
    client = _FakeChatClient(["SECRET_SUMMARY_TEXT"])

    asyncio.run(agents.compress(client, turn, history))
    assert turn.summary == "SECRET_SUMMARY_TEXT"
    assert turn.boundary == 2
    usage = asyncio.run(run.budget.finish())
    observability.finish_run(
        run, telemetry, status="completed", usage=usage,
        route="learning", agent="learning",
    )
    spans = _take(exporter)
    root = _root(spans)
    assert _meta(root, "contextCompressOutcome") == "triggered_ok"
    assert _meta(root, "contextBoundary") == 2
    span = _named(spans, "context.compress")[0]
    assert span.parent.span_id == root.context.span_id
    assert _meta(span, "historyMessages") == 4
    assert _meta(span, "historyTurns") == 2
    assert _meta(span, "keptMessages") == 2
    assert _meta(span, "keptTurns") == 1
    assert _meta(span, "compressed") is True
    assert _meta(span, "triggerReason") == "history_window_exceeded"
    assert _meta(span, "charsBefore") > 0
    assert _meta(span, "charsAfter") == len("SECRET_SUMMARY_TEXT")
    assert _meta(span, "summaryChars") == len("SECRET_SUMMARY_TEXT")
    assert _meta(span, "status") == "ok"
    assert len(_named(spans, "llm.summary")) == 1
    assert "SECRET_SUMMARY_TEXT" not in json.dumps(
        [dict(s.attributes) for s in spans]
    )
    assert "SECRET_OLD_USER" not in json.dumps(
        [dict(s.attributes) for s in spans]
    )

    # Skipped by turns: no span, root-only outcome.
    run_skip = _fake_run(settings)
    telemetry_skip = observability.start_run(run_skip)
    turn_skip = SimpleNamespace(memory=run_skip, summary="", boundary=0)
    asyncio.run(
        agents.compress(
            _FakeChatClient([]), turn_skip, [{"role": "user", "content": "x"}]
        )
    )
    usage_skip = asyncio.run(run_skip.budget.finish())
    observability.finish_run(
        run_skip, telemetry_skip, status="completed", usage=usage_skip
    )
    spans = _take(exporter)
    assert _meta(_root(spans), "contextCompressOutcome") == "skipped_turns"
    assert not _named(spans, "context.compress")

    # Degraded compression: span ends degraded, root marks triggered_failed.
    run_bad = _fake_run(settings)
    telemetry_bad = observability.start_run(run_bad)
    turn_bad = SimpleNamespace(memory=run_bad, summary="old", boundary=1)
    bad_history = [
        {"role": "assistant", "content": "prior"},
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
    ]
    asyncio.run(
        agents.compress(
            _FakeChatClient([RuntimeError("SECRET_MODEL_DOWN")]),
            turn_bad,
            bad_history,
        )
    )
    assert turn_bad.summary == "old"
    usage_bad = asyncio.run(run_bad.budget.finish())
    observability.finish_run(
        run_bad, telemetry_bad, status="completed", usage=usage_bad
    )
    spans = _take(exporter)
    assert _meta(_root(spans), "contextCompressOutcome") == "triggered_failed"
    span = _named(spans, "context.compress")[0]
    assert _meta(span, "status") == "degraded"
    assert _meta(span, "compressed") is False
    assert _meta(span, "errorType") == "RuntimeError"
    assert "SECRET_MODEL_DOWN" not in json.dumps(
        [dict(s.attributes) for s in spans]
    )


def test_memory_read_update_compress_and_root_markers(monkeypatch, exporter, tmp_path):
    settings = _enable(
        monkeypatch,
        exporter,
        memory_enabled=True,
        memory_profile_chars=80,
        memory_progress_chars=80,
        workspace_dir=str(tmp_path),
    )
    run = _fake_run(settings)
    telemetry = observability.start_run(run)
    memory = FileMemory(root=str(tmp_path))
    profile = "SECRET_PROFILE_CONTENT " + "很长" * 80
    compressed = "SECRET_PROFILE_CONTENT compressed"
    responses = [
        json.dumps({"profile": profile, "progress": "# 进展\nSECRET_PROGRESS"}, ensure_ascii=False),
        json.dumps({"profile": compressed, "progress": "# 进展\nSECRET_PROGRESS"}, ensure_ascii=False),
    ]
    monkeypatch.setattr(
        models, "model_client", lambda settings_arg: _FakeChatClient(responses)
    )

    async def scenario():
        snapshot = await memory.load(run)
        assert snapshot is not None and snapshot["chars"] == 0
        stats = {}
        await memory.update(
            run,
            "记住 SECRET_MEMORY_USER_MESSAGE",
            "SECRET_MEMORY_ANSWER",
            [],
            stats,
        )
        return stats

    stats = asyncio.run(scenario())
    assert stats["update"]["status"] == "updated"
    assert stats["update"]["profile_chars"] <= 80
    usage = asyncio.run(run.budget.finish())
    observability.finish_run(
        run, telemetry, status="completed", usage=usage,
        route="learning", agent="learning",
    )
    spans = _take(exporter)
    root = _root(spans)
    assert isinstance(_meta(root, "memoryUpdateMs"), int)
    read_span = _named(spans, "memory.read")[0]
    assert read_span.parent.span_id == root.context.span_id
    assert _meta(read_span, "status") == "ok"
    assert _meta(read_span, "hasExisting") is False
    assert _meta(read_span, "memoryChars") == 0
    update_span = _named(spans, "memory.update")[0]
    assert update_span.parent.span_id == root.context.span_id
    assert _meta(update_span, "status") == "updated"
    assert _meta(update_span, "changed") is True
    assert _meta(update_span, "changedFiles") == 2
    assert _meta(update_span, "charsBefore") == 0
    assert _meta(update_span, "charsAfter") > 0
    compress_span = _named(spans, "memory.compress")[0]
    assert compress_span.parent.span_id == update_span.context.span_id
    assert _meta(compress_span, "status") == "ok"
    assert _meta(compress_span, "charsBefore") > _meta(compress_span, "charsAfter")
    assert len(_named(spans, "llm.memory")) == 2
    assert _meta(root, "modelCalls") == 0
    payload = json.dumps([dict(s.attributes) for s in spans])
    for marker in (
        "SECRET_PROFILE_CONTENT",
        "SECRET_PROGRESS",
        "SECRET_MEMORY_USER_MESSAGE",
        "SECRET_MEMORY_ANSWER",
        "profile.md",
        "progress.md",
    ):
        assert marker not in payload


def test_context_input_filter_and_citation_spans(monkeypatch, exporter):
    settings = _enable(monkeypatch, exporter)
    run = _fake_run(settings)
    telemetry = observability.start_run(run)
    observability.record_input_filter(run, summary=True, memory=True, attachments=True)
    handle = observability.citation_start(run, evidence_count=3)
    observability.citation_end(
        run,
        handle,
        status="ok",
        candidate_count=3,
        valid_count=1,
        invalid_count=2,
        removed_count=2,
    )
    usage = asyncio.run(run.budget.finish())
    observability.finish_run(
        run, telemetry, status="completed", usage=usage,
        route="learning", agent="learning",
    )
    spans = _take(exporter)
    root = _root(spans)
    assert _meta(root, "inputFilterCalls") == 1
    assert _meta(root, "summaryInjected") is True
    assert _meta(root, "memoryInjected") is True
    assert _meta(root, "attachmentsInjected") is True
    span = _named(spans, "citation.validate")[0]
    assert span.parent.span_id == root.context.span_id
    assert _meta(span, "citationEvidenceCount") == 3
    assert _meta(span, "citationCandidateCount") == 3
    assert _meta(span, "citationValidCount") == 1
    assert _meta(span, "citationInvalidCount") == 2
    assert _meta(span, "citationRemovedCount") == 2
    assert _meta(span, "noAnswer") is False
    assert _meta(span, "status") == "ok"


@pytest.fixture(scope="module")
def business_database():
    if not os.environ.get("POR_TEST_DATABASE_URL"):
        pytest.skip("requires a PostgreSQL test server")
    url = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = "grow_biz_" + uuid4().hex[:12]
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield url.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


class _FakeEmbedder:
    def __init__(self):
        self.calls = 0

    def encode_documents(self, texts):
        self.calls += 1
        return np.ones((len(texts), 1024), dtype=np.float32)


class _FakeIndex:
    def __init__(self):
        self.upserts = 0
        self.deletes = 0
        self.fail_upsert = 0

    def ensure_collection(self, create=True):
        return self

    def upsert_document(self, user_id, document_id, file_type, chunks, vectors):
        self.upserts += 1
        if self.fail_upsert:
            self.fail_upsert -= 1
            raise RuntimeError("SECRET_WORKER_UPSERT_ERROR")
        return {"chunk_count": len(chunks), "elapsed_ms": 1.0, "collection": "c"}

    def delete_document(self, user_id, document_id):
        self.deletes += 1


def test_worker_ingest_trace_retry_isolation_and_failopen(
    monkeypatch, exporter, tmp_path, business_database
):
    from por.data_platform.documents import KnowledgeDocuments
    from por.rag import embedding, milvus, worker

    monkeypatch.setenv("POR_DATABASE_URL", business_database)
    monkeypatch.setenv("POR_WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setenv("POR_RAG_MODE", "cloud")
    monkeypatch.setenv("POR_RAG_COLLECTION", "ga_v4_unit_" + uuid4().hex[:8])
    monkeypatch.setenv("POR_RAG_MILVUS_URI", "https://fixture.invalid")
    monkeypatch.setenv("POR_RAG_MILVUS_TOKEN", "fixture-token")
    monkeypatch.setenv("POR_ENABLE_RAG", "true")
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LANGFUSE_TRACING_ENVIRONMENT", "test")
    monkeypatch.setenv("POR_KNOWLEDGE_STORAGE_DIR", str(tmp_path / "seed"))
    observability.reset()
    settings = Settings.from_env()
    assert settings.cloud and settings.observability_enabled
    assert observability.configure(settings, span_exporter=exporter)

    lib = KnowledgeDocuments.from_env(settings)
    lib.prepare()
    fake_embedder = _FakeEmbedder()
    fake_index = _FakeIndex()
    monkeypatch.setattr(embedding, "embedder", lambda s: fake_embedder)
    monkeypatch.setattr(milvus, "index", lambda s: fake_index)

    def create_doc(doc_id: str, body: bytes) -> str:
        storage_name = uuid4().hex + ".txt"
        root = lib.user_storage_path("alice")
        root.mkdir(parents=True, exist_ok=True)
        (root / storage_name).write_bytes(body)
        digest = hashlib.sha256(body).hexdigest()
        with lib.engine.begin() as conn:
            conn.execute(
                text(
                    """INSERT INTO por_app.knowledge_documents
                    (document_id,user_id,title,category,organization,data_origin,
                     file_name,file_type,storage_path,file_size,sha256,metadata,
                     is_seed,processing_status)
                    VALUES (:doc,'alice','SECRET_WORKER_TITLE','personal',
                     'personal','synthetic','SECRET_WORKER_NAME.txt','txt',
                     :sp,:size,:sha,'{}'::jsonb,false,'pending')"""
                ),
                {
                    "doc": doc_id,
                    "sp": storage_name,
                    "size": len(body),
                    "sha": digest,
                },
            )
            conn.execute(
                text(
                    """INSERT INTO por_app.rag_jobs
                    (document_id,user_id,version,generation,action)
                    VALUES (:doc,'alice',:version,:gen,'index')"""
                ),
                {
                    "doc": doc_id,
                    "version": lib.cloud_version,
                    "gen": uuid4().hex,
                },
            )
        return doc_id

    body = b"SECRET_WORKER_DOCUMENT_BODY phase 05.2 worker observability"
    doc_id = "doc_" + uuid4().hex[:10]
    create_doc(doc_id, body)
    fake_index.fail_upsert = 1
    assert worker.once(lib)
    assert lib.status("alice", doc_id)["status"] == "processing"
    spans = _take(exporter)
    roots = _named(spans, "rag.task")
    assert len(roots) == 1
    root = roots[0]
    assert _meta(root, "taskHash") == observability.opaque_task(doc_id)
    assert _meta(root, "action") == "index"
    assert _meta(root, "attemptNumber") == 1
    assert _meta(root, "retryCount") == 0
    assert _meta(root, "status") == "retry_scheduled"
    assert _meta(root, "failureStage") == "index_write"
    assert _meta(root, "errorType") == "RuntimeError"
    assert _meta(root, "fileType") == "txt"
    assert _meta(root, "fileSizeBytes") == len(body)
    assert _meta(root, "parseMethod") == "local_txt"
    assert _meta(root, "parseRoute") == "local"
    assert _meta(root, "parsexReason") == "none"
    assert _meta(root, "chunkCount") >= 1
    assert _meta(root, "embeddingBatches") == 1
    assert isinstance(_meta(root, "queueWaitMs"), int)
    assert isinstance(_meta(root, "claimMs"), int)
    assert isinstance(_meta(root, "parseMs"), int)
    assert isinstance(_meta(root, "chunkMs"), int)
    assert isinstance(_meta(root, "embedMs"), int)
    assert _meta(root, "indexMs") is None
    assert _meta(root, "pgSaveMs") is None
    child_names = {span.name for span in spans if span is not root}
    assert {
        "rag.parse",
        "rag.chunk",
        "rag.collection",
        "rag.embed",
        "rag.index",
    } <= child_names
    for span in spans:
        if span is not root:
            assert span.parent.span_id == root.context.span_id
    payload = json.dumps([dict(span.attributes) for span in spans])
    for marker in (
        "SECRET_WORKER_UPSERT_ERROR",
        "SECRET_WORKER_TITLE",
        "SECRET_WORKER_NAME",
        "SECRET_WORKER_DOCUMENT_BODY",
        doc_id,
    ):
        assert marker not in payload
    root_trace_id = format(root.context.trace_id, "032x")

    with lib.engine.begin() as conn:
        conn.execute(
            text("UPDATE por_app.rag_jobs SET due=now() WHERE document_id=:doc"),
            {"doc": doc_id},
        )
    assert worker.once(lib)
    assert lib.status("alice", doc_id)["status"] == "ready"
    spans = _take(exporter)
    roots = _named(spans, "rag.task")
    assert len(roots) == 1
    second = roots[0]
    second_trace_id = format(second.context.trace_id, "032x")
    assert second_trace_id != root_trace_id
    assert _meta(second, "taskHash") == _meta(root, "taskHash")
    assert _meta(second, "attemptNumber") == 2
    assert _meta(second, "retryCount") == 1
    assert _meta(second, "status") == "completed"
    assert _meta(second, "failureStage") is None
    child_names = {span.name for span in spans if span is not second}
    assert "rag.save" in child_names
    root_meta = {
        key.removeprefix("langfuse.observation.metadata."): json.loads(value)
        for key, value in second.attributes.items()
        if key.startswith("langfuse.observation.metadata.")
    }
    assert root_meta["indexMs"] >= 0
    assert root_meta["upsertMs"] >= 0
    assert root_meta["pgSaveMs"] >= 0
    assert root_meta["processMs"] >= 0
    assert root_meta["uploadToReadyMs"] >= 0

    # Observability client failure must not break worker processing.
    doc_fail_open = "doc_" + uuid4().hex[:10]
    create_doc(doc_fail_open, b"fail open worker body")
    client = observability._controller.client
    original = client.start_observation

    def broken(*args, **kwargs):
        raise RuntimeError("SECRET_SDK_FAILURE")

    monkeypatch.setattr(client, "start_observation", broken)
    assert worker.once(lib)
    assert lib.status("alice", doc_fail_open)["status"] == "ready"
    client.start_observation = original
    spans = _take(exporter)
    assert not _named(spans, "rag.task")
    db.engine().dispose()


def test_wiki_tool_spans_and_counters(monkeypatch, exporter, tmp_path):
    import por.harness as harness

    settings = _enable(
        monkeypatch,
        exporter,
        workspace_dir=str(tmp_path),
        wiki_auto_save=True,
    )
    monkeypatch.setattr(harness, "write_wiki_changes", lambda run_id, entries: None)
    run = _fake_run(settings)
    telemetry = observability.start_run(run)
    observability.record_wiki_preference(run, True)
    invocation = Invocation(run)

    async def scenario():
        telemetry.agent_started("learning")
        telemetry.tool_started("learning", "write_file", "call_write")
        arguments = json.dumps(
            {
                "path": "wiki/SECRET_WIKI_PATH.md",
                "content": "---\ntitle: SECRET_WIKI_TITLE\nsummary: s\ntags: [a]\n---\nSECRET_WIKI_BODY",
            },
            ensure_ascii=False,
        )
        ctx = _tool_context("write_file", invocation, "call_write", arguments)
        payload = json.loads(await write_file.on_invoke_tool(ctx, arguments))
        assert "error" not in payload
        telemetry.tool_finished("call_write", failed=False)

        telemetry.tool_started("learning", "read_file", "call_read")
        read_args = json.dumps({"path": "wiki/SECRET_WIKI_PATH.md"})
        read_ctx = _tool_context("read_file", invocation, "call_read", read_args)
        read_payload = json.loads(await read_file.on_invoke_tool(read_ctx, read_args))
        assert "SECRET_WIKI_BODY" in read_payload["content"]
        telemetry.tool_finished("call_read", failed=False)

        telemetry.tool_started("learning", "write_file", "call_bad")
        bad_args = json.dumps(
            {"path": "wiki/bad.md", "content": "---\ntitle: x\n---\n"},
            ensure_ascii=False,
        )
        bad_ctx = _tool_context("write_file", invocation, "call_bad", bad_args)
        bad_payload = json.loads(await write_file.on_invoke_tool(bad_ctx, bad_args))
        assert bad_payload["error"] == "wiki_metadata_invalid"
        telemetry.tool_finished("call_bad", failed=True)
        telemetry.agent_finished("learning")
        usage = await run.budget.finish()
        observability.finish_run(
            run, telemetry, status="completed", usage=usage,
            route="learning", agent="learning",
        )

    asyncio.run(scenario())
    spans = _take(exporter)
    root = _root(spans)
    assert _meta(root, "wikiCreates") == 1
    assert _meta(root, "wikiUpdates") == 0
    assert _meta(root, "wikiReads") == 1
    assert _meta(root, "wikiFailures") == 1
    assert _meta(root, "wikiAutoSave") is True
    write_span = _named(spans, "tool.write_file")[0]
    assert _meta(write_span, "wikiOperation") == "create"
    assert _meta(write_span, "wikiChanged") is True
    assert _meta(write_span, "wikiVersionUpdated") is True
    assert _meta(write_span, "wikiIndexUpdated") is True
    assert _meta(write_span, "wikiPersistOk") is True
    assert _meta(write_span, "wikiDeferred") is False
    read_span = _named(spans, "tool.read_file")[0]
    assert _meta(read_span, "wikiOperation") == "read"
    bad_span = [
        span
        for span in _named(spans, "tool.write_file")
        if _meta(span, "wikiOperation") == "create"
        and _meta(span, "status") == "failed"
    ][0]
    assert _meta(bad_span, "wikiErrorCode") == "wiki_metadata_invalid"
    payload = json.dumps([dict(span.attributes) for span in spans])
    for marker in (
        "SECRET_WIKI_PATH",
        "SECRET_WIKI_TITLE",
        "SECRET_WIKI_BODY",
        "wiki/SECRET",
    ):
        assert marker not in payload
