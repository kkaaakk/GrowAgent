"""Phase 05.1 observability: privacy whitelist, lifecycle, tracing and performance guards."""

import asyncio
import json
import os
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AsyncOpenAI
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from por import db, models, observability
from por.api import app
from por.budget import BudgetExceeded
from por.config import Settings
from por.harness import RunMemory

ALICE = {"Authorization": "Bearer alice-observability-token"}
BOB = {"Authorization": "Bearer bob-observability-token"}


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


def _root(spans):
    roots = [span for span in spans if span.name == "growagent.run"]
    assert len(roots) == 1
    return roots[0]


def _named(spans, name):
    return [span for span in spans if span.name == name]


def _same_trace(spans):
    trace_ids = {span.context.trace_id for span in spans}
    assert len(trace_ids) == 1
    return trace_ids.pop()


def _fake_run(settings):
    return RunMemory(str(uuid4()), settings, "alice", str(uuid4()))


def test_disabled_and_missing_credentials_are_safe(monkeypatch, caplog):
    observability.reset()
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "false")
    monkeypatch.delenv("OBSERVABILITY_ENABLED", raising=False)
    assert Settings.from_env().observability_enabled is False
    settings = Settings(provider="dashscope", model="qwen-plus")
    assert observability.configure(settings) is False
    run = _fake_run(settings)
    assert observability.start_run(run) is None
    assert run.telemetry is None

    monkeypatch.setenv("OBSERVABILITY_ENABLED", "true")
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_BASE_URL", raising=False)
    monkeypatch.delenv("LANGFUSE_TRACING_ENVIRONMENT", raising=False)
    caplog.clear()
    with TestClient(app, headers=ALICE) as client:
        assert client.get("/health").status_code == 200
        assert observability.is_enabled() is False
    assert "LANGFUSE_PUBLIC_KEY" in caplog.text
    assert "sk-" not in caplog.text
    observability.reset()


def test_run_spans_hierarchy_usage_and_without_secrets(monkeypatch, exporter):
    settings = _enable(monkeypatch, exporter)
    run = _fake_run(settings)
    observability.reset()
    assert observability.configure(settings, span_exporter=exporter)

    async def scenario():
        telemetry = observability.start_run(run)
        assert telemetry is not None
        route = telemetry.route_start("qwen-flash")
        async with run.budget.call("router", model="qwen-flash") as usage:
            usage.update(input_tokens=10, output_tokens=2, total_tokens=12)
        telemetry.route_end(route, route="learning")
        telemetry.agent_started("learning")
        telemetry.tool_started("learning", "search_knowledge", "call_search_1")
        async with run.budget.call(
            "search_knowledge", tool_id="call_search_1", search=True, model=None
        ):
            pass
        telemetry.tool_finished("call_search_1", failed=False)
        async with run.budget.call("learning", model="qwen-plus") as usage:
            observability.mark_generation_first_token()
            usage.update(input_tokens=20, output_tokens=5, total_tokens=25)
        observability.mark_first_response(run, "stream_delta")
        observability.mark_answer_ready(run)
        observability.mark_saved(run)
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
        return telemetry

    telemetry = asyncio.run(scenario())
    spans = _take(exporter)
    _same_trace(spans)
    root = _root(spans)
    assert format(root.context.trace_id, "032x") == telemetry.trace_id
    assert json.loads(root.attributes["langfuse.trace.metadata.runId"]) == run.run_id
    assert root.attributes["session.id"] == observability.opaque_session(run.session_id)
    assert root.attributes["langfuse.trace.name"] == "GrowAgent Run"
    assert _meta(root, "runId") == run.run_id
    assert _meta(root, "route") == "learning"
    assert _meta(root, "status") == "completed"
    assert _meta(root, "modelCalls") == 2
    assert _meta(root, "toolCalls") == 1
    assert _meta(root, "searchCalls") == 1
    assert _meta(root, "inputTokens") == 30
    assert _meta(root, "outputTokens") == 7
    assert _meta(root, "totalTokens") == 37
    assert _meta(root, "unknownModelUsage") == 0
    assert _meta(root, "stream") is False
    assert _meta(root, "firstResponseMs") >= 0
    assert _meta(root, "answerReadyMs") >= 0
    assert _meta(root, "savedMs") >= 0

    route_span = _named(spans, "router")[0]
    assert route_span.parent.span_id == root.context.span_id
    assert _meta(route_span, "route") == "learning"
    assert _meta(route_span, "degraded") is False
    router_gen = _named(spans, "llm.router")[0]
    assert router_gen.parent.span_id == route_span.context.span_id
    assert router_gen.attributes["langfuse.observation.model.name"] == "qwen-flash"
    assert json.loads(router_gen.attributes["langfuse.observation.usage_details"]) == {
        "input_tokens": 10,
        "output_tokens": 2,
        "total_tokens": 12,
    }
    assert _meta(router_gen, "status") == "ok"
    assert _meta(router_gen, "component") == "router"

    agent_span = _named(spans, "agent.learning")[0]
    assert agent_span.parent.span_id == root.context.span_id
    tool_span = _named(spans, "tool.search_knowledge")[0]
    assert tool_span.parent.span_id == agent_span.context.span_id
    assert _meta(tool_span, "agent") == "learning"
    assert _meta(tool_span, "callId") == "call_search_1"
    assert _meta(tool_span, "status") == "ok"
    gen = _named(spans, "llm.learning")[0]
    assert gen.parent.span_id == agent_span.context.span_id
    assert json.loads(gen.attributes["langfuse.observation.usage_details"]) == {
        "input_tokens": 20,
        "output_tokens": 5,
        "total_tokens": 25,
    }
    assert _meta(gen, "ttftMs") >= 0
    assert gen.attributes.get("langfuse.observation.completion_start_time")
    for span in spans:
        assert "langfuse.observation.input" not in span.attributes
        assert "langfuse.observation.output" not in span.attributes
        assert "alice" not in str(span.attributes)


def test_streaming_ttft_usage_missing_errors_and_cancel(monkeypatch, exporter):
    settings = _enable(monkeypatch, exporter)

    async def scenario():
        run = _fake_run(settings)
        telemetry = observability.start_run(run)
        telemetry.agent_started("learning")
        async with run.budget.call("learning", model="qwen-plus") as usage:
            await asyncio.sleep(0)
            observability.mark_generation_first_token()
            usage.update(input_tokens=5, output_tokens=1, total_tokens=6)
        async with run.budget.call("learning", model="qwen-plus"):
            pass
        with pytest.raises(RuntimeError):
            async with run.budget.call("learning", model="qwen-plus"):
                raise RuntimeError("SECRET_ERROR_MESSAGE")
        with pytest.raises(asyncio.CancelledError):
            async with run.budget.call("learning", model="qwen-plus"):
                raise asyncio.CancelledError()
        usage = await run.budget.finish()
        observability.finish_run(
            run, telemetry, status="cancelled", error_type="CancelledError", usage=usage
        )
        return usage

    usage = asyncio.run(scenario())
    spans = _take(exporter)
    generations = sorted(
        _named(spans, "llm.learning"), key=lambda span: span.start_time
    )
    receipts = [r for r in usage["receipts"] if r["kind"] == "model"]
    assert len(generations) == len(receipts) == 4
    assert _meta(generations[0], "status") == "ok"
    assert _meta(generations[0], "ttftMs") >= 0
    assert _meta(generations[0], "unknownUsage") is False
    assert generations[0].attributes.get("langfuse.observation.completion_start_time")
    assert _meta(generations[1], "status") == "ok"
    assert _meta(generations[1], "unknownUsage") is True
    assert "langfuse.observation.usage_details" not in generations[1].attributes
    assert _meta(generations[2], "status") == "error"
    assert _meta(generations[2], "errorType") == "RuntimeError"
    assert _meta(generations[2], "unknownUsage") is True
    assert _meta(generations[3], "status") == "cancelled"
    assert _meta(generations[3], "errorType") == "CancelledError"
    assert all("SECRET_ERROR_MESSAGE" not in str(s.attributes) for s in spans)
    root = _root(spans)
    assert _meta(root, "status") == "cancelled"
    assert _meta(root, "errorType") == "CancelledError"
    assert _meta(root, "unknownModelUsage") == 3


def test_budget_rejection_and_unfinished_tool(monkeypatch, exporter):
    settings = _enable(monkeypatch, exporter, max_tool_calls=1)
    run = _fake_run(settings)

    async def scenario():
        telemetry = observability.start_run(run)
        telemetry.agent_started("manager")
        telemetry.tool_started("manager", "read_file", "call_ok")
        async with run.budget.call("read_file", tool_id="call_ok"):
            pass
        telemetry.tool_finished("call_ok", failed=False)
        telemetry.tool_started("manager", "search_knowledge", "call_rejected")
        with pytest.raises(BudgetExceeded):
            async with run.budget.call("search_knowledge", tool_id="call_rejected"):
                pytest.fail("must not admit")
        telemetry.tool_started("manager", "read_file", "call_unfinished")
        usage = await run.budget.finish()
        observability.finish_run(
            run,
            telemetry,
            status="failed",
            error_type="RuntimeError",
            usage=usage,
            route="manager",
            agent="manager",
        )

    asyncio.run(scenario())
    spans = _take(exporter)
    tools = {
        span.name + ":" + str(span.context.span_id): span
        for span in spans
        if span.name.startswith("tool.")
    }
    kinds = [
        span
        for span in spans
        if span.attributes.get("langfuse.observation.type") == "tool"
    ]
    by_call = {_meta(span, "callId"): span for span in kinds}
    assert _meta(by_call["call_ok"], "status") == "ok"
    assert _meta(by_call["call_rejected"], "status") == "rejected"
    assert _meta(by_call["call_rejected"], "errorType") == "BudgetExceeded"
    assert _meta(by_call["call_unfinished"], "status") == "failed"
    assert _meta(by_call["call_unfinished"], "incomplete") is True
    assert _meta(by_call["call_unfinished"], "errorType") == "RuntimeError"
    assert len(tools) == 3
    root = _root(spans)
    assert _meta(root, "toolCalls") == 1
    assert _meta(root, "status") == "failed"


def test_budget_exceeded_interrupted_tool_not_rejected_and_cancel_level(
    monkeypatch, exporter
):
    settings = _enable(monkeypatch, exporter, max_tool_calls=1)
    run = _fake_run(settings)

    async def scenario():
        telemetry = observability.start_run(run)
        telemetry.agent_started("learning")
        # Model run budget (kind=model) receipt is separate from tool budget.
        async with run.budget.call("list_files", tool_id="call_admitted_inflight"):
            telemetry.tool_started("learning", "list_files", "call_admitted_inflight")
            # Parallel second tool is started by SDK hook, then rejected by budget.
            telemetry.tool_started("learning", "list_files", "call_rejected")
            try:
                async with run.budget.call("list_files", tool_id="call_rejected"):
                    pytest.fail("second tool must exceed budget")
            except BudgetExceeded:
                # In real chat.py execute(), BudgetExceeded aborts the Run and enters
                # finally -> finish_run(status="budget_exceeded") while the admitted
                # tool span has not received on_tool_end yet (tool spans close via hook).
                pass
        usage = await run.budget.finish()
        observability.finish_run(
            run,
            telemetry,
            status="budget_exceeded",
            error_type="BudgetExceeded",
            usage=usage,
            route="learning",
            agent="learning",
        )

    asyncio.run(scenario())
    spans = _take(exporter)
    by_call = {
        _meta(s, "callId"): s
        for s in spans
        if s.attributes.get("langfuse.observation.type") == "tool"
    }
    assert _meta(by_call["call_rejected"], "status") == "rejected"
    assert _meta(by_call["call_rejected"], "errorType") == "BudgetExceeded"
    assert by_call["call_rejected"].attributes["langfuse.observation.level"] == "WARNING"
    inflight = by_call["call_admitted_inflight"]
    assert _meta(inflight, "status") == "cancelled"
    assert _meta(inflight, "incomplete") is True
    assert _meta(inflight, "errorType") == "BudgetExceeded"
    assert inflight.attributes["langfuse.observation.level"] == "WARNING"
    root = _root(spans)
    assert _meta(root, "toolCalls") == 1
    assert _meta(root, "status") == "budget_exceeded"
    rejected_spans = [
        s
        for s in spans
        if s.attributes.get("langfuse.observation.type") == "tool"
        and _meta(s, "status") == "rejected"
    ]
    assert len(rejected_spans) == 1

    # Cancelled generation & agent also use WARNING level (consistent with root).
    run2 = _fake_run(settings)
    telemetry2 = observability.start_run(run2)
    telemetry2.agent_started("learning")
    receipt = {"kind": "model", "component": "learning", "status": "admitted"}
    telemetry2.model_started(receipt, model="qwen-plus")
    telemetry2.model_finished(
        receipt,
        usage={},
        status="unconfirmed",
        error_type="CancelledError",
    )
    u2 = asyncio.run(run2.budget.finish())
    observability.finish_run(
        run2,
        telemetry2,
        status="cancelled",
        error_type="CancelledError",
        usage=u2,
    )
    spans2 = _take(exporter)
    gen = _named(spans2, "llm.learning")[0]
    assert _meta(gen, "status") == "cancelled"
    assert gen.attributes["langfuse.observation.level"] == "WARNING"
    agent = _named(spans2, "agent.learning")[0]
    assert _meta(agent, "status") == "cancelled"
    assert agent.attributes["langfuse.observation.level"] == "WARNING"


def test_retrying_span_exporter_recovers_without_premature_drop():
    import time

    from opentelemetry.sdk.trace.export import SpanExportResult

    class FakeSession:
        def __init__(self):
            self.closed = 0

        def close(self):
            self.closed += 1

    class FakeTransport:
        def __init__(self):
            self._session = FakeSession()

    class FakeOTLP:
        def __init__(self):
            self._client = type("C", (), {"_transport": FakeTransport()})()

    class FakeInner:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.calls = 0
            self.otlp = FakeOTLP()
            self._exporter = self.otlp
            self.shutdown_args = []
            self.flush_calls = []

        def export(self, spans):
            self.calls += 1
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        def shutdown(self):
            self.shutdown_args.append("shutdown")

        def force_flush(self, timeout_millis=30000):
            self.flush_calls.append(timeout_millis)
            return True

    inner = FakeInner(
        [SpanExportResult.FAILURE, RuntimeError("boom"), SpanExportResult.SUCCESS]
    )
    wrapper = observability._RetryingSpanExporter(
        inner, max_attempts=3, retry_budget_seconds=10
    )
    assert wrapper.export([object()]) == SpanExportResult.SUCCESS
    assert inner.calls == 3
    assert inner.otlp._client._transport._session.closed == 2

    inner_ok = FakeInner([SpanExportResult.SUCCESS])
    wrapper_ok = observability._RetryingSpanExporter(inner_ok)
    assert wrapper_ok.export([1]) == SpanExportResult.SUCCESS
    assert inner_ok.calls == 1
    assert inner_ok.otlp._client._transport._session.closed == 0

    inner_bad = FakeInner([SpanExportResult.FAILURE] * 5)
    wrapper_bad = observability._RetryingSpanExporter(
        inner_bad, max_attempts=3, retry_budget_seconds=10
    )
    t0 = time.perf_counter()
    assert wrapper_bad.export([1]) == SpanExportResult.FAILURE
    assert inner_bad.calls == 3
    assert (time.perf_counter() - t0) < 3.0

    wrapper.shutdown(timeout_millis=1000)
    assert inner.shutdown_args == ["shutdown"]
    assert wrapper.force_flush(timeout_millis=123) is True
    assert inner.flush_calls == [123]


def test_parallel_agents_tools_and_concurrent_run_isolation(monkeypatch, exporter):
    settings = _enable(monkeypatch, exporter)

    async def one_run(index):
        run = _fake_run(settings)
        telemetry = observability.start_run(run)
        route = telemetry.route_start("qwen-flash")
        telemetry.route_end(route, route="manager")
        telemetry.agent_started("manager")

        async def delegate(agent, call_id, index):
            outer_call = f"delegate_{agent}_{index}"
            telemetry.tool_started("manager", f"ask_{agent}", outer_call)
            telemetry.agent_started(agent, delegation_tool_call_id=outer_call)
            async with run.budget.call(agent, model="qwen-plus") as usage:
                await asyncio.sleep(0)
                usage.update(input_tokens=10, output_tokens=2, total_tokens=12)
            telemetry.tool_started(agent, "list_files", call_id)
            async with run.budget.call("list_files", tool_id=call_id):
                await asyncio.sleep(0)
            telemetry.tool_finished(call_id, failed=False)
            telemetry.agent_finished(agent)
            telemetry.tool_finished(outer_call, failed=False)

        await asyncio.gather(
            delegate("learning", f"call_l_{index}", index),
            delegate("career", f"call_c_{index}", index),
        )
        telemetry.agent_finished("manager")
        usage = await run.budget.finish()
        observability.finish_run(
            run,
            telemetry,
            status="completed",
            usage=usage,
            route="manager",
            agent="manager",
        )
        return run, telemetry

    async def check():
        return await asyncio.gather(*(one_run(i) for i in range(4)))

    results = asyncio.run(check())
    spans = _take(exporter)
    roots = [span for span in spans if span.name == "growagent.run"]
    assert len(roots) == 4
    trace_ids = {span.context.trace_id for span in roots}
    assert len(trace_ids) == 4
    for run, telemetry in results:
        root = next(
            span
            for span in roots
            if format(span.context.trace_id, "032x") == telemetry.trace_id
        )
        assert _meta(root, "runId") == run.run_id
        trace_spans = [s for s in spans if s.context.trace_id == root.context.trace_id]
        by_name = {}
        for span in trace_spans:
            by_name.setdefault(span.name, []).append(span)
        assert len(by_name["agent.manager"]) == 1
        manager = by_name["agent.manager"][0]
        assert len(by_name["agent.learning"]) == 1
        assert len(by_name["agent.career"]) == 1
        for name in ("learning", "career"):
            agent_span = by_name[f"agent.{name}"][0]
            outer_tool = next(
                span
                for span in by_name[f"tool.ask_{name}"]
                if _meta(span, "agent") == "manager"
            )
            assert outer_tool.parent.span_id == manager.context.span_id
            assert agent_span.parent.span_id == outer_tool.context.span_id
            assert (
                by_name[f"llm.{name}"][0].parent.span_id == agent_span.context.span_id
            )
            tool_for_agent = next(
                span
                for span in by_name["tool.list_files"]
                if _meta(span, "agent") == name
            )
            assert tool_for_agent.parent.span_id == agent_span.context.span_id
        calls = {_meta(span, "callId") for span in by_name["tool.list_files"]}
        assert len(calls) == 2
        assert _meta(root, "modelCalls") == 2
        assert _meta(root, "toolCalls") == 2
        assert _meta(root, "totalTokens") == 24


def test_privacy_whitelist_mask_and_export_stage_guard():
    raw_run = str(uuid4())
    cleaned = observability._clean_metadata(
        {
            "runId": raw_run,
            "model": "qwen-plus",
            "status": "ok",
            "route": "learning",
            "errorType": "RuntimeError",
            "unknown": "SECRET_MARKER",
            "toolName": "SECRET tool name with spaces",
            "callId": "call_1",
            "latencyMs": 12,
            "degraded": True,
            "inputTokens": None,
        }
    )
    assert cleaned == {
        "runId": raw_run,
        "model": "qwen-plus",
        "status": "ok",
        "route": "learning",
        "errorType": "RuntimeError",
        "callId": "call_1",
        "latencyMs": 12,
        "degraded": True,
    }
    assert "SECRET_MARKER" not in json.dumps(cleaned)
    masked = observability._mask_data(
        data={"runId": raw_run, "model": "qwen-plus", "leak": "SECRET_MARKER"}
    )
    assert masked == {"runId": raw_run, "model": "qwen-plus"}
    assert observability._mask_data(data={"messages": ["SECRET_PROMPT"]}) == {}
    assert observability._mask_data(data="SECRET_INPUT") == "[redacted]"
    assert observability._mask_data(data="SECRET_OUTPUT") == "[redacted]"

    fake_span = SimpleNamespace(
        attributes={
            "langfuse.observation.type": "generation",
            "langfuse.observation.input": '"SECRET_INPUT"',
            "langfuse.observation.output": '"SECRET_OUTPUT"',
            "langfuse.observation.metadata.component": '"learning"',
            "langfuse.observation.metadata.leak": '"SECRET_MARKER"',
            "langfuse.observation.metadata.status": '"ok"',
            "gen_ai.prompt": "SECRET_PROMPT",
            "http.request.header.authorization": "Bearer SECRET_KEY",
        }
    )
    result = observability._mask_otel_spans(
        params=SimpleNamespace(spans={"span-1": fake_span})
    )
    deleted = set(result.span_patches["span-1"].delete_attributes)
    assert {
        "langfuse.observation.input",
        "langfuse.observation.output",
        "langfuse.observation.metadata.leak",
        "gen_ai.prompt",
        "http.request.header.authorization",
    } <= deleted
    assert "langfuse.observation.type" not in deleted
    assert "langfuse.observation.metadata.component" not in deleted
    assert "langfuse.observation.metadata.status" not in deleted
    assert observability._should_export_span(
        SimpleNamespace(instrumentation_scope=SimpleNamespace(name="langfuse-sdk"))
    )
    assert not observability._should_export_span(
        SimpleNamespace(instrumentation_scope=SimpleNamespace(name="httpx"))
    )


def test_reporting_exception_never_breaks_budget_or_model(monkeypatch, exporter):
    settings = _enable(monkeypatch, exporter)
    run = _fake_run(settings)

    async def scenario():
        telemetry = observability.start_run(run)
        assert telemetry is not None
        broken = SimpleNamespace()

        def fail(*args, **kwargs):
            raise RuntimeError("SECRET_REPORT_FAILURE")

        monkeypatch.setattr(telemetry.client, "start_observation", fail)
        telemetry.route_start("qwen-flash")
        telemetry.agent_started("learning")
        telemetry.tool_started("learning", "read_file", "call_1")
        async with run.budget.call("read_file", tool_id="call_1"):
            pass
        telemetry.tool_finished("call_1", failed=False)
        async with run.budget.call("learning", model="qwen-plus") as usage:
            usage.update(input_tokens=1, output_tokens=1, total_tokens=2)
        usage = await run.budget.finish()
        assert usage["total_tokens"] == 2
        observability.finish_run(run, telemetry, status="completed", usage=usage)
        assert run.budget.observer is None
        return broken

    assert asyncio.run(scenario()) is not None


def test_unreachable_langfuse_and_bounded_shutdown(monkeypatch):
    observability.reset()
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LANGFUSE_TRACING_ENVIRONMENT", "test")
    real_build = observability._build_client

    def unreachable(**kwargs):
        kwargs["span_exporter"] = None
        return real_build(**kwargs)

    monkeypatch.setattr(observability, "_build_client", unreachable)
    settings = Settings(
        provider="dashscope",
        model="qwen-plus",
        observability_enabled=True,
        observability_shutdown_timeout_seconds=1,
    )
    started = time.perf_counter()
    assert observability.configure(settings) is True
    run = _fake_run(settings)

    async def scenario():
        telemetry = observability.start_run(run)
        async with run.budget.call("learning", model="qwen-plus") as usage:
            usage.update(input_tokens=3, output_tokens=2, total_tokens=5)
        usage = await run.budget.finish()
        observability.finish_run(run, telemetry, status="completed", usage=usage)

    asyncio.run(scenario())
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0
    shutdown_started = time.perf_counter()
    asyncio.run(observability.shutdown(timeout=1.0))
    assert time.perf_counter() - shutdown_started < 2.5
    observability.reset()


def test_shutdown_is_bounded_and_flushes_remaining_spans(monkeypatch):
    exporter = InMemorySpanExporter()
    settings = _enable(monkeypatch, exporter)
    run = _fake_run(settings)
    telemetry = observability.start_run(run)
    observability.finish_run(run, telemetry, status="completed", usage={})
    asyncio.run(observability.shutdown(timeout=2.0))
    assert len(exporter.get_finished_spans()) >= 1

    class SlowClient:
        def flush(self):
            time.sleep(0.4)

        def shutdown(self):
            time.sleep(0.4)

    observability._controller._client = SlowClient()
    observability._controller._enabled = True
    started = time.perf_counter()
    asyncio.run(observability.shutdown(timeout=0.05))
    assert time.perf_counter() - started < 0.3
    observability.reset()


class Provider:
    def __init__(self):
        self.requests = []
        self.responses = []
        self.started = asyncio.Event()

    def client(self, settings):
        return AsyncOpenAI(
            api_key="fixture",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.respond)),
        )

    async def respond(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        value = self.responses.pop(0)
        if value is None:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        if value == "block":
            self.started.set()
            await asyncio.Event().wait()
        finish = "stop"
        calls = None
        if isinstance(value, dict):
            msg = dict(role="assistant", content=value.get("content"))
            calls = value.get("tools")
        elif isinstance(value, list):
            msg = dict(role="assistant", content=None)
            calls = value
        else:
            msg = dict(role="assistant", content=value)
        if calls is not None:
            finish = "tool_calls"
            msg.update(
                tool_calls=[
                    dict(
                        id=f"call_{name}_{len(self.requests)}_{i}",
                        type="function",
                        function=dict(name=name, arguments=json.dumps(args)),
                    )
                    for i, (name, args) in enumerate(calls)
                ],
            )
        meta = dict(id="fixture", model=body["model"], created=100)
        usage = dict(prompt_tokens=10, completion_tokens=2, total_tokens=12)
        if not body.get("stream"):
            return httpx.Response(
                200,
                json=dict(
                    **meta,
                    object="chat.completion",
                    choices=[dict(index=0, finish_reason=finish, message=msg)],
                    usage=usage,
                ),
            )
        for i, call in enumerate(msg.get("tool_calls", [])):
            call["index"] = i
        chunks = [
            dict(choices=[dict(index=0, finish_reason=None, delta=msg)]),
            dict(choices=[dict(index=0, finish_reason=finish, delta={})]),
            dict(choices=[], usage=usage),
        ]
        stream = (
            "".join(
                "data: "
                + json.dumps(dict(**meta, object="chat.completion.chunk", **chunk))
                + "\n\n"
                for chunk in chunks
            )
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, text=stream
        )


@pytest.fixture(scope="module")
def obs_database():
    if not os.environ.get("POR_TEST_DATABASE_URL"):
        pytest.skip("requires a PostgreSQL test server")
    url = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = "grow_test_" + uuid4().hex[:12]
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield url.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def obs_service(monkeypatch, obs_database, tmp_path):
    exporter = InMemorySpanExporter()
    observability.reset()
    real_build = observability._build_client

    def build(**kwargs):
        kwargs["span_exporter"] = exporter
        return real_build(**kwargs)

    monkeypatch.setattr(observability, "_build_client", build)
    monkeypatch.setenv("POR_DATABASE_URL", obs_database)
    monkeypatch.setenv(
        "POR_API_TOKENS",
        json.dumps(
            {"alice": ALICE["Authorization"][7:], "bob": BOB["Authorization"][7:]}
        ),
    )
    monkeypatch.setenv("POR_WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("POR_ENABLE_MEMORY", "false")
    monkeypatch.setenv("POR_ENABLE_TAVILY", "false")
    monkeypatch.setenv("POR_ENABLE_RAG", "false")
    monkeypatch.setenv("POR_RECENT_TURNS", "1")
    monkeypatch.setenv("POR_SUMMARY_THRESHOLD_CHARS", "1")
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LANGFUSE_TRACING_ENVIRONMENT", "test")
    provider = Provider()
    monkeypatch.setattr(models, "model_client", provider.client)
    with TestClient(app, headers=ALICE) as client:
        assert observability.is_enabled() is True
        sid = client.post("/sessions").json()["session_id"]
        yield client, sid, provider, exporter
    db.engine().dispose()
    observability.reset()


def _chat(sid, message="hello", stream=False):
    return dict(session_id=sid, request_id=str(uuid4()), message=message, stream=stream)


def _frames(response):
    assert response.status_code == 200
    return [
        (event[7:], json.loads(data[6:]))
        for event, data in [
            item.splitlines() for item in response.text.strip().split("\n\n")
        ]
    ]


def _common_tree_checks(spans, expected_trace_id=None):
    root = _root(spans)
    _same_trace(spans)
    if expected_trace_id:
        assert format(root.context.trace_id, "032x") == expected_trace_id
    ids = {span.context.span_id for span in spans}
    for span in spans:
        if span is root:
            continue
        assert span.parent is not None
        assert span.parent.span_id in ids
    return root


def test_integration_non_stream_and_stream_traces(obs_service):
    client, sid, provider, exporter = obs_service
    provider.responses = ['{"route":"learning"}', "alpha answer"]
    result = client.post("/chat", json=_chat(sid, "teach me", False)).json()
    assert result["status"] == "completed" and result["agent"] == "learning"
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    run_id = result["run_id"]
    assert json.loads(root.attributes["langfuse.trace.metadata.runId"]) == run_id
    assert format(
        root.context.trace_id, "032x"
    ) == observability._controller.client.create_trace_id(
        seed=f"growagent-run:{run_id}"
    )
    assert root.attributes["session.id"] == observability.opaque_session(sid)
    assert sid not in json.dumps([dict(s.attributes) for s in spans])
    assert _meta(root, "route") == "learning"
    assert _meta(root, "agent") == "learning"
    assert _meta(root, "status") == "completed"
    assert _meta(root, "modelCalls") == result["usage"]["model_calls"] == 2
    assert _meta(root, "toolCalls") == result["usage"]["tool_calls"] == 0
    assert _meta(root, "searchCalls") == result["usage"]["search_calls"] == 0
    assert _meta(root, "inputTokens") == result["usage"]["input_tokens"] == 20
    assert _meta(root, "outputTokens") == result["usage"]["output_tokens"] == 4
    assert _meta(root, "totalTokens") == result["usage"]["total_tokens"] == 24
    assert _meta(root, "unknownModelUsage") == 0
    assert _meta(root, "firstResponseKind") == "non_stream_answer"
    assert _meta(root, "firstResponseMs") >= 0
    assert _meta(root, "answerReadyMs") >= 0
    assert _meta(root, "savedMs") >= 0
    assert _meta(root, "stream") is False
    router = _named(spans, "llm.router")
    gen = _named(spans, "llm.learning")
    assert len(router) == len(gen) == 1
    assert router[0].parent.span_id == _named(spans, "router")[0].context.span_id
    assert gen[0].parent.span_id == _named(spans, "agent.learning")[0].context.span_id
    assert (
        len(
            [
                s
                for s in spans
                if s.attributes.get("langfuse.observation.type") == "generation"
            ]
        )
        == 2
    )

    provider.responses = ['{"route":"career"}', "beta answer"]
    events = _frames(client.post("/chat", json=_chat(sid, "job", True)))
    assert events[-1][0] == "done"
    assert events[-1][1]["agent"] == "career"
    assert [d["text"] for k, d in events if k == "delta"] == ["beta answer"]
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    assert _meta(root, "route") == "career"
    assert _meta(root, "stream") is True
    assert _meta(root, "firstResponseKind") == "stream_delta"
    assert _meta(root, "firstResponseMs") <= _meta(root, "answerReadyMs")
    assert _meta(root, "answerReadyMs") <= _meta(root, "savedMs")
    stream_gen = _named(spans, "llm.career")[0]
    assert stream_gen.attributes.get("langfuse.observation.completion_start_time")
    assert _meta(stream_gen, "ttftMs") >= 0
    assert _meta(stream_gen, "status") == "ok"
    assert json.loads(stream_gen.attributes["langfuse.observation.usage_details"]) == {
        "input_tokens": 10,
        "output_tokens": 2,
        "total_tokens": 12,
    }


def test_integration_handoff_and_parallel_agent_as_tool(obs_service):
    client, sid, provider, exporter = obs_service
    provider.responses = [
        '{"route":"learning"}',
        [("transfer_to_manager", {})],
        "manager final",
    ]
    result = client.post("/chat", json=_chat(sid, "handoff")).json()
    assert result["status"] == "completed" and result["agent"] == "manager"
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    assert _meta(root, "agent") == "manager"
    assert _meta(root, "route") == "learning"
    learning = _named(spans, "agent.learning")[0]
    manager = _named(spans, "agent.manager")[0]
    handoff = _named(spans, "handoff.learning->manager")[0]
    assert _meta(learning, "status") == "handoff"
    assert handoff.parent.span_id == learning.context.span_id
    assert _meta(handoff, "fromAgent") == "learning"
    assert _meta(handoff, "toAgent") == "manager"
    assert manager.parent.span_id == root.context.span_id
    assert handoff.parent.span_id != manager.parent.span_id
    assert _named(spans, "llm.manager")[0].parent.span_id == manager.context.span_id
    assert len(_named(spans, "llm.learning")) == 1
    assert _meta(root, "modelCalls") == 3
    assert _meta(root, "toolCalls") == 0
    assert _meta(root, "totalTokens") == 36

    provider.responses = [
        '{"route":"manager"}',
        [("ask_learning", {"input": "teach"}), ("ask_career", {"input": "job"})],
        "child one",
        "child two",
        "integrated answer",
    ]
    result = client.post("/chat", json=_chat(sid, "mixed")).json()
    assert result["status"] == "completed" and result["agent"] == "manager"
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    manager = _named(spans, "agent.manager")[0]
    ask_learning = _named(spans, "tool.ask_learning")[0]
    ask_career = _named(spans, "tool.ask_career")[0]
    assert ask_learning.parent.span_id == manager.context.span_id
    assert ask_career.parent.span_id == manager.context.span_id
    assert _meta(ask_learning, "callId") != _meta(ask_career, "callId")
    learning = _named(spans, "agent.learning")[0]
    career = _named(spans, "agent.career")[0]
    assert learning.parent.span_id == ask_learning.context.span_id
    assert career.parent.span_id == ask_career.context.span_id
    assert _named(spans, "llm.learning")[0].parent.span_id == learning.context.span_id
    assert _named(spans, "llm.career")[0].parent.span_id == career.context.span_id
    manager_gens = _named(spans, "llm.manager")
    assert len(manager_gens) == 2
    assert all(span.parent.span_id == manager.context.span_id for span in manager_gens)
    generations = [
        s
        for s in spans
        if s.attributes.get("langfuse.observation.type") == "generation"
    ]
    assert len(generations) == 5
    assert len({span.context.span_id for span in generations}) == 5
    receipts = [r for r in result["usage"]["receipts"] if r["kind"] == "model"]
    assert len(receipts) == 5
    assert (
        sum(r.get("total_tokens", 0) for r in receipts)
        == _meta(root, "totalTokens")
        == 60
    )
    assert _meta(root, "modelCalls") == 5
    assert _meta(root, "toolCalls") == 2
    assert _meta(root, "unknownModelUsage") == 0


def test_integration_tool_failure_and_user_cancel_and_provider_failure(obs_service):
    client, sid, provider, exporter = obs_service
    provider.responses = [
        '{"route":"learning"}',
        [("list_files", {"path": "."}), ("read_file", {"path": "missing.txt"})],
        "answer after tools",
    ]
    result = client.post("/chat", json=_chat(sid, "tools")).json()
    assert result["status"] == "completed"
    assert result["usage"]["tool_calls"] == 2
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    tools = [s for s in spans if s.name.startswith("tool.")]
    by_name = {span.name: span for span in tools}
    assert _meta(by_name["tool.list_files"], "status") == "ok"
    assert _meta(by_name["tool.read_file"], "status") == "failed"
    assert _meta(by_name["tool.read_file"], "errorType") == "ToolError"
    learning = _named(spans, "agent.learning")[0]
    assert all(span.parent.span_id == learning.context.span_id for span in tools)
    assert _meta(root, "toolCalls") == 2
    assert _meta(root, "status") == "completed"

    provider.responses = ['{"route":"learning"}', None]
    failed = client.post("/chat", json=_chat(sid, "fail"))
    assert failed.status_code == 502
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    assert _meta(root, "status") == "failed"
    assert _meta(root, "errorType")
    gens = _named(spans, "llm.learning")
    assert len(gens) == 1
    assert _meta(gens[0], "status") == "error"
    assert _meta(gens[0], "unknownUsage") is True
    assert client.get("/health").status_code == 200

    async def disconnect():
        provider.responses = ['{"route":"learning"}', "block"]
        sent = []
        incoming = [
            dict(
                type="http.request",
                body=json.dumps(_chat(sid, "cancel", True)).encode(),
            )
        ]

        async def receive():
            if incoming:
                return incoming.pop()
            await asyncio.wait_for(provider.started.wait(), 5)
            return {"type": "http.disconnect"}

        async def send(event):
            sent.append(event)

        await app(
            dict(
                type="http",
                method="POST",
                path="/chat",
                query_string=b"",
                scheme="http",
                headers=[
                    (b"authorization", ALICE["Authorization"].encode()),
                    (b"content-type", b"application/json"),
                ],
                http_version="1.1",
                asgi={"spec_version": "2.3"},
            ),
            receive,
            send,
        )
        start = next(e["body"] for e in sent if b"event: start" in e.get("body", b""))
        return json.loads(start.splitlines()[1][6:])["run_id"]

    # Use the same in-process app/loop as the TestClient.
    rid = client.portal.call(disconnect)
    assert client.get(f"/runs/{rid}").json()["status"] == "cancelled"
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    assert _meta(root, "status") == "cancelled"
    assert _meta(root, "errorType") == "CancelledError"
    gens = _named(spans, "llm.learning")
    assert len(gens) == 1
    assert _meta(gens[0], "status") == "cancelled"
    assert _meta(gens[0], "unknownUsage") is True
    agent = _named(spans, "agent.learning")[0]
    assert _meta(agent, "status") == "cancelled"
    assert _meta(agent, "incomplete") is True


def test_integration_budget_exceeded_and_privacy_markers(obs_service, monkeypatch):
    client, sid, provider, exporter = obs_service
    provider.responses = ['{"route":"learning"}', "answer"]
    monkeypatch.setenv("POR_MAX_MODEL_CALLS", "1")
    limited = client.post("/chat", json=_chat(sid, "budget"))
    assert limited.status_code == 429
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    assert _meta(root, "status") == "budget_exceeded"
    assert _meta(root, "errorType") == "BudgetExceeded"
    assert _meta(root, "modelCalls") == 1
    assert len(_named(spans, "llm.learning")) == 0
    assert _meta(_named(spans, "agent.learning")[0], "status") == "budget_exceeded"
    monkeypatch.setenv("POR_MAX_MODEL_CALLS", "32")

    class LeakyMemory:
        def __init__(self):
            self.updates = []

        async def load(self, _run, _message=None):
            return {
                "profile": "# 用户画像\nSECRET_MEMORY_MARKER 喜欢几何",
                "progress": "# 进展\nSECRET_PROGRESS_MARKER",
                "chars": 40,
            }

        async def update(self, _run, message, answer, _history, _stats):
            self.updates.append((message, answer))
            raise RuntimeError("SECRET_MEMORY_ERROR_MARKER")

    memory = LeakyMemory()
    monkeypatch.setenv("POR_ENABLE_MEMORY", "true")
    monkeypatch.setattr(app.state, "memory", memory)
    provider.responses = ['{"route":"learning"}', "SECRET_ANSWER_MARKER"]
    response = client.post("/chat", json=_chat(sid, "SECRET_USER_MARKER please answer"))
    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert memory.updates and memory.updates[0][0].startswith("SECRET_USER_MARKER")
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    assert _meta(root, "status") == "completed"
    payload = json.dumps([dict(s.attributes) for s in spans], ensure_ascii=False)
    for marker in (
        "SECRET_USER_MARKER",
        "SECRET_ANSWER_MARKER",
        "SECRET_MEMORY_MARKER",
        "SECRET_PROGRESS_MARKER",
        "SECRET_MEMORY_ERROR_MARKER",
        sid,
        "alice-observability-token",
    ):
        assert marker not in payload
    for span in spans:
        assert "langfuse.observation.input" not in span.attributes
        assert "langfuse.observation.output" not in span.attributes


def test_integration_reporting_failure_keeps_business_result(obs_service, monkeypatch):
    client, sid, provider, exporter = obs_service
    provider.responses = ['{"route":"learning"}', "still works"]
    client_obj = observability._controller.client
    original = client_obj.start_observation
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("SECRET_TRANSPORT_DETAIL")
        return original(*args, **kwargs)

    monkeypatch.setattr(client_obj, "start_observation", flaky)
    response = client.post("/chat", json=_chat(sid, "resilient"))
    assert response.status_code == 200
    assert response.json()["answer"] == "still works"
    assert response.json()["status"] == "completed"
    spans = _take(exporter)
    root = _root(spans)
    assert _meta(root, "status") == "completed"
    assert "SECRET_TRANSPORT_DETAIL" not in json.dumps(
        [dict(s.attributes) for s in spans]
    )


def test_integration_router_fallback_and_multiturn_session(obs_service):
    client, sid, provider, exporter = obs_service
    provider.responses = [
        '{"route":"learning"}',
        "turn one answer",
        None,
        "manager fallback answer",
    ]
    first = client.post("/chat", json=_chat(sid, "first", False)).json()
    assert first["status"] == "completed"
    first_spans = _take(exporter)
    first_root = _common_tree_checks(first_spans)
    first_session = first_root.attributes["session.id"]

    second = client.post("/chat", json=_chat(sid, "second turn", False))
    assert second.status_code == 200
    assert second.json()["route"] == "manager"
    assert second.json()["agent"] == "manager"
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    assert root.context.trace_id != first_root.context.trace_id
    assert root.attributes["session.id"] == first_session
    assert _meta(root, "route") == "manager"
    assert _meta(root, "status") == "completed"
    router_span = _named(spans, "router")[0]
    assert _meta(router_span, "status") == "degraded"
    assert _meta(router_span, "degraded") is True
    assert _meta(router_span, "route") == "manager"
    assert _meta(router_span, "errorType")
    router_gens = _named(spans, "llm.router")
    assert len(router_gens) == 1
    assert _meta(router_gens[0], "status") == "error"
    assert _meta(router_gens[0], "unknownUsage") is True
    assert len(_named(spans, "llm.manager")) == 1


def test_integration_agent_as_tool_nested_tool_and_same_tool_parallel(obs_service):
    client, sid, provider, exporter = obs_service
    provider.responses = [
        '{"route":"manager"}',
        [("ask_learning", {"input": "subtask"})],
        [("list_files", {"path": "."})],
        "child conclusion",
        "integrated final",
    ]
    response = client.post("/chat", json=_chat(sid, "nested tool", False))
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "completed"
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    manager = _named(spans, "agent.manager")[0]
    ask_learning = _named(spans, "tool.ask_learning")[0]
    nested = _named(spans, "agent.learning")[0]
    inner_tool = _named(spans, "tool.list_files")[0]
    assert ask_learning.parent.span_id == manager.context.span_id
    assert nested.parent.span_id == ask_learning.context.span_id
    assert inner_tool.parent.span_id == nested.context.span_id
    learning_gens = _named(spans, "llm.learning")
    assert len(learning_gens) == 2
    assert all(g.parent.span_id == nested.context.span_id for g in learning_gens)
    assert all(_meta(g, "status") == "ok" for g in learning_gens)
    assert len(_named(spans, "llm.manager")) == 2
    assert _meta(root, "modelCalls") == result["usage"]["model_calls"] == 5
    assert _meta(root, "toolCalls") == result["usage"]["tool_calls"] == 2
    generations = [
        s
        for s in spans
        if s.attributes.get("langfuse.observation.type") == "generation"
    ]
    assert len(generations) == 5

    provider.responses = [
        '{"route":"learning"}',
        [("list_files", {"path": "."}), ("list_files", {"path": "."})],
        "parallel same tool done",
    ]
    response = client.post("/chat", json=_chat(sid, "same tool parallel", False))
    assert response.status_code == 200
    assert response.json()["usage"]["tool_calls"] == 2
    spans = _take(exporter)
    _common_tree_checks(spans)
    tools = _named(spans, "tool.list_files")
    assert len(tools) == 2
    assert len({_meta(t, "callId") for t in tools}) == 2
    assert all(_meta(t, "status") == "ok" for t in tools)
    learning_spans = _named(spans, "agent.learning")
    assert len(learning_spans) == 1
    assert all(t.parent.span_id == learning_spans[0].context.span_id for t in tools)


def test_integration_memory_auxiliary_model_no_duplicate_trace(
    obs_service, monkeypatch
):
    client, sid, provider, exporter = obs_service
    monkeypatch.setenv("POR_ENABLE_MEMORY", "true")
    provider.responses = [
        '{"route":"learning"}',
        "memory eligible answer",
        json.dumps(
            {
                "profile": "# 用户画像\n用户正在学习三角形",
                "progress": "# 学习与项目进展",
            },
            ensure_ascii=False,
        ),
    ]
    response = client.post("/chat", json=_chat(sid, "learn geometry", False))
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "completed"
    spans = _take(exporter)
    root = _common_tree_checks(spans)
    assert _meta(root, "status") == "completed"
    model_receipts = [
        r for r in result["usage"]["receipts"] if r["kind"] == "model"
    ]
    assert _meta(root, "modelCalls") == result["usage"]["model_calls"] == 2
    assert len(model_receipts) == 3
    # Root reflects complete execution including auxiliary memory; the immediate
    # HTTP payload keeps its pre-memory usage snapshot (existing business semantics).
    assert _meta(root, "totalTokens") == sum(
        r.get("total_tokens", 0) for r in model_receipts
    ) == 36
    assert result["usage"]["total_tokens"] == 24
    memory_gens = _named(spans, "llm.memory")
    assert len(memory_gens) == 1
    assert memory_gens[0].parent.span_id == root.context.span_id
    assert memory_gens[0].attributes["langfuse.observation.model.name"] == "qwen-flash"
    assert _meta(memory_gens[0], "status") == "ok"
    memory_receipts = [
        r for r in result["usage"]["receipts"] if r["component"] == "memory"
    ]
    assert len(memory_receipts) == 1
    assert memory_receipts[0]["total_tokens"] == 12
    assert _meta(root, "durationMs") >= _meta(root, "savedMs")


def test_integration_langfuse_unreachable_business_continues(obs_service):
    client, sid, provider, _exporter = obs_service
    original_client = observability._controller.client
    public_key = f"pk-{uuid4().hex}"
    secret_key = f"sk-{uuid4().hex}"
    unreachable_client = observability._build_client(
        public_key=public_key,
        secret_key=secret_key,
        base_url="http://127.0.0.1:9",
        environment="test",
        timeout=1,
        span_exporter=None,
    )
    observability._controller._client = unreachable_client
    try:
        provider.responses = ['{"route":"learning"}', "business still ok"]
        started = time.perf_counter()
        response = client.post("/chat", json=_chat(sid, "unreachable backend", False))
        elapsed = time.perf_counter() - started
        assert response.status_code == 200
        assert response.json()["status"] == "completed"
        assert response.json()["answer"] == "business still ok"
        assert response.json()["usage"]["total_tokens"] == 24
        assert elapsed < 5.0
    finally:
        observability._controller._client = unreachable_client
        asyncio.run(observability.shutdown(timeout=1.0))
        observability._controller._client = original_client
        observability._controller._enabled = original_client is not None


def test_integration_phase052_wiki_deferred_backfill_and_citation_span(
    obs_service, monkeypatch
):
    import por.harness as harness

    client, sid, provider, exporter = obs_service

    def fail_immediate(run_id, entries):
        raise RuntimeError("SECRET_PERSIST_ERROR")

    monkeypatch.setattr(harness, "write_wiki_changes", fail_immediate)
    wiki_content = (
        "---\n"
        "title: SECRET_WIKI_TITLE\n"
        "summary: secret summary\n"
        "tags: [alpha]\n"
        "---\n\n"
        "SECRET_WIKI_BODY_MARKER\n"
    )
    provider.responses = [
        '{"route":"learning"}',
        [
            (
                "write_file",
                {"path": "wiki/SECRET_WIKI_PATH.md", "content": wiki_content},
            )
        ],
        "SECRET_ANSWER_MARKER with bogus citation [KB-3f9a1c2b]",
    ]
    response = client.post(
        "/chat", json=_chat(sid, "save wiki page SECRET_USER_MARKER", False)
    )
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "completed"
    assert result["answer"].strip() == "SECRET_ANSWER_MARKER with bogus citation"
    assert result["citations"]["cited"] == []
    assert result["citations"]["invalid"] == ["kb-3f9a1c2b"]

    spans = _take(exporter)
    root = _common_tree_checks(spans)
    assert _meta(root, "status") == "completed"
    assert _meta(root, "wikiCreates") == 1
    assert _meta(root, "wikiUpdates") == 0
    assert _meta(root, "wikiReads") == 0
    assert _meta(root, "wikiFailures") == 0
    assert _meta(root, "wikiPersistFailures") == 1
    assert _meta(root, "wikiDeferredBackfills") == 1
    assert _meta(root, "wikiAutoSave") is True

    write_span = _named(spans, "tool.write_file")[0]
    assert _meta(write_span, "wikiOperation") == "create"
    assert _meta(write_span, "wikiChanged") is True
    assert _meta(write_span, "wikiVersionUpdated") is True
    assert _meta(write_span, "wikiIndexUpdated") is True
    assert _meta(write_span, "wikiPersistOk") is False
    assert _meta(write_span, "wikiDeferred") is True

    citation = _named(spans, "citation.validate")[0]
    assert citation.parent.span_id == root.context.span_id
    assert _meta(citation, "citationEvidenceCount") == 0
    assert _meta(citation, "citationCandidateCount") == 1
    assert _meta(citation, "citationValidCount") == 0
    assert _meta(citation, "citationInvalidCount") == 1
    assert _meta(citation, "citationRemovedCount") == 1
    assert _meta(citation, "noAnswer") is False
    assert _meta(citation, "status") == "ok"

    payload = json.dumps([dict(s.attributes) for s in spans], ensure_ascii=False)
    for marker in (
        "SECRET_PERSIST_ERROR",
        "SECRET_WIKI_TITLE",
        "SECRET_WIKI_BODY_MARKER",
        "SECRET_WIKI_PATH",
        "SECRET_ANSWER_MARKER",
        "SECRET_USER_MARKER",
    ):
        assert marker not in payload
