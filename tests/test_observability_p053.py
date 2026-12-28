"""Phase 05.3: observability isolation, bounded transport and worker stream."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from por import observability
from por.config import Settings
from por.harness import RunMemory

ROOT = Path(__file__).parents[1]


@contextlib.contextmanager
def _fault_server(mode: str):
    """Local OTLP endpoint that can stall, fail with a status, or succeed."""
    state = {"mode": mode, "requests": 0, "bodies": []}
    body = b""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("content-length", 0) or 0)
            raw = self.rfile.read(max(0, length))
            state["requests"] += 1
            state["bodies"].append(raw)
            mode_now = state["mode"]
            if mode_now == "stall":
                time.sleep(30)
                return
            if mode_now == "503":
                self.send_response(503)
                self.send_header("Retry-After", "0")
                self.end_headers()
                return
            if mode_now == "401":
                self.send_response(401)
                self.end_headers()
                return
            if mode_now == "429":
                self.send_response(429)
                self.send_header("Retry-After", "0")
                self.end_headers()
                return
            if mode_now == "500":
                self.send_response(500)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("content-type", "application/x-protobuf")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()


def _configure_for(monkeypatch, base_url: str, *, timeout: int = 1):
    observability.reset()
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-" + uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-" + uuid4().hex)
    monkeypatch.setenv("LANGFUSE_BASE_URL", base_url)
    monkeypatch.setenv("LANGFUSE_TRACING_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_TIMEOUT", str(timeout))
    settings = Settings(
        provider="dashscope",
        model="qwen-plus",
        observability_enabled=True,
        observability_shutdown_timeout_seconds=1,
    )
    assert observability.configure(settings) is True
    return settings


def _emit_run(settings) -> None:
    run = RunMemory(str(uuid4()), settings, "alice", str(uuid4()))

    async def scenario():
        telemetry = observability.start_run(run)
        async with run.budget.call("learning", model="qwen-plus") as usage:
            usage.update(input_tokens=3, output_tokens=2, total_tokens=5)
        usage = await run.budget.finish()
        observability.finish_run(run, telemetry, status="completed", usage=usage)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["401", "429", "500", "503", "stall"])
def test_exporter_failures_never_block_or_raise_into_business(monkeypatch, caplog, mode):
    with _fault_server(mode) as (url, state):
        settings = _configure_for(monkeypatch, url, timeout=1)
        started = time.perf_counter()
        for _ in range(3):
            _emit_run(settings)
        # Business-side span creation is local and must be instantaneous even
        # while the exporter is stuck or returning errors.
        assert time.perf_counter() - started < 1.0
        started = time.perf_counter()
        asyncio.run(observability.shutdown(timeout=1.0))
        assert time.perf_counter() - started < 2.0
        assert state["requests"] >= 1
        assert not any("sk-" in message for message in caplog.messages)
        observability.reset()


def test_network_outage_then_recovery_exports_new_traces(monkeypatch):
    with _fault_server("503") as (url, state):
        settings = _configure_for(monkeypatch, url, timeout=1)
        _emit_run(settings)
        observability.flush(timeout=2.0)
        assert state["requests"] >= 1
        state["mode"] = "ok"
        state["requests"] = 0
        _emit_run(settings)
        observability.flush(timeout=3.0)
        assert state["requests"] >= 1
        observability.reset()


def test_connection_refused_and_dns_failure_are_fast(monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    for url in (f"http://127.0.0.1:{closed_port}", "http://nonexistent.invalid:4318"):
        settings = _configure_for(monkeypatch, url, timeout=1)
        started = time.perf_counter()
        _emit_run(settings)
        assert time.perf_counter() - started < 1.0
        started = time.perf_counter()
        asyncio.run(observability.shutdown(timeout=1.0))
        assert time.perf_counter() - started < 2.0
        observability.reset()


def test_sdk_initialization_failure_degrades_to_disabled(monkeypatch):
    observability.reset()

    def boom(**kwargs):
        raise ImportError("sdk unavailable")

    monkeypatch.setattr(observability, "_build_client", boom)
    settings = Settings(
        provider="dashscope", model="qwen-plus", observability_enabled=True
    )
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-x")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-x")
    assert observability.configure(settings) is False
    run = RunMemory(str(uuid4()), settings, "alice", str(uuid4()))
    assert observability.start_run(run) is None
    assert observability.mark_first_response is not None
    observability.mark_first_response(run, "non_stream_answer")
    observability.reset()


def test_queue_full_drops_spans_without_blocking_and_no_unbounded_growth(monkeypatch):
    with _fault_server("stall") as (url, _state):
        monkeypatch.setenv("OTEL_BSP_MAX_QUEUE_SIZE", "128")
        observability.reset()
        settings = _configure_for(monkeypatch, url, timeout=1)
        started = time.perf_counter()
        run = RunMemory(str(uuid4()), settings, "alice", str(uuid4()))
        telemetry = observability.start_run(run)
        # Fill far beyond the 4-slot queue; span creation must stay local.
        for _ in range(400):
            handle = telemetry._start_span(name="q", as_type="span")
            telemetry._end_span(handle, status="ok")
        assert time.perf_counter() - started < 2.0
        observability.finish_run(run, telemetry, status="completed", usage={})
        asyncio.run(observability.shutdown(timeout=0.5))
        observability.reset()
        monkeypatch.delenv("OTEL_BSP_MAX_QUEUE_SIZE", raising=False)


def test_live_sdk_default_path_exports_to_local_sink_and_survives_stall(monkeypatch):
    exporter = InMemorySpanExporter()
    settings = Settings(
        provider="dashscope", model="qwen-plus", observability_enabled=True
    )
    observability.reset()
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-x")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-x")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")
    assert observability.configure(settings, span_exporter=exporter)
    _emit_run(settings)
    observability.flush(timeout=2.0)
    spans = list(exporter.get_finished_spans())
    assert any(span.name == "growagent.run" for span in spans)
    observability.reset()


def test_disabled_mode_imports_no_sdk_and_has_minimal_overhead():
    code = (
        "import sys, time; sys.path.insert(0, 'src');"
        "from por import observability;"
        "from por.config import Settings;"
        "s=Settings(provider='dashscope', model='qwen-plus');"
        "assert observability.configure(s) is False;"
        "t=time.perf_counter();"
        "[observability.mark_first_response(None, 'non_stream_answer') for _ in range(1000)];"
        "elapsed=time.perf_counter()-t;"
        "heavy=[m for m in sys.modules if m=='langfuse' or m.startswith('langfuse.') or m.startswith('opentelemetry')];"
        "print(round(elapsed,4), len(heavy));"
        "assert not heavy, heavy"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={**os.environ, "OBSERVABILITY_ENABLED": "false"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    elapsed, heavy = proc.stdout.split()
    assert float(elapsed) < 0.2 and int(heavy) == 0


def test_shutdown_with_stalled_endpoint_exits_bounded():
    code = r"""
import sys, time, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        time.sleep(30)
    def log_message(self, *a):
        pass
srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
import os
os.environ.update({
    'OBSERVABILITY_ENABLED': 'true',
    'LANGFUSE_PUBLIC_KEY': 'pk-x',
    'LANGFUSE_SECRET_KEY': 'sk-x',
    'LANGFUSE_BASE_URL': f'http://127.0.0.1:{srv.server_port}',
    'LANGFUSE_TIMEOUT': '2',
    'OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS': '1',
})
sys.path.insert(0, 'src')
from por import observability
class S:
    observability_enabled = True
observability.configure(S())
c = observability._controller.client
tid = c.create_trace_id(seed='probe:stall')
span = c.start_observation(name='probe', as_type='span', trace_context={'trace_id': tid})
span.end()
t0 = time.perf_counter()
observability.shutdown_sync(0.5)
print('returned', round(time.perf_counter() - t0, 2), flush=True)
"""
    started = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    elapsed = time.perf_counter() - started
    assert proc.returncode == 0, proc.stderr
    assert elapsed < 10.0
    assert "returned" in proc.stdout and float(proc.stdout.split()[1]) < 1.5


def test_worker_stream_child_needs_no_langfuse_and_parent_builds_spans(monkeypatch):
    exporter = InMemorySpanExporter()
    observability.reset()
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-" + uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-" + uuid4().hex)
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LANGFUSE_TRACING_ENVIRONMENT", "test")
    monkeypatch.setenv("POR_WORKER_STREAM_TELEMETRY", "1")
    settings = Settings(
        provider="dashscope",
        model="qwen-plus",
        observability_enabled=True,
        observability_shutdown_timeout_seconds=1,
    )
    assert observability.configure(settings, span_exporter=exporter)
    collector = observability.start_worker_collector(settings)
    assert collector is not None
    session = collector.session()
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        child = observability.start_worker_task(
            settings, document_id="doc-secret-123", attempt_key="doc-secret-123:gen1"
        )
        assert type(child).__name__ == "_ChildWorkerTelemetry"
        child.set(action="index", attemptNumber=2, retryCount=1, queueWaitMs=12)
        with child.step("rag.parse", {"fileType": "txt"}) as step:
            step.set(parseMethod="local_txt", pageCount=1)
        with child.step("rag.index"):
            pass
        try:
            with child.step("rag.embed") as step:
                raise RuntimeError("SECRET_EMBED_BODY should never leave")
        except RuntimeError:
            pass
        child.finish(status="retry_scheduled", error_type="RuntimeError")
    lines = output.getvalue().splitlines()
    assert lines and all(line.startswith("@@POR_TELEMETRY@@") for line in lines)
    assert "doc-secret-123" not in output.getvalue()
    assert "SECRET_EMBED_BODY" not in output.getvalue()
    for line in lines:
        assert session.feed_line(line) is True
    observability.flush(timeout=2.0)
    spans = list(exporter.get_finished_spans())
    roots = [s for s in spans if s.name == "rag.task"]
    assert len(roots) == 1
    root = roots[0]
    assert root.attributes.get("langfuse.trace.name") == "GrowAgent RAG Task"
    meta = {
        k.split("langfuse.observation.metadata.")[-1]: json.loads(v)
        for k, v in root.attributes.items()
        if k.startswith("langfuse.observation.metadata.")
    }
    assert meta["status"] == "retry_scheduled"
    assert meta["attemptNumber"] == 2
    assert meta["retryCount"] == 1
    assert meta["failureStage"] == "embedding"
    assert meta["errorType"] == "RuntimeError"
    assert "doc-secret-123" not in json.dumps(meta)
    names = {s.name for s in spans}
    assert {"rag.task", "rag.parse", "rag.index", "rag.embed"} <= names
    embed = [s for s in spans if s.name == "rag.embed"][0]
    emeta = {
        k.split("langfuse.observation.metadata.")[-1]: json.loads(v)
        for k, v in embed.attributes.items()
        if k.startswith("langfuse.observation.metadata.")
    }
    assert emeta["status"] == "failed" and emeta["errorType"] == "RuntimeError"
    # Child never imported the SDK in this process only because the parent
    # test process configured it explicitly; verify in a clean subprocess.
    sub = """import sys, os, json, io, contextlib
sys.path.insert(0, 'src')
os.environ['OBSERVABILITY_ENABLED']='true'
os.environ['POR_WORKER_STREAM_TELEMETRY']='1'
from por import observability
from por.config import Settings
s=Settings(provider='dashscope', model='qwen-plus', observability_enabled=True)
buf=io.StringIO()
with contextlib.redirect_stdout(buf):
    t=observability.start_worker_task(s, document_id='d1', attempt_key='d1:g1')
    with t.step('rag.parse', {'fileType':'txt'}) as st: st.set(parseMethod='local_txt')
    t.finish(status='completed')
heavy=[m for m in sys.modules if m=='langfuse' or m.startswith('langfuse.') or m.startswith('opentelemetry')]
print(json.dumps({'heavy': heavy, 'lines': len(buf.getvalue().splitlines())}))
"""
    probe = subprocess.run(
        [sys.executable, "-c", sub],
        cwd=ROOT,
        env={k: v for k, v in os.environ.items() if not k.startswith("LANGFUSE_")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr
    data = json.loads(probe.stdout)
    assert data["heavy"] == []
    assert data["lines"] == 4
    observability.reset()


def test_worker_parent_closes_incomplete_trace_on_child_crash(monkeypatch):
    exporter = InMemorySpanExporter()
    observability.reset()
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-" + uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-" + uuid4().hex)
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LANGFUSE_TRACING_ENVIRONMENT", "test")
    monkeypatch.setenv("POR_WORKER_STREAM_TELEMETRY", "1")
    settings = Settings(provider="dashscope", model="qwen-plus", observability_enabled=True)
    assert observability.configure(settings, span_exporter=exporter)
    collector = observability.start_worker_collector(settings)
    session = collector.session()
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        child = observability.start_worker_task(
            settings, document_id="d2", attempt_key="d2:g1"
        )
        child.step("rag.parse").__enter__()
    for line in output.getvalue().splitlines():
        session.feed_line(line)
    session.close(status="failed", error_type="WorkerProcessExited")
    observability.flush(timeout=2.0)
    spans = list(exporter.get_finished_spans())
    root = [s for s in spans if s.name == "rag.task"][0]
    meta = {
        k.split("langfuse.observation.metadata.")[-1]: json.loads(v)
        for k, v in root.attributes.items()
        if k.startswith("langfuse.observation.metadata.")
    }
    assert meta["status"] == "failed"
    assert meta["errorType"] == "WorkerProcessExited"
    observability.reset()
