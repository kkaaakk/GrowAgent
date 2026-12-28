"""Optional, fail-open Langfuse Cloud observability for GrowAgent Runs.

This module is a side-channel: it observes existing Harness, budget and SDK
hooks and never changes business decisions, prompts, model calls or tool
execution. Disabled by default; no Langfuse import or client is created unless
``OBSERVABILITY_ENABLED`` is true and credentials are present.

Only whitelisted, anonymised run metrics leave the process. User messages,
answers, prompts, memory/wiki content, RAG text, tool arguments/results and raw
identities are never passed to the SDK. Two export-stage guards (the SDK mask
callback and ``mask_otel_spans``) enforce the same whitelist defensively.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import perf_counter
from typing import Any
from uuid import UUID

log = logging.getLogger(__name__)

_TRACE_NAME = "GrowAgent Run"
_ROOT_NAME = "growagent.run"
_LANGFUSE_SCOPE = "langfuse-sdk"
_SAFE_TEXT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/\-_]{0,79}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-_]{0,119}$")
_ERROR_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,79}$")
_HEX_HASH = re.compile(r"^[0-9a-f]{12,64}$")

_AGENTS = frozenset({"manager", "learning", "career", "router", "unknown"})
_ROUTES = frozenset({"learning", "career", "manager", "unknown"})
_STATUSES = frozenset(
    {
        "running",
        "completed",
        "failed",
        "cancelled",
        "budget_exceeded",
        "handoff",
        "ok",
        "error",
        "degraded",
        "rejected",
        "unconfirmed",
        "incomplete",
        "unknown",
        "skipped",
        "updated",
        "unchanged",
        "deleted",
        "retry_scheduled",
        "empty",
    }
)
_FIRST_RESPONSE_KINDS = frozenset(
    {"stream_delta", "final_delta_fallback", "non_stream_answer"}
)
_COMPONENTS = frozenset(
    {"router", "manager", "learning", "career", "summary", "memory", "unknown"}
)
_RETRIEVAL_MODES = frozenset({"hybrid_rrf", "hybrid_rrf_rerank"})
_RAG_BACKENDS = frozenset({"cloud_zilliz", "local_milvus"})
_SCOPE_KINDS = frozenset({"all", "attachments"})
_READ_MODES = frozenset({"chunk", "page"})
_PARSE_METHODS = frozenset(
    {
        "local_pdf",
        "local_docx",
        "local_pptx",
        "local_md",
        "local_txt",
        "local_json",
        "local_png",
        "local_jpg",
        "local_jpeg",
        "parsex",
        "docling_pdf",
        "docling_docx",
        "docling_pptx",
        "docling_md",
        "docling_png",
        "docling_jpg",
        "docling_jpeg",
        "native_txt",
        "native_json",
        "unknown",
    }
)
_PARSE_ROUTES = frozenset({"local", "parsex"})
_PARSEX_REASONS = frozenset(
    {
        "none",
        "needs_layout",
        "image_ocr_required",
        "markdown_table_complex",
        "markdown_image_or_html_table",
        "docx_drawing_or_object",
        "docx_complex_table",
        "pptx_slide_target",
        "pptx_shape_or_image",
        "pptx_empty_slide",
        "pdf_garbled_text",
        "pdf_image_may_contain_content",
        "pdf_ruled_table",
        "pdf_complex_vectors",
        "pdf_text_layer_unreadable",
        "pdf_very_short_text",
    }
)
_FILE_TYPES = frozenset(
    {"pdf", "docx", "pptx", "md", "txt", "json", "png", "jpg", "jpeg", "markdown", "unknown"}
)
_ACTIONS = frozenset({"index", "delete"})
_FAILURE_STAGES = frozenset(
    {
        "setup",
        "collection_check",
        "embedding",
        "search",
        "validation",
        "rerank",
        "limit",
        "input_validation",
        "parse",
        "chunk",
        "ensure_collection",
        "index_write",
        "save_processed",
        "delete",
        "attempt_guard",
        "finalize",
        "memory_read",
        "memory_update",
        "memory_compress",
        "context_compress",
        "citation_validate",
    }
)
_WIKI_OPS = frozenset({"create", "update", "read"})
_WIKI_ERROR_CODES = frozenset(
    {
        "path_denied",
        "wiki_metadata_invalid",
        "wiki_no_save",
        "wiki_auto_save_disabled",
        "write_forbidden",
        "not_found",
        "version_conflict",
        "busy",
        "file_exists",
        "too_large",
        "workspace_error",
        "error",
        "unknown",
    }
)
_CONTEXT_OUTCOMES = frozenset(
    {"triggered_ok", "triggered_failed", "skipped_turns", "skipped_chars"}
)
_TRIGGER_REASONS = frozenset({"history_window_exceeded"})

_ALLOWED_METADATA_KEYS = frozenset(
    {
        "runId",
        "sessionHash",
        "taskHash",
        "route",
        "agent",
        "previousAgent",
        "fromAgent",
        "toAgent",
        "toolName",
        "callId",
        "component",
        "model",
        "status",
        "errorType",
        "degraded",
        "latencyMs",
        "ttftMs",
        "durationMs",
        "answerReadyMs",
        "savedMs",
        "firstResponseMs",
        "firstResponseKind",
        "stream",
        "resets",
        "modelCalls",
        "toolCalls",
        "searchCalls",
        "inputTokens",
        "outputTokens",
        "totalTokens",
        "unknownModelUsage",
        "unknownUsage",
        "incomplete",
        "receiptKind",
        "failureStage",
        "action",
        "attemptNumber",
        "retryCount",
        "fileType",
        "fileSizeBytes",
        "pageCount",
        "segmentCount",
        "parseMethod",
        "parseRoute",
        "parsexReason",
        "parsexPolls",
        "parsexPollMs",
        "chunkCount",
        "embeddingBatches",
        "cachedChunks",
        "queueWaitMs",
        "claimMs",
        "parseMs",
        "chunkMs",
        "embedMs",
        "indexMs",
        "pgSaveMs",
        "processMs",
        "uploadToReadyMs",
        "ensureCollectionMs",
        "upsertMs",
        "checkpointMs",
        "retrievalMode",
        "ragBackend",
        "scopeKind",
        "scopeDocumentCount",
        "topK",
        "candidateK",
        "rrfK",
        "embeddingMs",
        "searchMs",
        "validationMs",
        "rerankMs",
        "collectionCheckMs",
        "candidateCount",
        "validatedCount",
        "filteredCount",
        "returnedCount",
        "emptyRecall",
        "emptyResult",
        "rerankDegraded",
        "readMode",
        "offset",
        "limit",
        "returnedChars",
        "historyMessages",
        "keptMessages",
        "historyTurns",
        "keptTurns",
        "compressed",
        "triggerReason",
        "charsBefore",
        "charsAfter",
        "summaryChars",
        "contextBoundary",
        "contextCompressOutcome",
        "inputFilterCalls",
        "summaryInjected",
        "memoryInjected",
        "attachmentsInjected",
        "externalized",
        "originalChars",
        "firstReturnedChars",
        "externalizedChars",
        "saveMs",
        "saveFailed",
        "externalizedCalls",
        "evidencePageReads",
        "hasExisting",
        "memoryChars",
        "changed",
        "changedFiles",
        "profileChars",
        "progressChars",
        "calls",
        "deletedLines",
        "conflict",
        "memoryUpdateMs",
        "wikiOperation",
        "wikiChanged",
        "wikiVersionUpdated",
        "wikiIndexUpdated",
        "wikiPersistOk",
        "wikiDeferred",
        "wikiErrorCode",
        "wikiCreates",
        "wikiUpdates",
        "wikiReads",
        "wikiFailures",
        "wikiPersistFailures",
        "wikiDeferredBackfills",
        "wikiAutoSave",
        "citationEvidenceCount",
        "citationCandidateCount",
        "citationValidCount",
        "citationInvalidCount",
        "citationRemovedCount",
        "noAnswer",
    }
)
_BOOL_METADATA_KEYS = frozenset(
    {
        "degraded",
        "stream",
        "incomplete",
        "unknownUsage",
        "emptyRecall",
        "emptyResult",
        "rerankDegraded",
        "compressed",
        "summaryInjected",
        "memoryInjected",
        "attachmentsInjected",
        "externalized",
        "saveFailed",
        "hasExisting",
        "changed",
        "conflict",
        "wikiChanged",
        "wikiVersionUpdated",
        "wikiIndexUpdated",
        "wikiPersistOk",
        "wikiDeferred",
        "wikiAutoSave",
        "noAnswer",
    }
)
_INT_METADATA_KEYS = frozenset(
    {
        "latencyMs",
        "ttftMs",
        "durationMs",
        "answerReadyMs",
        "savedMs",
        "firstResponseMs",
        "resets",
        "modelCalls",
        "toolCalls",
        "searchCalls",
        "inputTokens",
        "outputTokens",
        "totalTokens",
        "unknownModelUsage",
        "attemptNumber",
        "retryCount",
        "fileSizeBytes",
        "pageCount",
        "segmentCount",
        "parsexPolls",
        "parsexPollMs",
        "chunkCount",
        "embeddingBatches",
        "cachedChunks",
        "queueWaitMs",
        "claimMs",
        "parseMs",
        "chunkMs",
        "embedMs",
        "indexMs",
        "pgSaveMs",
        "processMs",
        "uploadToReadyMs",
        "ensureCollectionMs",
        "upsertMs",
        "checkpointMs",
        "scopeDocumentCount",
        "topK",
        "candidateK",
        "rrfK",
        "embeddingMs",
        "searchMs",
        "validationMs",
        "rerankMs",
        "collectionCheckMs",
        "candidateCount",
        "validatedCount",
        "filteredCount",
        "returnedCount",
        "offset",
        "limit",
        "returnedChars",
        "historyMessages",
        "keptMessages",
        "historyTurns",
        "keptTurns",
        "charsBefore",
        "charsAfter",
        "summaryChars",
        "contextBoundary",
        "inputFilterCalls",
        "originalChars",
        "firstReturnedChars",
        "externalizedChars",
        "saveMs",
        "externalizedCalls",
        "evidencePageReads",
        "memoryChars",
        "changedFiles",
        "profileChars",
        "progressChars",
        "calls",
        "deletedLines",
        "memoryUpdateMs",
        "wikiCreates",
        "wikiUpdates",
        "wikiReads",
        "wikiFailures",
        "wikiPersistFailures",
        "wikiDeferredBackfills",
        "citationEvidenceCount",
        "citationCandidateCount",
        "citationValidCount",
        "citationInvalidCount",
        "citationRemovedCount",
    }
)
_ENUM_FIELDS: dict[str, frozenset[str]] = {
    "route": _ROUTES,
    "status": _STATUSES,
    "firstResponseKind": _FIRST_RESPONSE_KINDS,
    "component": _COMPONENTS,
    "failureStage": _FAILURE_STAGES,
    "action": _ACTIONS,
    "fileType": _FILE_TYPES,
    "parseMethod": _PARSE_METHODS,
    "parseRoute": _PARSE_ROUTES,
    "parsexReason": _PARSEX_REASONS,
    "retrievalMode": _RETRIEVAL_MODES,
    "ragBackend": _RAG_BACKENDS,
    "scopeKind": _SCOPE_KINDS,
    "readMode": _READ_MODES,
    "triggerReason": _TRIGGER_REASONS,
    "contextCompressOutcome": _CONTEXT_OUTCOMES,
    "wikiOperation": _WIKI_OPS,
    "wikiErrorCode": _WIKI_ERROR_CODES,
}

_ALLOWED_EXPORT_ATTRIBUTES = frozenset(
    {
        "langfuse.observation.type",
        "langfuse.observation.level",
        "langfuse.observation.status_message",
        "langfuse.observation.model.name",
        "langfuse.observation.usage_details",
        "langfuse.observation.completion_start_time",
        "langfuse.trace.name",
        "langfuse.environment",
        "langfuse.release",
        "langfuse.version",
        "session.id",
        "user.id",
        "langfuse.internal.as_root",
        "langfuse.internal.is_app_root",
    }
)
_METADATA_PREFIXES = (
    "langfuse.observation.metadata.",
    "langfuse.trace.metadata.",
)

_active_generation: ContextVar["_GenerationHandle | None"] = ContextVar(
    "por_observability_generation", default=None
)


def opaque_session(session_id: str) -> str:
    """Stable anonymous session key; never export the raw session identifier."""
    return hashlib.sha256(f"growagent-session-v1:{session_id}".encode()).hexdigest()[
        :24
    ]


def opaque_task(document_id: str) -> str:
    """Stable anonymous task correlation key grouping retries of one document."""
    return hashlib.sha256(f"growagent-rag-task-v1:{document_id}".encode()).hexdigest()[
        :24
    ]


def _clean_string(key: str, value: Any) -> Any:
    if key == "runId":
        try:
            return str(UUID(str(value)))
        except ValueError:
            return None
    if key in {"sessionHash", "taskHash"}:
        text = str(value)
        return text if _HEX_HASH.match(text) else None
    if key in _ENUM_FIELDS:
        return value if value in _ENUM_FIELDS[key] else None
    if key in {"agent", "previousAgent", "fromAgent", "toAgent"}:
        return value if value in _AGENTS else None
    if key == "errorType":
        return value if isinstance(value, str) and _ERROR_TYPE.match(value) else None
    if key == "callId":
        text = str(value)
        if _SAFE_ID.match(text):
            return text
        # Provider/tool call IDs are opaque. Keep a deterministic safe form.
        return "sha256-" + hashlib.sha256(text.encode()).hexdigest()[:16]
    if key in {"toolName", "model", "receiptKind"}:
        text = str(value)
        return text if _SAFE_TEXT.match(text) else None
    return None


def _clean_metadata(metadata: Any) -> dict[str, Any]:
    """Strict field whitelist applied before any value reaches the SDK."""
    if not isinstance(metadata, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in metadata.items():
        if key not in _ALLOWED_METADATA_KEYS or value is None:
            continue
        if isinstance(value, bool):
            if key in _BOOL_METADATA_KEYS:
                cleaned[key] = value
            continue
        if isinstance(value, int):
            if key in _INT_METADATA_KEYS and 0 <= value <= 10**12:
                cleaned[key] = value
            continue
        if isinstance(value, str):
            safe = _clean_string(key, value)
            if safe is not None:
                cleaned[key] = safe
    return cleaned


def _mask_data(*, data: Any = None, **_: Any) -> Any:
    """Langfuse SDK mask callback: whitelist metadata, redact any other payload."""
    if isinstance(data, dict):
        return _clean_metadata(data)
    return "[redacted]"


def _mask_otel_spans(*, params: Any) -> Any:
    """Export-stage scrub: drop any attribute outside the approved schema."""
    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch

    patches: dict[Any, Any] = {}
    for identifier, span in params.spans.items():
        attributes = getattr(span, "attributes", None) or {}
        delete: list[str] = []
        for key, raw in attributes.items():
            if key in _ALLOWED_EXPORT_ATTRIBUTES:
                continue
            matched = next(
                (prefix for prefix in _METADATA_PREFIXES if key.startswith(prefix)),
                None,
            )
            if matched is None:
                delete.append(key)
                continue
            meta_key = key[len(matched) :]
            if meta_key not in _ALLOWED_METADATA_KEYS:
                delete.append(key)
                continue
            try:
                decoded = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                delete.append(key)
                continue
            cleaned = _clean_metadata({meta_key: decoded})
            if meta_key not in cleaned:
                delete.append(key)
        if delete:
            patches[identifier] = OtelSpanPatch(delete_attributes=tuple(delete))
    return MaskOtelSpansResult(span_patches=patches) if patches else None


def _should_export_span(span: Any) -> bool:
    """Export only spans created by our Langfuse SDK tracer, never auto OTel spans."""
    scope = getattr(span, "instrumentation_scope", None)
    return scope is not None and scope.name == _LANGFUSE_SCOPE


class _RateLimitFilter(logging.Filter):
    """Suppress repeated obs/OTLP export warnings without hiding the first one."""

    def __init__(self, interval: float = 30.0) -> None:
        super().__init__()
        self._interval = max(1.0, interval)
        self._lock = threading.Lock()
        self._last: dict[tuple[str, int, str], float] = {}
        self._suppressed: dict[tuple[str, int, str], int] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        key = (record.name, record.levelno, str(record.msg))
        now = perf_counter()
        with self._lock:
            last = self._last.get(key)
            if last is None or now - last >= self._interval:
                self._last[key] = now
                suppressed = self._suppressed.pop(key, 0)
                if suppressed:
                    record.msg = f"{record.msg} (suppressed {suppressed} similar messages)"
                return True
            self._suppressed[key] = self._suppressed.get(key, 0) + 1
            return False


_rate_limit_installed = False


def _install_log_rate_limit() -> None:
    global _rate_limit_installed
    if _rate_limit_installed:
        return
    _rate_limit_installed = True
    rate_filter = _RateLimitFilter(30.0)
    for name in (
        "por.observability",
        "langfuse",
        "opentelemetry.exporter.otlp",
        "opentelemetry.sdk.trace.export",
        "opentelemetry.sdk._shared_internal",
    ):
        target = logging.getLogger(name)
        if not any(isinstance(f, _RateLimitFilter) for f in target.filters):
            target.addFilter(rate_filter)


def _build_client(
    *,
    public_key: str,
    secret_key: str,
    base_url: str | None,
    environment: str,
    timeout: int,
    span_exporter: Any | None = None,
) -> Any:
    """Build the official Langfuse client without touching SDK internals.

    The SDK's OTel 1.46 OTLP exporter applies ``timeout`` as a total budget for
    its own bounded retries (connection errors + 429/502/503/504), while the
    BatchSpanProcessor owns a bounded queue (default 2048) and drops incoming
    spans when full.  That is the isolation contract we rely on: business
    threads only enqueue locally, never wait for the network.
    """
    from langfuse import Langfuse
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider()
    kwargs: dict[str, Any] = dict(
        public_key=public_key,
        secret_key=secret_key,
        environment=environment,
        tracing_enabled=True,
        debug=False,
        timeout=timeout,
        flush_at=64,
        flush_interval=5.0,
        sample_rate=1.0,
        mask=_mask_data,
        mask_otel_spans=_mask_otel_spans,
        should_export_span=_should_export_span,
        tracer_provider=provider,
    )
    if base_url:
        kwargs["base_url"] = base_url
    if span_exporter is not None:
        kwargs["span_exporter"] = span_exporter
    return Langfuse(**kwargs)


class _Controller:
    """Owns the single optional Langfuse client; never raises into business code."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._client: Any | None = None
        self._enabled = False
        self._configured = False
        self._key: tuple[str, str, str, str, str] | None = None
        self._warned_missing = False
        self._warned_auth = False

    @property
    def client(self) -> Any | None:
        return self._client

    @property
    def enabled(self) -> bool:
        return self._enabled and self._client is not None

    def configure(self, settings: Any, *, span_exporter: Any | None = None) -> bool:
        with self._lock:
            enabled = bool(getattr(settings, "observability_enabled", False))
            if not enabled:
                self.disable()
                return False
            public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
            secret_key = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
            if not public_key or not secret_key:
                self.disable()
                if not self._warned_missing:
                    self._warned_missing = True
                    log.warning(
                        "Observability enabled but LANGFUSE_PUBLIC_KEY/LANGFUSE_SECRET_KEY "
                        "are missing; running with observability disabled."
                    )
                return False
            base_url = os.getenv("LANGFUSE_BASE_URL", "").strip() or None
            environment = (
                os.getenv("LANGFUSE_TRACING_ENVIRONMENT", "").strip() or "development"
            )
            # Total export budget per batch in seconds (connect/read/retry bound
            # inside the official OTel OTLP HTTP client). Never blocks business
            # threads; failed batches are dropped after this finite budget.
            timeout = _integer_env("LANGFUSE_TIMEOUT", 5, 1, 60)
            _install_log_rate_limit()
            key = (public_key, secret_key, base_url or "", environment, str(timeout))
            if self._configured and self._key == key and self._enabled:
                return True
            old = self._client
            if old is not None and self._key != key:
                self._retire(old)
            self._client = None
            self._enabled = False
            self._key = key
            self._configured = True
            try:
                self._client = _build_client(
                    public_key=public_key,
                    secret_key=secret_key,
                    base_url=base_url,
                    environment=environment,
                    timeout=timeout,
                    span_exporter=span_exporter,
                )
                self._enabled = True
                self._warned_auth = False
            except Exception as exc:
                self._client = None
                self._enabled = False
                if not self._warned_auth:
                    self._warned_auth = True
                    log.warning(
                        "Langfuse client initialization failed; observability disabled error=%s",
                        type(exc).__name__,
                    )
            return self._enabled

    def ensure_configured(self, settings: Any) -> None:
        if self._configured:
            return
        try:
            self.configure(settings)
        except Exception as exc:
            self.disable()
            log.warning(
                "Observability configuration failed; disabled error=%s",
                type(exc).__name__,
            )

    def disable(self) -> None:
        with self._lock:
            self._enabled = False
            self._configured = True

    @staticmethod
    def _retire(client: Any) -> None:
        def run() -> None:
            try:
                if hasattr(client, "shutdown"):
                    client.shutdown()
                elif hasattr(client, "flush"):
                    client.flush()
            except Exception as exc:
                log.warning(
                    "Observability client cleanup failed error=%s",
                    type(exc).__name__,
                )

        threading.Thread(
            target=run, name="por-observability-retire", daemon=True
        ).start()

    def flush(self, timeout: float = 5.0) -> None:
        client = self._client
        if client is None:
            return
        done = threading.Event()

        def run() -> None:
            try:
                client.flush()
            except Exception as exc:
                log.warning("Observability flush failed error=%s", type(exc).__name__)
            finally:
                done.set()

        threading.Thread(
            target=run, name="por-observability-flush", daemon=True
        ).start()
        if not done.wait(max(0.0, timeout)):
            log.warning(
                "Observability flush timed out after %.1fs; buffered spans may be dropped",
                timeout,
            )

    def detach(self) -> Any | None:
        with self._lock:
            client = self._client
            self._client = None
            self._enabled = False
            self._key = None
            return client

    def reset(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
            self._enabled = False
            self._configured = False
            self._key = None
            self._warned_missing = False
            self._warned_auth = False
        if client is not None:
            self._retire(client)


def _integer_env(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if minimum <= value <= maximum else default


_controller = _Controller()


def configure(settings: Any, *, span_exporter: Any | None = None) -> bool:
    try:
        return _controller.configure(settings, span_exporter=span_exporter)
    except Exception as exc:
        log.warning("Observability configure failed error=%s", type(exc).__name__)
        _controller.disable()
        return False


def disable() -> None:
    _controller.disable()


def is_enabled() -> bool:
    return _controller.enabled


def flush(timeout: float = 5.0) -> None:
    """Bounded test/CLI helper; never called on the request path."""
    _controller.flush(timeout=timeout)


def reset() -> None:
    """Reset client state (tests and local verification only)."""
    _controller.reset()


def _shutdown_blocking(client: Any) -> None:
    """Use Langfuse's own shutdown (it unregisters atexit then flushes once).

    Running this inside a daemon thread with a bounded wait guarantees the
    interpreter/event loop never hangs on a stalled OTLP gateway: the client
    marks itself shut down and unregisters its atexit handler before flushing.
    """
    try:
        if hasattr(client, "shutdown"):
            client.shutdown()
        elif hasattr(client, "flush"):
            client.flush()
    except Exception:
        pass


async def shutdown(timeout: float = 5.0) -> None:
    """Bounded best-effort flush/shutdown; never blocks the event loop thread."""
    client = _controller.detach()
    if client is None:
        return
    done = threading.Event()

    def worker() -> None:
        try:
            _shutdown_blocking(client)
        finally:
            done.set()

    thread = threading.Thread(
        target=worker, name="por-observability-shutdown", daemon=True
    )
    thread.start()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout)
    while not done.is_set():
        remaining = deadline - loop.time()
        if remaining <= 0:
            log.warning(
                "Observability shutdown timed out after %.1fs; buffered spans may be dropped",
                timeout,
            )
            return
        await asyncio.sleep(min(0.05, remaining))


@dataclass
class _SpanHandle:
    span: Any
    started: float
    kind: str
    parent_id: str | None = None
    token: Token | None = None
    base: dict[str, Any] = field(default_factory=dict)
    ended: bool = False


@dataclass
class _GenerationHandle:
    span: Any
    started: float
    component: str
    model: str
    parent_id: str | None = None
    token: Token | None = None
    first_token_ms: int | None = None
    ended: bool = False


class _RunTelemetry:
    """Per-Run trace state; every Run gets its own explicit trace and parent ids."""

    def __init__(self, run: Any):
        self.run = run
        self.client = _controller.client
        self.run_id = str(run.run_id)
        self.session_hash = opaque_session(str(run.session_id))
        self.stream = getattr(run, "events", None) is not None
        self.started = float(getattr(run, "_started", perf_counter()))
        self.root_span: Any | None = None
        self.root_id: str | None = None
        self.trace_id: str | None = None
        self._attr_cm: Any | None = None
        self._attr_entered = False
        self._finished = False
        self._closed = False
        self._open_agents: dict[str, list[_SpanHandle]] = {}
        self._open_tools: dict[str, _SpanHandle] = {}
        self._generations: dict[int, _GenerationHandle] = {}
        self._route: _SpanHandle | None = None
        self._span_types: dict[str, str] = {}
        self.first_response_ms: int | None = None
        self.first_response_kind: str | None = None
        self.answer_ready_ms: int | None = None
        self.saved_ms: int | None = None
        self.resets = 0
        self.last_agent = "unknown"
        self._extra: dict[str, Any] = {
            "wikiCreates": 0,
            "wikiUpdates": 0,
            "wikiReads": 0,
            "wikiFailures": 0,
            "wikiPersistFailures": 0,
            "wikiDeferredBackfills": 0,
            "externalizedCalls": 0,
            "evidencePageReads": 0,
            "inputFilterCalls": 0,
        }
        self._memory_update: _SpanHandle | None = None
        self._aux_spans: list[_SpanHandle] = []

        from langfuse import propagate_attributes

        self.trace_id = self.client.create_trace_id(seed=f"growagent-run:{self.run_id}")
        self._attr_cm = propagate_attributes(
            session_id=self.session_hash,
            trace_name=_TRACE_NAME,
            metadata={"runId": self.run_id},
        )
        self._attr_cm.__enter__()
        self._attr_entered = True
        try:
            span = self.client.start_observation(
                name=_ROOT_NAME,
                as_type="agent",
                trace_context={"trace_id": self.trace_id},
                metadata=_clean_metadata(
                    {"runId": self.run_id, "sessionHash": self.session_hash}
                ),
            )
            self.root_span = span
            self.root_id = span.id
            self._span_types[span.id] = "agent"
        except Exception:
            self._exit_attributes()
            raise

    def _exit_attributes(self) -> None:
        if self._attr_entered and self._attr_cm is not None:
            self._attr_entered = False
            try:
                self._attr_cm.__exit__(None, None, None)
            except Exception:
                pass

    def _start_span(
        self,
        *,
        name: str,
        as_type: str,
        metadata: dict[str, Any] | None = None,
        parent_id: str | None = None,
        model: str | None = None,
        base: dict[str, Any] | None = None,
    ) -> _SpanHandle | None:
        if self._closed or self.root_span is None:
            return None
        parent = parent_id or self.root_id or ""
        context = {"trace_id": self.trace_id}
        if parent:
            context["parent_span_id"] = parent
        kwargs: dict[str, Any] = {
            "name": name,
            "as_type": as_type,
            "trace_context": context,
        }
        cleaned = _clean_metadata(metadata or {})
        if cleaned:
            kwargs["metadata"] = cleaned
        if model is not None and as_type == "generation":
            kwargs["model"] = model
        span = self.client.start_observation(**kwargs)
        self._span_types[span.id] = as_type
        handle = _SpanHandle(
            span=span,
            started=perf_counter(),
            kind=as_type,
            parent_id=parent or None,
            base=_clean_metadata(base or {}),
        )
        self._aux_spans.append(handle)
        return handle

    @staticmethod
    def _level_for(status: str) -> str:
        if status in {"ok", "completed", "handoff"}:
            return "DEFAULT"
        if status in {"unknown", "rejected", "degraded", "cancelled"}:
            # User/client cancellation is intentional, not an application error;
            # keep it aligned with root trace cancel level (WARNING).
            return "WARNING"
        return "ERROR"

    def _end_span(
        self,
        handle: _SpanHandle | None,
        *,
        status: str,
        metadata: dict[str, Any] | None = None,
        error_type: str | None = None,
        level: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if handle is None or handle.ended:
            return
        handle.ended = True
        merged = dict(handle.base)
        merged.update(metadata or {})
        merged.update(extra or {})
        merged["status"] = status
        merged["latencyMs"] = round((perf_counter() - handle.started) * 1000)
        if error_type:
            merged["errorType"] = error_type
        update: dict[str, Any] = {
            "metadata": _clean_metadata(merged),
            "status_message": status if status in _STATUSES else "failed",
            "level": level or self._level_for(status),
        }
        handle.span.update(**update)
        handle.span.end()

    # -- Context metrics and finer-grained business spans -----------------
    def note(self, **fields: Any) -> None:
        for key, value in fields.items():
            if value is not None:
                self._extra[key] = value

    def increment(self, key: str, delta: int = 1) -> None:
        self._extra[key] = int(self._extra.get(key, 0)) + int(delta)

    def tool_note(self, call_id: str | None, **fields: Any) -> None:
        if call_id is None:
            return
        handle = self._open_tools.get(str(call_id))
        if handle is None or handle.ended:
            return
        handle.base.update({key: value for key, value in fields.items() if value is not None})

    def tool_parent_id(self, call_id: str | None) -> str:
        if call_id is not None:
            handle = self._open_tools.get(str(call_id))
            if handle is not None and not handle.ended:
                return handle.span.id
        return self.root_id or ""

    def rag_search_start(
        self,
        call_id: str | None,
        *,
        backend: str,
        scope_kind: str,
        scope_document_count: int,
        top_k: int,
    ) -> _SpanHandle | None:
        return self._start_span(
            name="rag.search",
            as_type="span",
            parent_id=self.tool_parent_id(call_id),
            metadata={
                "ragBackend": backend,
                "scopeKind": scope_kind,
                "scopeDocumentCount": scope_document_count,
                "topK": top_k,
            },
            base={
                "ragBackend": backend,
                "scopeKind": scope_kind,
                "scopeDocumentCount": scope_document_count,
                "topK": top_k,
            },
        )

    def rag_read_start(
        self,
        call_id: str | None,
        *,
        read_mode: str,
        offset: int,
        limit: int,
    ) -> _SpanHandle | None:
        return self._start_span(
            name="rag.read",
            as_type="span",
            parent_id=self.tool_parent_id(call_id),
            metadata={"readMode": read_mode, "offset": offset, "limit": limit},
            base={"readMode": read_mode, "offset": offset, "limit": limit},
        )

    def context_compress_start(
        self,
        *,
        history_messages: int,
        kept_messages: int,
        history_turns: int,
        kept_turns: int,
        chars_before: int,
    ) -> _SpanHandle | None:
        self.note(contextCompressOutcome="triggered_ok")
        return self._start_span(
            name="context.compress",
            as_type="span",
            metadata={
                "historyMessages": history_messages,
                "keptMessages": kept_messages,
                "historyTurns": history_turns,
                "keptTurns": kept_turns,
                "compressed": True,
                "triggerReason": "history_window_exceeded",
                "charsBefore": chars_before,
            },
            base={
                "historyMessages": history_messages,
                "keptMessages": kept_messages,
                "historyTurns": history_turns,
                "keptTurns": kept_turns,
                "compressed": True,
                "triggerReason": "history_window_exceeded",
                "charsBefore": chars_before,
            },
        )

    def memory_read_start(self) -> _SpanHandle | None:
        return self._start_span(name="memory.read", as_type="span")

    def memory_update_start(self) -> _SpanHandle | None:
        handle = self._start_span(name="memory.update", as_type="span")
        self._memory_update = handle if handle is not None and not handle.ended else None
        return handle

    def memory_compress_start(self) -> _SpanHandle | None:
        parent = None
        if self._memory_update is not None and not self._memory_update.ended:
            parent = self._memory_update.span.id
        return self._start_span(
            name="memory.compress", as_type="span", parent_id=parent
        )

    def citation_start(self, *, evidence_count: int) -> _SpanHandle | None:
        return self._start_span(
            name="citation.validate",
            as_type="span",
            metadata={"citationEvidenceCount": evidence_count},
            base={"citationEvidenceCount": evidence_count},
        )

    # -- Route -----------------------------------------------------------
    def route_start(self, model: str) -> _SpanHandle | None:
        try:
            handle = self._start_span(
                name="router",
                as_type="span",
                metadata={"component": "router", "model": model, "status": "running"},
                base={"component": "router", "model": model},
            )
            if handle is None:
                return None
            self._route = handle
            return handle
        except Exception as exc:
            self._warn("route_start", exc)
            return None

    def route_end(
        self,
        handle: _SpanHandle | None,
        *,
        route: str | None,
        degraded: bool = False,
        error_type: str | None = None,
        failed: bool = False,
    ) -> None:
        try:
            if handle is None:
                return
            if failed:
                status = "failed"
            elif degraded:
                status = "degraded"
            else:
                status = "ok"
            metadata: dict[str, Any] = {"degraded": bool(degraded)}
            if route:
                metadata["route"] = route
            self._end_span(
                handle,
                status=status,
                metadata=metadata,
                error_type=error_type,
                level="WARNING" if degraded else ("ERROR" if failed else "DEFAULT"),
            )
            self._route = None
        except Exception as exc:
            self._warn("route_end", exc)
        finally:
            if self._route is handle:
                self._route = None

    def _agent_parent_id(self, agent: str) -> str:
        stack = self._open_agents.get(agent)
        if stack:
            return stack[-1].span.id
        return self.root_id or ""

    # -- Agents / handoff ------------------------------------------------
    def agent_started(
        self, agent: str, delegation_tool_call_id: str | None = None
    ) -> None:
        try:
            name = agent if agent in _AGENTS else "unknown"
            tool_handle = (
                self._open_tools.get(str(delegation_tool_call_id))
                if delegation_tool_call_id is not None
                else None
            )
            parent = (
                tool_handle.span.id if tool_handle is not None else (self.root_id or "")
            )
            handle = self._start_span(
                name=f"agent.{name}",
                as_type="agent",
                parent_id=parent,
                metadata={"agent": name, "status": "running"},
                base={"agent": name},
            )
            if handle is None:
                return
            self._open_agents.setdefault(name, []).append(handle)
            self.last_agent = name
        except Exception as exc:
            self._warn("agent_started", exc)

    def agent_finished(self, agent: str) -> None:
        try:
            name = agent if agent in _AGENTS else "unknown"
            stack = self._open_agents.get(name)
            handle = stack.pop() if stack else None
            if handle is None:
                return
            self._end_span(handle, status="completed", metadata={"agent": name})
        except Exception as exc:
            self._warn("agent_finished", exc)

    def handoff(self, from_agent: str, to_agent: str) -> None:
        try:
            source = from_agent if from_agent in _AGENTS else "unknown"
            target = to_agent if to_agent in _AGENTS else "unknown"
            stack = self._open_agents.get(source)
            source_handle = stack[-1] if stack else None
            parent = source_handle.span.id if source_handle else self._parent_id()
            handle = self._start_span(
                name=f"handoff.{source}->{target}",
                as_type="span",
                parent_id=parent,
                metadata={
                    "fromAgent": source,
                    "toAgent": target,
                    "status": "running",
                },
                base={"fromAgent": source, "toAgent": target},
            )
            self._end_span(handle, status="completed")
            if source_handle is not None:
                stack.pop()
                self._end_span(
                    source_handle,
                    status="handoff",
                    metadata={"agent": source, "toAgent": target},
                )
        except Exception as exc:
            self._warn("handoff", exc)

    # -- Tools -----------------------------------------------------------
    def tool_started(self, agent: str, tool_name: str, call_id: str) -> None:
        try:
            safe_agent = agent if agent in _AGENTS else "unknown"
            safe_tool = _clean_string("toolName", tool_name) or "unknown"
            raw_call = str(call_id)
            parent = self._agent_parent_id(safe_agent)
            handle = self._start_span(
                name=f"tool.{safe_tool}",
                as_type="tool",
                parent_id=parent,
                metadata={
                    "agent": safe_agent,
                    "toolName": safe_tool,
                    "callId": raw_call,
                    "status": "running",
                },
                base={"agent": safe_agent, "toolName": safe_tool, "callId": raw_call},
            )
            if handle is None:
                return
            self._open_tools[raw_call] = handle
        except Exception as exc:
            self._warn("tool_started", exc)

    def tool_finished(self, call_id: str, *, failed: bool) -> None:
        try:
            handle = self._open_tools.pop(str(call_id), None)
            if handle is None:
                return
            self._end_span(
                handle,
                status="failed" if failed else "ok",
                error_type="ToolError" if failed else None,
            )
        except Exception as exc:
            self._warn("tool_finished", exc)

    def tool_rejected(self, call_id: str | None, error_type: str) -> None:
        try:
            if call_id is None:
                return
            handle = self._open_tools.pop(str(call_id), None)
            if handle is None:
                return
            self._end_span(handle, status="rejected", error_type=error_type)
        except Exception as exc:
            self._warn("tool_rejected", exc)

    # -- Generations -----------------------------------------------------
    def model_started(self, receipt: dict, *, model: str | None = None) -> None:
        try:
            if self._closed or self.root_span is None:
                return
            component = (
                _clean_string("component", receipt.get("component")) or "unknown"
            )
            safe_model = _clean_string("model", model or "unknown") or "unknown"
            if component == "router":
                parent = (
                    self._route.span.id
                    if self._route is not None and not self._route.ended
                    else (self.root_id or "")
                )
            elif component in _AGENTS and component != "unknown":
                parent = self._agent_parent_id(component)
            else:
                parent = self.root_id or ""
            span = self.client.start_observation(
                name=f"llm.{component}",
                as_type="generation",
                trace_context={
                    "trace_id": self.trace_id,
                    "parent_span_id": parent,
                },
                model=safe_model,
                metadata=_clean_metadata(
                    {
                        "component": component,
                        "model": safe_model,
                        "status": "running",
                    }
                ),
            )
            self._span_types[span.id] = "generation"
            handle = _GenerationHandle(
                span=span,
                started=perf_counter(),
                component=component,
                model=safe_model,
                parent_id=parent,
            )
            handle.token = _active_generation.set(handle)
            self._generations[id(receipt)] = handle
        except Exception as exc:
            self._warn("model_started", exc)

    def model_finished(
        self,
        receipt: dict,
        *,
        usage: dict | None,
        status: str,
        error_type: str | None = None,
    ) -> None:
        handle = self._generations.pop(id(receipt), None)
        if handle is None:
            return
        if handle.token is not None:
            try:
                _active_generation.reset(handle.token)
            except Exception:
                pass
            handle.token = None
        try:
            if handle.ended:
                return
            handle.ended = True
            usage = usage if isinstance(usage, dict) else {}
            usage_details = {
                key: value
                for key in ("input_tokens", "output_tokens", "total_tokens")
                if isinstance((value := usage.get(key)), int)
                and not isinstance(value, bool)
                and value >= 0
            }
            mapped = {
                "returned": "ok",
                "failed": "error",
                "unconfirmed": (
                    "cancelled"
                    if error_type == "CancelledError"
                    else ("error" if error_type else "unknown")
                ),
            }.get(status, "unknown")
            metadata: dict[str, Any] = {
                "component": handle.component,
                "model": handle.model,
                "status": mapped,
                "latencyMs": round((perf_counter() - handle.started) * 1000),
                "unknownUsage": "total_tokens" not in usage_details,
            }
            if handle.first_token_ms is not None:
                metadata["ttftMs"] = handle.first_token_ms
            if error_type:
                metadata["errorType"] = error_type
            update: dict[str, Any] = {
                "metadata": _clean_metadata(metadata),
                "status_message": mapped,
                "level": self._level_for(mapped),
            }
            if usage_details:
                update["usage_details"] = usage_details
            handle.span.update(**update)
            handle.span.end()
        except Exception as exc:
            self._warn("model_finished", exc)

    # -- Run timing and lifecycle ---------------------------------------
    def mark_first_response(self, kind: str) -> None:
        if self.first_response_ms is not None:
            return
        self.first_response_ms = max(0, round((perf_counter() - self.started) * 1000))
        self.first_response_kind = kind

    def mark_answer_ready(self) -> None:
        if self.answer_ready_ms is None:
            self.answer_ready_ms = max(0, round((perf_counter() - self.started) * 1000))

    def mark_saved(self) -> None:
        if self.saved_ms is None:
            self.saved_ms = max(0, round((perf_counter() - self.started) * 1000))

    def record_reset(self) -> None:
        self.resets += 1

    def finish(
        self,
        *,
        status: str,
        error_type: str | None = None,
        usage: dict | None = None,
        route: str | None = None,
        agent: str | None = None,
    ) -> None:
        if self._finished:
            return
        self._finished = True
        try:
            if self.root_span is None or self.root_id is None:
                return
            self._close_open_generations(status, error_type)
            self._close_open_tools(status, error_type)
            self._close_open_agents(status, error_type)
            if self._route is not None and not self._route.ended:
                self._end_span(self._route, status="failed", error_type=error_type)
                self._route = None
            self._close_open_aux(status, error_type)
            final_usage = usage if isinstance(usage, dict) else {}
            final_route = route if route in _ROUTES else "unknown"
            final_agent = (
                agent
                if agent in _AGENTS
                else (self.last_agent if self.last_agent in _AGENTS else "unknown")
            )
            metadata = {
                "runId": self.run_id,
                "sessionHash": self.session_hash,
                "route": final_route,
                "agent": final_agent,
                "status": status,
                "durationMs": max(0, round((perf_counter() - self.started) * 1000)),
                "answerReadyMs": self.answer_ready_ms,
                "savedMs": self.saved_ms,
                "firstResponseMs": self.first_response_ms,
                "firstResponseKind": self.first_response_kind,
                "stream": self.stream,
                "resets": self.resets,
                "modelCalls": final_usage.get("model_calls"),
                "toolCalls": final_usage.get("tool_calls"),
                "searchCalls": final_usage.get("search_calls"),
                "inputTokens": final_usage.get("input_tokens"),
                "outputTokens": final_usage.get("output_tokens"),
                "totalTokens": final_usage.get("total_tokens"),
                "unknownModelUsage": final_usage.get("unknown_model_usage"),
                "errorType": error_type,
                **self._extra,
            }
            self.root_span.update(
                metadata=_clean_metadata(metadata),
                level=(
                    "DEFAULT"
                    if status == "completed"
                    else ("WARNING" if status == "cancelled" else "ERROR")
                ),
                status_message=status if status in _STATUSES else "failed",
            )
            self.root_span.end()
            self._closed = True
        except Exception as exc:
            self._warn("finish", exc)
        finally:
            self._exit_attributes()

    def _close_open_generations(self, status: str, error_type: str | None) -> None:
        for handle in list(self._generations.values()):
            try:
                if handle.ended:
                    continue
                handle.ended = True
                mapped = "cancelled" if status == "cancelled" else "error"
                self._end_generation_raw(
                    handle,
                    mapped=mapped,
                    error_type=error_type or "IncompleteGeneration",
                    extra={"unknownUsage": True, "incomplete": True},
                )
            except Exception as exc:
                self._warn("close_generation", exc)
        self._generations.clear()

    def _end_generation_raw(
        self,
        handle: _GenerationHandle,
        *,
        mapped: str,
        error_type: str | None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        metadata: dict[str, Any] = {
            "component": handle.component,
            "model": handle.model,
            "status": mapped,
            "latencyMs": round((perf_counter() - handle.started) * 1000),
        }
        metadata.update(extra or {})
        if handle.first_token_ms is not None:
            metadata["ttftMs"] = handle.first_token_ms
        if error_type:
            metadata["errorType"] = error_type
        handle.span.update(
            metadata=_clean_metadata(metadata),
            status_message=mapped,
            level=self._level_for(mapped),
        )
        handle.span.end()

    def _close_open_tools(self, status: str, error_type: str | None) -> None:
        for call_id, handle in list(self._open_tools.items()):
            try:
                if handle.ended:
                    continue
                if status == "cancelled":
                    mapped = "cancelled"
                    err = None
                elif status == "budget_exceeded":
                    # Budget-rejected tools were already closed and removed from
                    # _open_tools by tool_rejected. Any handle still open here was
                    # ADMITTED and got interrupted by Run termination; labelling it
                    # "rejected" would contradict root metadata.toolCalls.
                    mapped = "cancelled"
                    err = error_type or "BudgetExceeded"
                else:
                    mapped = "failed"
                    err = error_type or "IncompleteTool"
                self._end_span(
                    handle,
                    status=mapped,
                    error_type=err,
                    extra={"incomplete": True},
                )
            except Exception as exc:
                self._warn("close_tool", exc)
        self._open_tools.clear()

    def _close_open_aux(self, status: str, error_type: str | None) -> None:
        for handle in self._aux_spans:
            try:
                if handle.ended:
                    continue
                mapped = (
                    "cancelled"
                    if status == "cancelled"
                    else ("budget_exceeded" if status == "budget_exceeded" else "failed")
                )
                self._end_span(
                    handle,
                    status=mapped,
                    error_type=None if mapped == "cancelled" else error_type,
                    extra={"incomplete": True},
                )
            except Exception as exc:
                self._warn("close_aux", exc)
        self._aux_spans.clear()

    def _close_open_agents(self, status: str, error_type: str | None) -> None:
        for name, stack in list(self._open_agents.items()):
            while stack:
                handle = stack.pop()
                try:
                    if handle.ended:
                        continue
                    mapped = (
                        "cancelled"
                        if status == "cancelled"
                        else (
                            "budget_exceeded"
                            if status == "budget_exceeded"
                            else "failed"
                        )
                    )
                    self._end_span(
                        handle,
                        status=mapped,
                        metadata={"agent": name},
                        error_type=None if mapped == "cancelled" else error_type,
                        extra={"incomplete": True},
                    )
                except Exception as exc:
                    self._warn("close_agent", exc)
        self._open_agents.clear()

    @staticmethod
    def _warn(operation: str, exc: BaseException) -> None:
        log.warning("Observability %s failed error=%s", operation, type(exc).__name__)


def start_run(run: Any) -> _RunTelemetry | None:
    """Start the root trace for one executed Run; returns None when disabled."""
    try:
        _controller.ensure_configured(getattr(run, "settings", None))
        if not _controller.enabled:
            run.telemetry = None
            if getattr(run, "budget", None) is not None:
                run.budget.observer = None
            return None
        telemetry = _RunTelemetry(run)
        run.telemetry = telemetry
        if getattr(run, "budget", None) is not None:
            run.budget.observer = telemetry
        return telemetry
    except Exception as exc:
        log.warning(
            "Observability run start failed; continuing without tracing error=%s",
            type(exc).__name__,
        )
        run.telemetry = None
        if getattr(run, "budget", None) is not None:
            run.budget.observer = None
        return None


def finish_run(
    run: Any,
    telemetry: _RunTelemetry | None,
    *,
    status: str,
    error_type: str | None = None,
    usage: dict | None = None,
    route: str | None = None,
    agent: str | None = None,
) -> None:
    try:
        if getattr(run, "budget", None) is not None:
            run.budget.observer = None
        if telemetry is None:
            return
        telemetry.finish(
            status=status,
            error_type=error_type,
            usage=usage,
            route=route,
            agent=agent,
        )
    except Exception as exc:
        log.warning("Observability finish failed error=%s", type(exc).__name__)


def _telemetry(run: Any) -> _RunTelemetry | None:
    value = getattr(run, "telemetry", None)
    return value if isinstance(value, _RunTelemetry) else None


def mark_generation_first_token() -> None:
    """Record first non-whitespace text delta for the active streaming call."""
    try:
        handle = _active_generation.get()
        if handle is None or handle.ended or handle.first_token_ms is not None:
            return
        handle.first_token_ms = max(0, round((perf_counter() - handle.started) * 1000))
        handle.span.update(
            metadata=_clean_metadata({"ttftMs": handle.first_token_ms}),
            completion_start_time=datetime.now(timezone.utc),
        )
    except Exception as exc:
        log.warning(
            "Observability first-token mark failed error=%s", type(exc).__name__
        )


def mark_first_response(run: Any, kind: str) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is not None:
            telemetry.mark_first_response(kind)
    except Exception as exc:
        log.warning(
            "Observability first-response mark failed error=%s", type(exc).__name__
        )


def mark_answer_ready(run: Any) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is not None:
            telemetry.mark_answer_ready()
    except Exception as exc:
        log.warning(
            "Observability answer-ready mark failed error=%s", type(exc).__name__
        )


def mark_saved(run: Any) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is not None:
            telemetry.mark_saved()
    except Exception as exc:
        log.warning("Observability saved mark failed error=%s", type(exc).__name__)


def record_reset(run: Any) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is not None:
            telemetry.record_reset()
    except Exception as exc:
        log.warning("Observability reset mark failed error=%s", type(exc).__name__)


# ---------------------------------------------------------------------------
# Phase 05.2 business-stage helpers (RAG, context, memory, wiki, citations)
# ---------------------------------------------------------------------------


def _ms(value: Any) -> int | None:
    """Round a non-negative numeric duration/size into a safe non-negative int."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0 or value != value or value == float("inf"):
        return None
    try:
        return int(round(value))
    except (OverflowError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def rag_search_start(
    run: Any,
    call_id: str | None,
    *,
    backend: str,
    scope_kind: str,
    scope_document_count: int,
    top_k: int,
) -> Any:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return None
        return telemetry.rag_search_start(
            call_id,
            backend=backend,
            scope_kind=scope_kind,
            scope_document_count=scope_document_count,
            top_k=top_k,
        )
    except Exception as exc:
        log.warning("Observability rag search start failed error=%s", type(exc).__name__)
        return None


def rag_search_end(
    run: Any,
    handle: Any,
    *,
    status: str,
    metrics: dict | None = None,
    error_type: str | None = None,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None or handle is None:
            return
        source = metrics if isinstance(metrics, dict) else {}
        metadata: dict[str, Any] = {}
        mode = source.get("mode")
        if mode in _RETRIEVAL_MODES:
            metadata["retrievalMode"] = mode
        for key, metric in (
            ("embeddingMs", "embedding_ms"),
            ("searchMs", "search_ms"),
            ("validationMs", "validation_ms"),
            ("rerankMs", "rerank_ms"),
            ("collectionCheckMs", "collection_check_ms"),
        ):
            value = _ms(source.get(metric))
            if value is not None:
                metadata[key] = value
        for key, metric in (
            ("candidateK", "candidate_k"),
            ("rrfK", "rrf_k"),
            ("candidateCount", "candidate_count"),
            ("validatedCount", "validated_count"),
            ("filteredCount", "filtered_count"),
            ("returnedCount", "returned_count"),
        ):
            value = _as_int(source.get(metric))
            if value is not None:
                metadata[key] = value
        for key, metric in (
            ("emptyRecall", "empty_recall"),
            ("emptyResult", "empty_result"),
            ("rerankDegraded", "rerank_degraded"),
        ):
            value = source.get(metric)
            if isinstance(value, bool):
                metadata[key] = value
        if status == "failed":
            stage = source.get("stage")
            if stage in _FAILURE_STAGES:
                metadata["failureStage"] = stage
        if error_type:
            metadata["errorType"] = error_type
        telemetry._end_span(
            handle,
            status=status,
            metadata=metadata,
            error_type=error_type,
            level=(
                "WARNING"
                if status in {"degraded", "cancelled"}
                else ("ERROR" if status == "failed" else "DEFAULT")
            ),
        )
    except Exception as exc:
        log.warning("Observability rag search end failed error=%s", type(exc).__name__)


def rag_read_start(
    run: Any,
    call_id: str | None,
    *,
    read_mode: str,
    offset: int,
    limit: int,
) -> Any:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return None
        return telemetry.rag_read_start(
            call_id, read_mode=read_mode, offset=offset, limit=limit
        )
    except Exception as exc:
        log.warning("Observability rag read start failed error=%s", type(exc).__name__)
        return None


def rag_read_end(
    run: Any,
    handle: Any,
    *,
    status: str,
    returned_chars: int | None = None,
    error_type: str | None = None,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None or handle is None:
            return
        metadata: dict[str, Any] = {}
        chars = _as_int(returned_chars)
        if chars is not None:
            metadata["returnedChars"] = chars
        if error_type:
            metadata["errorType"] = error_type
        telemetry._end_span(
            handle,
            status=status,
            metadata=metadata,
            error_type=error_type,
            level=(
                "WARNING"
                if status == "cancelled"
                else ("ERROR" if status == "failed" else "DEFAULT")
            ),
        )
    except Exception as exc:
        log.warning("Observability rag read end failed error=%s", type(exc).__name__)


def context_compress_start(
    run: Any,
    *,
    history_messages: int,
    kept_messages: int,
    history_turns: int,
    kept_turns: int,
    chars_before: int,
) -> Any:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return None
        return telemetry.context_compress_start(
            history_messages=history_messages,
            kept_messages=kept_messages,
            history_turns=history_turns,
            kept_turns=kept_turns,
            chars_before=chars_before,
        )
    except Exception as exc:
        log.warning("Observability compress start failed error=%s", type(exc).__name__)
        return None


def record_context_skip(run: Any, outcome: str) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is not None and outcome in _CONTEXT_OUTCOMES:
            telemetry.note(contextCompressOutcome=outcome)
    except Exception as exc:
        log.warning("Observability context skip failed error=%s", type(exc).__name__)


def context_compress_end(
    run: Any,
    handle: Any,
    *,
    status: str,
    chars_after: int | None = None,
    summary_chars: int | None = None,
    boundary: int | None = None,
    error_type: str | None = None,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None or handle is None:
            return
        metadata: dict[str, Any] = {}
        for key, value in (
            ("charsAfter", _as_int(chars_after)),
            ("summaryChars", _as_int(summary_chars)),
            ("contextBoundary", _as_int(boundary)),
        ):
            if value is not None:
                metadata[key] = value
        if status != "ok":
            metadata["compressed"] = False
            telemetry.note(contextCompressOutcome="triggered_failed")
        else:
            telemetry.note(contextCompressOutcome="triggered_ok")
            if boundary is not None:
                telemetry.note(contextBoundary=_as_int(boundary))
        if error_type:
            metadata["errorType"] = error_type
        telemetry._end_span(
            handle,
            status=status,
            metadata=metadata,
            error_type=error_type,
            level=(
                "WARNING"
                if status in {"degraded", "cancelled"}
                else ("ERROR" if status == "failed" else "DEFAULT")
            ),
        )
    except Exception as exc:
        log.warning("Observability compress end failed error=%s", type(exc).__name__)


def record_input_filter(
    run: Any,
    *,
    summary: bool = False,
    memory: bool = False,
    attachments: bool = False,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return
        telemetry.increment("inputFilterCalls")
        if summary:
            telemetry.note(summaryInjected=True)
        if memory:
            telemetry.note(memoryInjected=True)
        if attachments:
            telemetry.note(attachmentsInjected=True)
    except Exception as exc:
        log.warning("Observability input filter failed error=%s", type(exc).__name__)


def note_tool_externalization(
    run: Any,
    call_id: str | None,
    *,
    externalized: bool,
    original_chars: int,
    first_returned_chars: int,
    externalized_chars: int,
    save_ms: int | None,
    save_failed: bool,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return
        fields: dict[str, Any] = {
            "externalized": bool(externalized),
            "originalChars": _as_int(original_chars),
            "firstReturnedChars": _as_int(first_returned_chars),
            "externalizedChars": _as_int(externalized_chars),
            "saveFailed": bool(save_failed),
        }
        if save_ms is not None:
            fields["saveMs"] = _ms(save_ms)
        telemetry.tool_note(call_id, **fields)
        if externalized:
            telemetry.increment("externalizedCalls")
    except Exception as exc:
        log.warning("Observability externalization failed error=%s", type(exc).__name__)


def record_evidence_page_read(run: Any, offset: int) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is not None and isinstance(offset, int) and offset > 0:
            telemetry.increment("evidencePageReads")
    except Exception as exc:
        log.warning("Observability evidence page failed error=%s", type(exc).__name__)


def memory_read_start(run: Any) -> Any:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return None
        return telemetry.memory_read_start()
    except Exception as exc:
        log.warning("Observability memory read start failed error=%s", type(exc).__name__)
        return None


def memory_read_end(
    run: Any,
    handle: Any,
    *,
    status: str,
    chars: int | None = None,
    has_existing: bool = False,
    error_type: str | None = None,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None or handle is None:
            return
        metadata: dict[str, Any] = {"hasExisting": bool(has_existing)}
        value = _as_int(chars)
        if value is not None:
            metadata["memoryChars"] = value
        if error_type:
            metadata["errorType"] = error_type
        telemetry._end_span(
            handle,
            status=status,
            metadata=metadata,
            error_type=error_type,
            level=(
                "WARNING"
                if status == "cancelled"
                else ("ERROR" if status == "failed" else "DEFAULT")
            ),
        )
    except Exception as exc:
        log.warning("Observability memory read end failed error=%s", type(exc).__name__)


def memory_update_start(run: Any) -> Any:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return None
        return telemetry.memory_update_start()
    except Exception as exc:
        log.warning(
            "Observability memory update start failed error=%s", type(exc).__name__
        )
        return None


def memory_update_end(
    run: Any,
    handle: Any,
    *,
    status: str,
    chars_before: int | None = None,
    chars_after: int | None = None,
    changed: bool | None = None,
    changed_files: int | None = None,
    profile_chars: int | None = None,
    progress_chars: int | None = None,
    calls: int | None = None,
    deleted_lines: int | None = None,
    conflict: bool = False,
    error_type: str | None = None,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None or handle is None:
            return
        metadata: dict[str, Any] = {}
        for key, raw, clean in (
            ("charsBefore", chars_before, _as_int),
            ("charsAfter", chars_after, _as_int),
            ("changedFiles", changed_files, _as_int),
            ("profileChars", profile_chars, _as_int),
            ("progressChars", progress_chars, _as_int),
            ("calls", calls, _as_int),
            ("deletedLines", deleted_lines, _as_int),
        ):
            value = clean(raw)
            if value is not None:
                metadata[key] = value
        if changed is not None:
            metadata["changed"] = bool(changed)
        if conflict:
            metadata["conflict"] = True
        if error_type:
            metadata["errorType"] = error_type
        telemetry.note(memoryUpdateMs=_ms((perf_counter() - handle.started) * 1000))
        telemetry._end_span(
            handle,
            status=status,
            metadata=metadata,
            error_type=error_type,
            level=(
                "WARNING"
                if status == "cancelled"
                else ("ERROR" if status == "failed" else "DEFAULT")
            ),
        )
        if telemetry._memory_update is handle:
            telemetry._memory_update = None
    except Exception as exc:
        log.warning("Observability memory update end failed error=%s", type(exc).__name__)


def memory_compress_start(run: Any) -> Any:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return None
        return telemetry.memory_compress_start()
    except Exception as exc:
        log.warning(
            "Observability memory compress start failed error=%s", type(exc).__name__
        )
        return None


def memory_compress_end(
    run: Any,
    handle: Any,
    *,
    status: str,
    chars_before: int | None = None,
    chars_after: int | None = None,
    error_type: str | None = None,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None or handle is None:
            return
        metadata: dict[str, Any] = {}
        for key, value in (
            ("charsBefore", _as_int(chars_before)),
            ("charsAfter", _as_int(chars_after)),
        ):
            if value is not None:
                metadata[key] = value
        if error_type:
            metadata["errorType"] = error_type
        telemetry._end_span(
            handle,
            status=status,
            metadata=metadata,
            error_type=error_type,
            level=(
                "WARNING"
                if status == "cancelled"
                else ("ERROR" if status == "failed" else "DEFAULT")
            ),
        )
    except Exception as exc:
        log.warning(
            "Observability memory compress end failed error=%s", type(exc).__name__
        )


def record_wiki_operation(
    run: Any,
    call_id: str | None,
    *,
    operation: str,
    changed: bool | None = None,
    version_updated: bool | None = None,
    index_updated: bool | None = None,
    persist_ok: bool | None = None,
    deferred: bool | None = None,
    error_code: str | None = None,
    failed: bool = False,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return
        fields: dict[str, Any] = {"wikiOperation": operation}
        if changed is not None:
            fields["wikiChanged"] = bool(changed)
        if version_updated is not None:
            fields["wikiVersionUpdated"] = bool(version_updated)
        if index_updated is not None:
            fields["wikiIndexUpdated"] = bool(index_updated)
        if persist_ok is not None:
            fields["wikiPersistOk"] = bool(persist_ok)
        if deferred is not None:
            fields["wikiDeferred"] = bool(deferred)
        if error_code in _WIKI_ERROR_CODES:
            fields["wikiErrorCode"] = error_code
        telemetry.tool_note(call_id, **fields)
        if failed:
            telemetry.increment("wikiFailures")
        elif operation == "create":
            telemetry.increment("wikiCreates")
        elif operation == "update":
            telemetry.increment("wikiUpdates")
        elif operation == "read":
            telemetry.increment("wikiReads")
        if persist_ok is False:
            telemetry.increment("wikiPersistFailures")
    except Exception as exc:
        log.warning("Observability wiki operation failed error=%s", type(exc).__name__)


def record_wiki_preference(run: Any, auto_save: bool) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is not None:
            telemetry.note(wikiAutoSave=bool(auto_save))
    except Exception as exc:
        log.warning(
            "Observability wiki preference failed error=%s", type(exc).__name__
        )


def record_wiki_backfill(run: Any, count: int) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is not None and isinstance(count, int) and count > 0:
            telemetry.increment("wikiDeferredBackfills", count)
    except Exception as exc:
        log.warning("Observability wiki backfill failed error=%s", type(exc).__name__)


def record_wiki_persist_failure(run: Any, count: int = 1) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is not None and isinstance(count, int) and count > 0:
            telemetry.increment("wikiPersistFailures", count)
    except Exception as exc:
        log.warning(
            "Observability wiki persist failure failed error=%s", type(exc).__name__
        )


def citation_start(run: Any, *, evidence_count: int) -> Any:
    try:
        telemetry = _telemetry(run)
        if telemetry is None:
            return None
        return telemetry.citation_start(evidence_count=evidence_count)
    except Exception as exc:
        log.warning("Observability citation start failed error=%s", type(exc).__name__)
        return None


def citation_end(
    run: Any,
    handle: Any,
    *,
    status: str,
    candidate_count: int | None = None,
    valid_count: int | None = None,
    invalid_count: int | None = None,
    removed_count: int | None = None,
    no_answer: bool = False,
    error_type: str | None = None,
) -> None:
    try:
        telemetry = _telemetry(run)
        if telemetry is None or handle is None:
            return
        metadata: dict[str, Any] = {"noAnswer": bool(no_answer)}
        for key, value in (
            ("citationCandidateCount", candidate_count),
            ("citationValidCount", valid_count),
            ("citationInvalidCount", invalid_count),
            ("citationRemovedCount", removed_count),
        ):
            cleaned = _as_int(value)
            if cleaned is not None:
                metadata[key] = cleaned
        if error_type:
            metadata["errorType"] = error_type
        telemetry._end_span(
            handle,
            status=status,
            metadata=metadata,
            error_type=error_type,
            level=(
                "WARNING"
                if status == "empty"
                else ("ERROR" if status == "failed" else "DEFAULT")
            ),
        )
    except Exception as exc:
        log.warning("Observability citation end failed error=%s", type(exc).__name__)


# ---------------------------------------------------------------------------
# Phase 05.2 Worker ingest telemetry (one independent Trace per task attempt)
# ---------------------------------------------------------------------------

_RAG_TASK_TRACE_NAME = "GrowAgent RAG Task"
_RAG_ROOT_NAME = "rag.task"
_WORKER_STEP_STAGES = {
    "rag.parse": "parse",
    "rag.chunk": "chunk",
    "rag.embed": "embedding",
    "rag.collection": "ensure_collection",
    "rag.index": "index_write",
    "rag.save": "save_processed",
    "rag.delete": "delete",
}


@dataclass
class _WorkerStep:
    metadata: dict[str, Any] = field(default_factory=dict)
    stage: str | None = None

    def set(self, **fields: Any) -> None:
        for key, value in fields.items():
            if value is not None:
                self.metadata[key] = value


class _WorkerTelemetry:
    """Worker-process trace state; all children are direct root children."""

    def __init__(self, client: Any, *, trace_id: str, task_hash: str):
        self.client = client
        self.trace_id = trace_id
        self.task_hash = task_hash
        self.started = perf_counter()
        self.failure_stage: str | None = None
        self._extra: dict[str, Any] = {}
        self._children: list[_SpanHandle] = []
        self._closed = False
        self._attr_cm: Any | None = None
        self._attr_entered = False
        self._root: Any | None = None
        from langfuse import propagate_attributes

        self._attr_cm = propagate_attributes(
            trace_name=_RAG_TASK_TRACE_NAME,
            metadata={"taskHash": task_hash},
        )
        self._attr_cm.__enter__()
        self._attr_entered = True
        try:
            self._root = client.start_observation(
                name=_RAG_ROOT_NAME,
                as_type="span",
                trace_context={"trace_id": trace_id},
                metadata=_clean_metadata(
                    {"taskHash": task_hash, "status": "running"}
                ),
            )
        except Exception:
            self._exit()
            raise

    def _exit(self) -> None:
        if self._attr_entered and self._attr_cm is not None:
            self._attr_entered = False
            try:
                self._attr_cm.__exit__(None, None, None)
            except Exception:
                pass

    def set(self, **fields: Any) -> None:
        for key, value in fields.items():
            if value is not None:
                self._extra[key] = value

    def increment(self, key: str, delta: int = 1) -> None:
        self._extra[key] = int(self._extra.get(key, 0)) + int(delta)

    def child(self, name: str, metadata: dict | None = None) -> _SpanHandle | None:
        if self._closed or self._root is None:
            return None
        span = self.client.start_observation(
            name=name,
            as_type="span",
            trace_context={"trace_id": self.trace_id, "parent_span_id": self._root.id},
            metadata=_clean_metadata(metadata or {}),
        )
        handle = _SpanHandle(
            span=span,
            started=perf_counter(),
            kind="span",
            parent_id=self._root.id,
            base=_clean_metadata(metadata or {}),
        )
        self._children.append(handle)
        return handle

    def end_child(
        self,
        handle: _SpanHandle | None,
        *,
        status: str,
        metadata: dict | None = None,
        error_type: str | None = None,
        latency_ms: int | None = None,
    ) -> None:
        if handle is None or handle.ended:
            return
        handle.ended = True
        merged = dict(handle.base)
        merged.update(metadata or {})
        merged["status"] = status
        if isinstance(latency_ms, int) and not isinstance(latency_ms, bool) and latency_ms >= 0:
            merged["latencyMs"] = min(latency_ms, 10**12)
        else:
            merged["latencyMs"] = round((perf_counter() - handle.started) * 1000)
        if error_type:
            merged["errorType"] = error_type
        handle.span.update(
            metadata=_clean_metadata(merged),
            status_message=status if status in _STATUSES else "failed",
            level=(
                "WARNING"
                if status in {"cancelled", "degraded", "retry_scheduled"}
                else ("ERROR" if status in {"failed", "error", "empty"} else "DEFAULT")
            ),
        )
        handle.span.end()

    @contextmanager
    def step(self, name: str, metadata: dict | None = None):
        stage = _WORKER_STEP_STAGES.get(name, "finalize")
        step = _WorkerStep(stage=stage)
        handle = None
        try:
            handle = self.child(name, metadata)
        except Exception as exc:
            self._warn("child", exc)
        try:
            yield step
        except BaseException as exc:
            if self.failure_stage is None:
                self.failure_stage = step.stage
            if isinstance(exc, BaseException) and type(exc).__name__ == "CancelledError":
                status = "cancelled"
            else:
                status = "failed"
            try:
                self.end_child(
                    handle,
                    status=status,
                    metadata=step.metadata,
                    error_type=type(exc).__name__,
                )
            except Exception as inner:
                self._warn("end_step", inner)
            raise
        else:
            try:
                self.end_child(handle, status="ok", metadata=step.metadata)
            except Exception as exc:
                self._warn("end_step", exc)

    def finish(
        self,
        *,
        status: str,
        error_type: str | None = None,
        duration_ms: int | None = None,
        failure_stage: str | None = None,
    ) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            for handle in self._children:
                if not handle.ended:
                    try:
                        self.end_child(
                            handle,
                            status=(
                                "cancelled"
                                if status == "cancelled"
                                else "failed"
                            ),
                            metadata={"incomplete": True},
                            error_type=error_type,
                        )
                    except Exception as exc:
                        self._warn("close_child", exc)
            if self._root is None:
                return
            if (
                isinstance(duration_ms, int)
                and not isinstance(duration_ms, bool)
                and duration_ms >= 0
            ):
                duration = min(duration_ms, 10**12)
            else:
                duration = round((perf_counter() - self.started) * 1000)
            metadata = dict(self._extra)
            metadata.update(
                {
                    "taskHash": self.task_hash,
                    "status": status,
                    "durationMs": duration,
                    "errorType": error_type,
                }
            )
            stage = (
                failure_stage
                if failure_stage in _FAILURE_STAGES
                else self.failure_stage
            )
            if stage is not None:
                metadata["failureStage"] = stage
            level = (
                "DEFAULT"
                if status in {"completed", "ok"}
                else (
                    "WARNING"
                    if status in {"cancelled", "retry_scheduled", "degraded"}
                    else "ERROR"
                )
            )
            self._root.update(
                metadata=_clean_metadata(metadata),
                status_message=status if status in _STATUSES else "failed",
                level=level,
            )
            self._root.end()
        except Exception as exc:
            self._warn("finish", exc)
        finally:
            self._exit()

    @staticmethod
    def _warn(operation: str, exc: BaseException) -> None:
        log.warning("Observability %s failed error=%s", operation, type(exc).__name__)


_WORKER_STREAM_ENV = "POR_WORKER_STREAM_TELEMETRY"
WORKER_STREAM_ENV = _WORKER_STREAM_ENV
_WORKER_OBS_DISABLED_ENV = "POR_WORKER_OBSERVABILITY_DISABLED"
WORKER_OBS_DISABLED_ENV = _WORKER_OBS_DISABLED_ENV
_TELEMETRY_PREFIX = "@@POR_TELEMETRY@@"
_WORKER_STAGE_NAMES = frozenset(
    {"rag.parse", "rag.chunk", "rag.collection", "rag.embed", "rag.index", "rag.save", "rag.delete"}
)
_TRACE_ID_HEX = re.compile(r"^[0-9a-f]{32}$")


def _emit_worker_event(payload: dict[str, Any]) -> None:
    """Write one sanitised telemetry event line; never raises into worker code."""
    try:
        event = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        sys.stdout.write(f"{_TELEMETRY_PREFIX}{event}\n")
        sys.stdout.flush()
    except Exception:
        pass


def _worker_stream_enabled() -> bool:
    return os.getenv(_WORKER_STREAM_ENV, "").strip() == "1"


class _ChildWorkerTelemetry:
    """Child-process collector: emits bounded metadata events, imports no SDK.

    The supervisor process owns the Langfuse client and turns these events into
    spans.  This keeps the per-task subprocess leak-free (parser memory still
    released on exit) without paying Langfuse import/client init each task.
    """

    def __init__(self, *, trace_id: str, task_hash: str) -> None:
        self.trace_id = trace_id
        self.task_hash = task_hash
        self.started = perf_counter()
        self.failure_stage: str | None = None
        self._closed = False
        _emit_worker_event(
            {
                "event": "root_start",
                "trace_id": trace_id,
                "task_hash": task_hash,
            }
        )

    def set(self, **fields: Any) -> None:
        cleaned = _clean_metadata({k: v for k, v in fields.items() if v is not None})
        if cleaned:
            _emit_worker_event({"event": "set", "fields": cleaned})

    def increment(self, key: str, delta: int = 1) -> None:
        if key in _ALLOWED_METADATA_KEYS and key in _INT_METADATA_KEYS:
            _emit_worker_event({"event": "increment", "key": key, "delta": int(delta)})

    @contextmanager
    def step(self, name: str, metadata: dict | None = None):
        stage = _WORKER_STEP_STAGES.get(name, "finalize")
        step = _WorkerStep(stage=stage)
        started = perf_counter()
        _emit_worker_event(
            {
                "event": "stage_start",
                "name": name,
                "metadata": _clean_metadata(metadata or {}),
            }
        )
        try:
            yield step
        except BaseException as exc:
            if self.failure_stage is None:
                self.failure_stage = stage
            status = (
                "cancelled" if type(exc).__name__ == "CancelledError" else "failed"
            )
            _emit_worker_event(
                {
                    "event": "stage_end",
                    "name": name,
                    "status": status,
                    "metadata": _clean_metadata(step.metadata),
                    "error_type": type(exc).__name__,
                    "latency_ms": max(0, round((perf_counter() - started) * 1000)),
                }
            )
            raise
        else:
            _emit_worker_event(
                {
                    "event": "stage_end",
                    "name": name,
                    "status": "ok",
                    "metadata": _clean_metadata(step.metadata),
                    "latency_ms": max(0, round((perf_counter() - started) * 1000)),
                }
            )

    def finish(self, *, status: str, error_type: str | None = None) -> None:
        if self._closed:
            return
        self._closed = True
        _emit_worker_event(
            {
                "event": "finish",
                "status": status,
                "error_type": error_type,
                "duration_ms": max(0, round((perf_counter() - self.started) * 1000)),
                "failure_stage": self.failure_stage,
            }
        )


def start_worker_task(
    settings: Any, *, document_id: str, attempt_key: str
) -> Any:
    """Start one independent worker Trace for a claimed ingestion attempt."""
    task_hash = opaque_task(str(document_id))
    if os.getenv(_WORKER_OBS_DISABLED_ENV, "").strip() == "1":
        return None
    if _worker_stream_enabled() and bool(
        getattr(settings, "observability_enabled", False)
    ):
        trace_id = hashlib.sha256(
            f"growagent-rag-attempt:{attempt_key}".encode()
        ).hexdigest()[:32]
        return _ChildWorkerTelemetry(trace_id=trace_id, task_hash=task_hash)
    try:
        _controller.ensure_configured(settings)
        if not _controller.enabled:
            return None
        client = _controller.client
        trace_id = client.create_trace_id(
            seed=f"growagent-rag-attempt:{attempt_key}"
        )
        return _WorkerTelemetry(
            client,
            trace_id=trace_id,
            task_hash=task_hash,
        )
    except Exception as exc:
        log.warning(
            "Observability worker task start failed; continuing error=%s",
            type(exc).__name__,
        )
        return None


class _ParentWorkerSession:
    """Supervisor-side state machine turning child JSONL events into one Trace."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.started = perf_counter()
        self._wt: _WorkerTelemetry | None = None
        self._open: dict[str, list[_SpanHandle]] = {}
        self._finished = False
        self._broken = False

    def feed_line(self, line: str) -> bool:
        if not line.startswith(_TELEMETRY_PREFIX):
            return False
        try:
            payload = json.loads(line[len(_TELEMETRY_PREFIX) :])
        except (TypeError, ValueError):
            return True
        if not isinstance(payload, dict):
            return True
        try:
            self._dispatch(payload)
        except Exception as exc:
            self._broken = True
            log.warning(
                "Observability worker stream event failed error=%s",
                type(exc).__name__,
            )
        return True

    def _ensure_root(self, payload: dict[str, Any]) -> None:
        if self._wt is not None:
            return
        trace_id = str(payload.get("trace_id", ""))
        task_hash = str(payload.get("task_hash", ""))
        if not _TRACE_ID_HEX.match(trace_id):
            self._broken = True
            return
        if not _HEX_HASH.match(task_hash):
            self._broken = True
            return
        self._wt = _WorkerTelemetry(
            self.client, trace_id=trace_id, task_hash=task_hash
        )

    def _dispatch(self, payload: dict[str, Any]) -> None:
        if self._broken or self._finished:
            return
        kind = payload.get("event")
        if kind == "root_start":
            self._ensure_root(payload)
        elif kind == "set":
            if self._wt is None:
                return
            fields = _clean_metadata(payload.get("fields") or {})
            if fields:
                self._wt.set(**fields)
        elif kind == "increment":
            if self._wt is None:
                return
            key = payload.get("key")
            delta = payload.get("delta")
            if (
                isinstance(key, str)
                and key in _INT_METADATA_KEYS
                and isinstance(delta, int)
                and not isinstance(delta, bool)
                and delta > 0
            ):
                self._wt.increment(key, delta)
        elif kind == "stage_start":
            if self._wt is None:
                return
            name = payload.get("name")
            if name not in _WORKER_STAGE_NAMES:
                return
            metadata = _clean_metadata(payload.get("metadata") or {})
            handle = self._wt.child(name, metadata)
            if handle is not None:
                self._open.setdefault(name, []).append(handle)
        elif kind == "stage_end":
            if self._wt is None:
                return
            name = payload.get("name")
            stack = self._open.get(name) if isinstance(name, str) else None
            handle = stack.pop() if stack else None
            if handle is None:
                return
            status = payload.get("status")
            if status not in _STATUSES:
                status = "failed"
            error_type = payload.get("error_type")
            if not (
                isinstance(error_type, str) and _ERROR_TYPE.match(error_type)
            ):
                error_type = None
            latency = payload.get("latency_ms")
            if not (
                isinstance(latency, int)
                and not isinstance(latency, bool)
                and latency >= 0
            ):
                latency = None
            self._wt.end_child(
                handle,
                status=status,
                metadata=_clean_metadata(payload.get("metadata") or {}),
                error_type=error_type,
                latency_ms=latency,
            )
        elif kind == "finish":
            if self._wt is None:
                return
            status = payload.get("status")
            if status not in _STATUSES:
                status = "failed"
            error_type = payload.get("error_type")
            if not (
                isinstance(error_type, str) and _ERROR_TYPE.match(error_type)
            ):
                error_type = None
            failure_stage = payload.get("failure_stage")
            if failure_stage not in _FAILURE_STAGES:
                failure_stage = None
            duration = payload.get("duration_ms")
            if not (
                isinstance(duration, int)
                and not isinstance(duration, bool)
                and duration >= 0
            ):
                duration = None
            self._finished = True
            self._wt.finish(
                status=status,
                error_type=error_type,
                duration_ms=duration,
                failure_stage=failure_stage,
            )
            self._open.clear()

    def close(self, *, status: str = "failed", error_type: str = "WorkerExited") -> None:
        if self._finished:
            return
        self._finished = True
        try:
            if self._wt is not None:
                duration = round((perf_counter() - self.started) * 1000)
                self._wt.finish(
                    status=status if status in _STATUSES else "failed",
                    error_type=error_type if _ERROR_TYPE.match(error_type) else None,
                    duration_ms=duration,
                )
        except Exception as exc:
            log.warning(
                "Observability worker session close failed error=%s",
                type(exc).__name__,
            )


class _ParentWorkerCollector:
    """Long-lived supervisor collector; owns the only worker-process SDK client."""

    def __init__(self, client: Any) -> None:
        self.client = client

    def session(self) -> _ParentWorkerSession:
        return _ParentWorkerSession(self.client)


def start_worker_collector(settings: Any) -> _ParentWorkerCollector | None:
    try:
        _controller.ensure_configured(settings)
        if not _controller.enabled or _controller.client is None:
            return None
        return _ParentWorkerCollector(_controller.client)
    except Exception as exc:
        log.warning(
            "Observability worker collector start failed; continuing error=%s",
            type(exc).__name__,
        )
        return None


def finish_worker_task(
    telemetry: Any,
    *,
    status: str,
    error_type: str | None = None,
) -> None:
    try:
        if telemetry is not None:
            telemetry.finish(status=status, error_type=error_type)
    except Exception as exc:
        log.warning(
            "Observability worker task finish failed error=%s", type(exc).__name__
        )


def shutdown_sync(timeout: float = 5.0) -> None:
    """Bounded flush/shutdown for standalone worker processes."""
    client = _controller.detach()
    if client is None:
        return
    done = threading.Event()

    def worker() -> None:
        try:
            _shutdown_blocking(client)
        finally:
            done.set()

    thread = threading.Thread(
        target=worker, name="por-observability-worker-shutdown", daemon=True
    )
    thread.start()
    if not done.wait(max(0.0, timeout)):
        log.warning(
            "Observability shutdown timed out after %.1fs; buffered spans may be dropped",
            timeout,
        )
