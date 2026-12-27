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
import threading
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import perf_counter, sleep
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
    }
)
_FIRST_RESPONSE_KINDS = frozenset(
    {"stream_delta", "final_delta_fallback", "non_stream_answer"}
)
_COMPONENTS = frozenset(
    {"router", "manager", "learning", "career", "summary", "memory", "unknown"}
)

_ALLOWED_METADATA_KEYS = frozenset(
    {
        "runId",
        "sessionHash",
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
    }
)
_BOOL_METADATA_KEYS = frozenset({"degraded", "stream", "incomplete", "unknownUsage"})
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
    }
)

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


def _clean_string(key: str, value: Any) -> Any:
    if key == "runId":
        try:
            return str(UUID(str(value)))
        except ValueError:
            return None
    if key == "sessionHash":
        text = str(value)
        return text if _HEX_HASH.match(text) else None
    if key == "route":
        return value if value in _ROUTES else None
    if key in {"agent", "previousAgent", "fromAgent", "toAgent"}:
        return value if value in _AGENTS else None
    if key == "component":
        return value if value in _COMPONENTS else None
    if key == "status":
        return value if value in _STATUSES else None
    if key == "firstResponseKind":
        return value if value in _FIRST_RESPONSE_KINDS else None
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


class _RetryingSpanExporter:
    """Export wrapper that retries failed batches on fresh HTTP connections.

    OTel BatchSpanProcessor permanently drops a batch once export() returns
    FAILURE. OTel 1.46's OTLP HTTP client uses `timeout` as a total budget for
    its internal retries, so one stalled TCP tunnel consumes the whole budget
    and fails without any fresh-connection retry. Retrying here before returning
    FAILURE lets BatchSpanProcessor keep the batch until a healthy tunnel sends
    it. Pool cleanup forces a new connection on the next attempt. Langfuse Cloud
    v4 deduplicates identical span IDs on readback (verified on Cloud 4.105.0).
    All calls execute on OTel background threads, never on the request path.
    """

    def __init__(
        self,
        inner: Any,
        *,
        max_attempts: int = 8,
        retry_budget_seconds: float = 45.0,
    ) -> None:
        self._inner = inner
        self._max_attempts = max(1, int(max_attempts))
        self._retry_budget_seconds = max(1.0, float(retry_budget_seconds))

    def export(self, spans: Any) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        started = perf_counter()
        last_result = SpanExportResult.FAILURE
        for attempt in range(self._max_attempts):
            try:
                result = self._inner.export(spans)
                if result is not None:
                    last_result = result
                if result == SpanExportResult.SUCCESS:
                    return result
            except Exception as exc:
                last_result = SpanExportResult.FAILURE
                log.warning(
                    "Observability export attempt raised error=%s",
                    type(exc).__name__,
                )
            elapsed = perf_counter() - started
            remaining = self._retry_budget_seconds - elapsed
            if attempt + 1 >= self._max_attempts or remaining <= 0.5:
                break
            self._clear_transport_pools()
            backoff = min(0.3 * (attempt + 1), 1.5, max(0.0, remaining - 0.2))
            if backoff > 0:
                sleep(backoff)
        return last_result

    def _clear_transport_pools(self) -> None:
        try:
            node = self._inner
            seen: set[int] = set()
            transport = None
            for _ in range(6):
                if node is None or id(node) in seen:
                    return
                seen.add(id(node))
                candidate = getattr(getattr(node, "_client", None), "_transport", None)
                if candidate is not None:
                    transport = candidate
                    break
                node = getattr(node, "_exporter", None)
            if transport is None:
                return
            sess = getattr(transport, "_session", None)
            if sess is not None and hasattr(sess, "close"):
                sess.close()
            pool = getattr(transport, "_pool", None)
            if pool is not None and hasattr(pool, "clear"):
                pool.clear()
            for mgr in (getattr(transport, "_proxy_managers", None) or {}).values():
                if hasattr(mgr, "clear"):
                    mgr.clear()
        except Exception:
            pass

    def shutdown(self, timeout_millis: int | None = None) -> None:
        # Accept timeout_millis so BatchProcessor's signature check calls us;
        # inner LangfuseTransformingSpanExporter.shutdown takes no arguments.
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        fn = getattr(self._inner, "force_flush", None)
        if callable(fn):
            try:
                return bool(fn(timeout_millis=timeout_millis))
            except TypeError:
                return bool(fn())
        return True


def _wrap_batch_exporters(provider: Any) -> None:
    """Install _RetryingSpanExporter around the SDK's default OTLP exporter."""
    try:
        active = getattr(provider, "_active_span_processor", None)
        for sp in getattr(active, "_span_processors", ()) or ():
            batch_proc = getattr(sp, "_batch_processor", None)
            if batch_proc is None:
                continue
            exporter = getattr(batch_proc, "_exporter", None)
            if exporter is None or isinstance(exporter, _RetryingSpanExporter):
                continue
            batch_proc._exporter = _RetryingSpanExporter(exporter)
    except Exception as exc:
        log.warning(
            "Observability export retry wrapper skipped error=%s",
            type(exc).__name__,
        )


def _build_client(
    *,
    public_key: str,
    secret_key: str,
    base_url: str | None,
    environment: str,
    timeout: int,
    span_exporter: Any | None = None,
) -> Any:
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
    client = Langfuse(**kwargs)
    if span_exporter is None:
        # Only wrap the default real OTLP exporter; custom test exporters are
        # already invoked directly and deterministically.
        _wrap_batch_exporters(provider)
    return client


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
            # Per-attempt OTLP timeout (seconds). Default 5s paired with
            # _RetryingSpanExporter: a stalled tunnel fails fast and retries on a
            # fresh connection rather than stalling longer before dropping a batch.
            timeout = _integer_env("LANGFUSE_TIMEOUT", 5, 1, 60)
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
        try:
            client.shutdown()
        except Exception as exc:
            log.warning(
                "Observability client cleanup failed error=%s", type(exc).__name__
            )

    def flush(self) -> None:
        client = self._client
        if client is None:
            return
        try:
            client.flush()
        except Exception as exc:
            log.warning("Observability flush failed error=%s", type(exc).__name__)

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


def flush() -> None:
    """Test/CLI helper; never called on the request path."""
    _controller.flush()


def reset() -> None:
    """Reset client state (tests and local verification only)."""
    _controller.reset()


def _shutdown_blocking(client: Any) -> None:
    try:
        client.flush()
    finally:
        try:
            client.shutdown()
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
        return _SpanHandle(
            span=span,
            started=perf_counter(),
            kind=as_type,
            parent_id=parent or None,
            base=_clean_metadata(base or {}),
        )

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
