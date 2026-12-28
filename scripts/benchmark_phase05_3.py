"""Phase 05.3 controlled API benchmark (OFF / Phase 05.2 / Phase 05.3).

Three independent uvicorn workers run the same deterministic business workload:
router -> learning calls search_knowledge -> learning calls write_file -> final
answer, followed by Memory maintenance.  Model responses are fixed mock HTTP
responses; RAG embedding/index are deterministic local fakes with fixed delays.
Group A disables observability, group B runs the Phase 05.2 implementation
commit from an independent worktree, group C runs the Phase 05.3 code; B/C
export to a local OTLP HTTP receiver so network latency is excluded from the
marginal-overhead comparison.  Requires a loopback PostgreSQL test server.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
MODEL_DELAY_MS = 12
RAG_EMBED_MS = 4
RAG_SEARCH_MS = 6
BASELINE_COMMIT = "9a0ee722c37e92290a5fc7e6302137b0c8eddf0d"


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def otlp_sink():
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
        ExportTraceServiceResponse,
    )

    body = ExportTraceServiceResponse().SerializeToString()
    lock = threading.Lock()
    stats = {"requests": 0, "bytes": 0, "spans": 0, "failed": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            import gzip

            length = int(self.headers.get("content-length", 0))
            raw = self.rfile.read(max(0, length))
            payload = raw
            if (self.headers.get("content-encoding") or "").lower() == "gzip":
                try:
                    payload = gzip.decompress(raw)
                except Exception:
                    payload = raw
            spans = 0
            try:
                req = ExportTraceServiceRequest()
                req.ParseFromString(payload)
                for rs in req.resource_spans:
                    for ss in rs.scope_spans:
                        spans += len(ss.spans)
            except Exception:
                with lock:
                    stats["failed"] += 1
            with lock:
                stats["requests"] += 1
                stats["bytes"] += length
                stats["spans"] += spans
            self.send_response(200)
            self.send_header("content-type", "application/x-protobuf")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", stats, lock


def process_memory_mb(pid: int) -> tuple[float | None, float | None]:
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [
                wintypes.DWORD,
                wintypes.BOOL,
                wintypes.DWORD,
            ]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None, None
            try:
                counters = Counters()
                counters.cb = ctypes.sizeof(Counters)
                get_mem = ctypes.windll.psapi.GetProcessMemoryInfo
                get_mem.argtypes = [
                    wintypes.HANDLE,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                ]
                if not get_mem(handle, ctypes.byref(counters), counters.cb):
                    return None, None
                return (
                    round(counters.WorkingSetSize / (1024 * 1024), 2),
                    round(counters.PeakWorkingSetSize / (1024 * 1024), 2),
                )
            finally:
                kernel32.CloseHandle(handle)
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        values = {}
        for line in status.splitlines():
            if line.startswith("VmRSS:") or line.startswith("VmHWM:"):
                values[line.split(":", 1)[0]] = float(line.split()[1]) / 1024
        return values.get("VmRSS"), values.get("VmHWM")
    except Exception:
        return None, None


def process_cpu_seconds(pid: int) -> float | None:
    """Process CPU time (user+kernel) for the uvicorn worker, cross-platform."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [
                wintypes.DWORD,
                wintypes.BOOL,
                wintypes.DWORD,
            ]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x0400, False, pid)  # PROCESS_QUERY_INFORMATION
            if not handle:
                return None
            try:
                creation = wintypes.FILETIME()
                exit_t = wintypes.FILETIME()
                kernel = wintypes.FILETIME()
                user = wintypes.FILETIME()
                if not kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_t),
                    ctypes.byref(kernel),
                    ctypes.byref(user),
                ):
                    return None

                def ft(value: wintypes.FILETIME) -> int:
                    return (value.dwHighDateTime << 32) | value.dwLowDateTime

                return (ft(kernel) + ft(user)) / 10_000_000
            finally:
                kernel32.CloseHandle(handle)
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()
        ticks = int(fields[13]) + int(fields[14])
        return ticks / os.sysconf("SC_CLK_TCK")
    except Exception:
        return None


def percentile(values: list[float], p: float) -> float:
    if len(values) == 1:
        return round(values[0], 3)
    return round(
        statistics.quantiles(values, n=100, method="inclusive")[p - 1], 3
    )


# ---------------------------------------------------------------------------
# Worker process entrypoint (runs from the source tree selected by __file__)
# ---------------------------------------------------------------------------


def _mock_provider():
    import httpx
    from openai import AsyncOpenAI

    state = {"counter": 0}

    async def respond(request):
        body = json.loads(request.content)
        state["counter"] += 1
        model = body.get("model", "mock-model")
        tools = body.get("tools") or []
        messages = body.get("messages") or []
        is_memory = body.get("max_tokens") == 8000 and not tools
        is_summary = body.get("max_tokens") == 800 and not tools
        if is_memory:
            content = json.dumps(
                {"profile": "# 用户画像\n基准固定画像", "progress": "# 进展\n基准固定进展"},
                ensure_ascii=False,
            )
            calls = None
            finish = "stop"
        elif is_summary:
            content = "基准固定摘要"
            calls = None
            finish = "stop"
        elif not tools:
            content = '{"route":"learning"}'
            calls = None
            finish = "stop"
        else:
            prior_calls = sum(
                1
                for m in messages
                if m.get("role") == "assistant" and m.get("tool_calls")
            )
            if prior_calls == 0:
                calls = [("search_knowledge", {"query": "基准固定问题", "limit": 5})]
                content = None
                finish = "tool_calls"
            elif prior_calls == 1:
                calls = [("write_file", {
                    "path": "wiki/bench_note.md",
                    "content": (
                        "---\n"
                        "title: 基准固定笔记\n"
                        "summary: 基准固定摘要\n"
                        "tags: [bench]\n"
                        "---\n\n"
                        "基准固定知识整理内容，无指标数值。\n"
                    ),
                })]
                content = None
                finish = "tool_calls"
            else:
                calls = None
                content = "fixed answer"
                finish = "stop"
        await asyncio.sleep(MODEL_DELAY_MS / 1000)
        meta = {
            "id": f"bench52_{state['counter']}",
            "model": model,
            "created": 1700000000,
        }
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
        msg = {"role": "assistant", "content": content}
        if calls is not None:
            msg["tool_calls"] = [
                {
                    "id": f"call_bench52_{state['counter']}_{i}",
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                }
                for i, (name, args) in enumerate(calls)
            ]
        is_stream = bool(body.get("stream"))
        if not is_stream:
            return httpx.Response(
                200,
                json={
                    **meta,
                    "object": "chat.completion",
                    "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
                    "usage": usage,
                },
            )
        for i, call in enumerate(msg.get("tool_calls") or []):
            call["index"] = i
        chunks = [
            {"choices": [{"index": 0, "finish_reason": None, "delta": msg}]},
            {"choices": [{"index": 0, "finish_reason": finish, "delta": {}}]},
            {"choices": [], "usage": usage},
        ]
        stream = "".join(
            "data: "
            + json.dumps(
                {**meta, "object": "chat.completion.chunk", **chunk},
                ensure_ascii=False,
            )
            + "\n\n"
            for chunk in chunks
        ) + "data: [DONE]\n\n"
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, text=stream
        )

    def client(settings):
        return AsyncOpenAI(
            api_key="fixture",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )

    return client


def _install_rag_fakes():
    import numpy as np

    import por.rag.service as service

    class FakeEmbedder:
        def encode_query(self, query):
            time.sleep(RAG_EMBED_MS / 1000)
            return np.zeros(1024, dtype=np.float32)

    class FakeIndex:
        def ensure_collection(self, create=True):
            return self

        def search(self, user_id, query_vector, query, **kwargs):
            time.sleep(RAG_SEARCH_MS / 1000)
            return {
                "results": [{"chunk_id": "chunk0", "document_id": "doc", "score": 0.9}],
                "candidate_count": 20,
                "search_ms": float(RAG_SEARCH_MS),
            }

    captured = {"user": ""}

    def documents_factory(settings, library=None):
        class LiveDocs:
            def ready_documents(self, user_id, ids):
                captured["user"] = user_id
                return {
                    "doc": {
                        "document_id": "doc",
                        "title": "基准资料",
                        "file_type": "txt",
                    }
                }

            def chunk_rows(self, ids):
                return {
                    "chunk0": {
                        "chunk_id": "chunk0",
                        "document_id": "doc",
                        "user_id": captured["user"],
                        "chunk_index": 0,
                        "text": "基准检索片段内容 " * 40,
                        "locator": {"page": 1},
                        "token_count": 40,
                    }
                }

        return LiveDocs()

    service._documents = documents_factory
    service.embedder = lambda settings: FakeEmbedder()
    service.index = lambda settings: FakeIndex()
    original = service.search_documents

    def logged(settings, user_id, query, **kwargs):
        started = time.perf_counter()
        try:
            return original(settings, user_id, query, **kwargs)
        finally:
            path = os.environ.get("BENCH_RAG_LOG")
            if path:
                line = json.dumps(
                    {"ms": round((time.perf_counter() - started) * 1000, 3)}
                )
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")

    service.search_documents = logged


def run_worker(port: int) -> None:
    pid_file = os.environ.get("BENCH_PID_FILE")
    if pid_file:
        Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")
    sys.path.insert(0, str(ROOT / "src"))
    _install_rag_fakes()
    import por.models as models

    models.model_client = _mock_provider()
    import uvicorn

    from por.api import app

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        timeout_graceful_shutdown=10,
    )
    asyncio.run(uvicorn.Server(config).serve())


# ---------------------------------------------------------------------------
# Measurement driver
# ---------------------------------------------------------------------------


def ensure_baseline(commit: str) -> Path:
    worktree = ROOT / ".tmp" / f"wt_{commit[:8]}"
    if not (worktree / "src" / "por").is_dir():
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(worktree), commit],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
    target = worktree / "scripts" / Path(__file__).name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(Path(__file__), target)
    return worktree


def launch_worker(
    group: str,
    source_root: Path,
    *,
    db_url: str,
    tokens: dict[str, str],
    workspace: Path,
    sink_url: str | None,
    rag_log: Path,
    pid_file: Path,
    extra_env: dict[str, str] | None = None,
    langfuse_timeout: int = 5,
) -> tuple[subprocess.Popen, str, float, int]:
    port = free_port()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("LANGFUSE_")
        and not key.startswith("OBSERVABILITY_")
        and key not in {"POR_API_TOKENS", "POR_DATABASE_URL", "POR_WORKSPACE_DIR"}
    }
    env.update(
        {
            "PYTHONPATH": str(source_root / "src"),
            "POR_DATABASE_URL": db_url,
            "POR_API_TOKENS": json.dumps(tokens),
            "POR_WORKSPACE_DIR": str(workspace),
            "POR_PROVIDER": "dashscope",
            "POR_MODEL": "bench-model",
            "POR_ROUTER_MODEL": "bench-router",
            "POR_SUMMARY_MODEL": "bench-summary",
            "POR_MEMORY_MODEL": "bench-memory",
            "POR_ENABLE_MEMORY": "true",
            "POR_ENABLE_RAG": "true",
            "POR_RAG_MODE": "local",
            "POR_ENABLE_TAVILY": "false",
            "POR_WIKI_AUTO_SAVE": "true",
            "POR_RECENT_TURNS": "4",
            "POR_SUMMARY_THRESHOLD_CHARS": "12000",
            "POR_EVIDENCE_PREVIEW_CHARS": "64",
            "POR_DB_POOL_SIZE": "2",
            "POR_DB_MAX_OVERFLOW": "3",
            "OPENAI_AGENTS_DISABLE_TRACING": "1",
            "BENCH_RAG_LOG": str(rag_log),
            "BENCH_PID_FILE": str(pid_file),
            "OBSERVABILITY_ENABLED": "false" if group == "A_off" else "true",
        }
    )
    if group != "A_off":
        env.update(
            {
                "LANGFUSE_PUBLIC_KEY": "pk-bench-local",
                "LANGFUSE_SECRET_KEY": "sk-bench-local",
                "LANGFUSE_BASE_URL": sink_url or "http://127.0.0.1:9",
                "LANGFUSE_TRACING_ENVIRONMENT": "phase05-3-bench",
                "LANGFUSE_TIMEOUT": str(langfuse_timeout),
            }
        )
    if extra_env:
        env.update(extra_env)
    started = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, str(source_root / "scripts" / Path(__file__).name), "--worker", str(port)],
        cwd=source_root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    import httpx

    deadline = time.perf_counter() + 45
    while time.perf_counter() < deadline:
        try:
            if httpx.get(base + "/health", timeout=1).status_code == 200:
                actual_pid = proc.pid
                try:
                    if pid_file.exists():
                        actual_pid = int(pid_file.read_text(encoding="utf-8").strip())
                except Exception:
                    actual_pid = proc.pid
                return (
                    proc,
                    base,
                    round((time.perf_counter() - started) * 1000, 3),
                    actual_pid,
                )
        except httpx.HTTPError:
            pass
        if proc.poll() is not None:
            raise RuntimeError(f"worker {group} exited early code={proc.returncode}")
        time.sleep(0.1)
    proc.kill()
    raise RuntimeError(f"worker {group} did not become healthy")


def sample_run(client, base_url: str, token: str) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    session = client.post(f"{base_url}/sessions", headers=headers, json={})
    assert session.status_code in (200, 201), session.text
    sid = session.json()["session_id"]
    body = {
        "session_id": sid,
        "request_id": str(uuid4()),
        "message": "固定基准业务请求",
        "stream": True,
    }
    start = time.perf_counter()
    first_ms = None
    answer = ""
    done = None
    current = None
    with client.stream("POST", f"{base_url}/chat", json=body, headers=headers) as resp:
        if resp.status_code != 200:
            raise AssertionError(f"chat failed {resp.status_code} {resp.read()[:300]!r}")
        for line in resp.iter_lines():
            if not line:
                continue
            if line.startswith("event:"):
                current = line[6:].strip()
            elif line.startswith("data:"):
                payload = json.loads(line[5:].strip())
                if current == "delta":
                    text = payload.get("text", "")
                    if first_ms is None and text.strip():
                        first_ms = (time.perf_counter() - start) * 1000
                    answer += text
                elif current == "reset":
                    answer = ""
                elif current == "done":
                    done = payload
                elif current == "error":
                    raise AssertionError(f"stream error {payload}")
    total_ms = (time.perf_counter() - start) * 1000
    assert done is not None, "missing done frame"
    assert answer == done["answer"] == "fixed answer", (answer, done.get("answer"))
    usage = done["usage"]
    assert usage["model_calls"] == 4, usage
    assert usage["tool_calls"] == 2, usage
    assert usage["search_calls"] == 1, usage
    assert usage["total_tokens"] == 48, usage
    assert usage["unknown_model_usage"] == 0, usage
    return {
        "run_ms": total_ms,
        "first_response_ms": first_ms,
        "model_calls": usage["model_calls"],
        "tool_calls": usage["tool_calls"],
        "search_calls": usage["search_calls"],
        "total_tokens": usage["total_tokens"],
    }


def summarize_samples(samples: list[dict]) -> dict:
    run_ms = [s["run_ms"] for s in samples]
    first = [s["first_response_ms"] for s in samples if s["first_response_ms"] is not None]
    return {
        "count": len(samples),
        "run_p50_ms": percentile(run_ms, 50),
        "run_p95_ms": percentile(run_ms, 95),
        "first_response_p50_ms": percentile(first, 50) if first else None,
        "first_response_p95_ms": percentile(first, 95) if first else None,
        "model_calls_set": sorted({s["model_calls"] for s in samples}),
        "tool_calls_set": sorted({s["tool_calls"] for s in samples}),
        "search_calls_set": sorted({s["search_calls"] for s in samples}),
        "total_tokens_set": sorted({s["total_tokens"] for s in samples}),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", type=int)
    parser.add_argument("--database-url")
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--baseline-commit", default=BASELINE_COMMIT)
    parser.add_argument(
        "--output", default="experiments/phase05_3_observability/api_benchmark.json"
    )
    args = parser.parse_args()
    if args.worker:
        run_worker(args.worker)
        return 0
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    db_url_str = args.database_url or os.environ.get("POR_DATABASE_URL", "")
    if not db_url_str:
        raise SystemExit("Provide --database-url (loopback test PostgreSQL)")
    base_db_url = make_url(db_url_str)
    if (base_db_url.host or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Refusing non-loopback database URL")
    iterations = max(30, args.iterations)
    warmup = max(5, args.warmup)
    total_seq = (warmup + iterations + 2) * 3
    tokens = {
        f"bench-{index}": f"bench-token-{index}-{uuid4().hex[:8]}"
        for index in range(total_seq)
    }
    user_seq = {key: 0 for key in ("A_off", "B_base", "C_new")}
    groups = ["A_off", "B_base", "C_new"]

    baseline_root = ensure_baseline(args.baseline_commit)
    db_name = "grow_bench53_" + uuid4().hex[:10]
    admin = create_engine(base_db_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    db_url = base_db_url.set(database=db_name).render_as_string(hide_password=False)
    base_tmp = ROOT / ".tmp" / f"bench53_{uuid4().hex[:8]}"
    base_tmp.mkdir(parents=True, exist_ok=True)
    sinks: dict[str, tuple] = {}
    for group in ("B_base", "C_new"):
        server, url, stats, lock = otlp_sink()
        sinks[group] = (server, url, stats, lock)

    def snapshot(group):
        server, _url, stats, lock = sinks[group]
        with lock:
            return dict(stats)

    roots = {"A_off": ROOT, "B_base": baseline_root, "C_new": ROOT}
    procs: dict[str, subprocess.Popen] = {}
    base_urls: dict[str, str] = {}
    startup_ms: dict[str, float] = {}
    worker_pids: dict[str, int] = {}
    rag_logs: dict[str, Path] = {}
    result: dict = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "baseline_commit": baseline_subprocess_head(baseline_root),
        "iterations": iterations,
        "warmup": warmup,
        "workload": {
            "model_delay_ms": MODEL_DELAY_MS,
            "rag_embed_ms": RAG_EMBED_MS,
            "rag_search_ms": RAG_SEARCH_MS,
            "expected_per_run": {
                "model_calls": 4,
                "tool_calls": 2,
                "search_calls": 1,
                "http_usage_total_tokens": 48,
            },
        },
        "groups": {},
    }
    try:
        for group in groups:
            workspace = base_tmp / group
            workspace.mkdir(parents=True, exist_ok=True)
            rag_log = base_tmp / f"{group}_rag.jsonl"
            rag_logs[group] = rag_log
            pid_file = base_tmp / f"{group}.pid"
            proc, base, startup, actual_pid = launch_worker(
                group,
                roots[group],
                db_url=db_url,
                tokens=tokens,
                workspace=workspace,
                sink_url=sinks[group][1] if group in sinks else None,
                rag_log=rag_log,
                pid_file=pid_file,
            )
            procs[group] = proc
            base_urls[group] = base
            startup_ms[group] = startup
            worker_pids[group] = actual_pid

        peaks = {group: 0.0 for group in groups}
        stop_monitor = threading.Event()

        def monitor():
            while not stop_monitor.is_set():
                for group in groups:
                    rss, _ = process_memory_mb(worker_pids[group])
                    if rss is not None:
                        peaks[group] = max(peaks[group], rss)
                time.sleep(0.03)

        import httpx

        samples: dict[str, list[dict]] = {group: [] for group in groups}
        with httpx.Client(timeout=120) as client:
            # Warm-up in identical rotated order.
            for round_index in range(warmup):
                order = groups[round_index % 3 :] + groups[: round_index % 3]
                for group in order:
                    index = user_seq[group]
                    user_seq[group] += 1
                    sample_run(
                        client,
                        base_urls[group],
                        tokens[f"bench-{index}"],
                    )
            time.sleep(6.5)
            idle_rss = {}
            for group in groups:
                rss, _ = process_memory_mb(worker_pids[group])
                idle_rss[group] = rss
            mon_thread = threading.Thread(target=monitor, daemon=True)
            mon_thread.start()
            before = {g: snapshot(g) for g in sinks}
            cpu_before = {g: process_cpu_seconds(worker_pids[g]) for g in groups}
            for log in rag_logs.values():
                if log.exists():
                    log.write_text("", encoding="utf-8")
            failures: dict[str, list[str]] = {g: [] for g in groups}
            # Measured rounds with balanced Latin-square rotation.
            for round_index in range(iterations):
                order = groups[round_index % 3 :] + groups[: round_index % 3]
                for group in order:
                    index = user_seq[group]
                    user_seq[group] += 1
                    try:
                        samples[group].append(
                            sample_run(client, base_urls[group], tokens[f"bench-{index}"])
                        )
                    except Exception as exc:
                        failures[group].append(type(exc).__name__)
            cpu_after = {g: process_cpu_seconds(worker_pids[g]) for g in groups}
            time.sleep(7.0)
            stop_monitor.set()
            mon_thread.join(timeout=2)
            after = {g: snapshot(g) for g in sinks}
            end_rss = {}
            for group in groups:
                rss, _ = process_memory_mb(worker_pids[group])
                end_rss[group] = rss

            delta_spans = {
                g: (after[g]["spans"] - before[g]["spans"]) for g in sinks
            }
            delta_bytes = {
                g: (after[g]["bytes"] - before[g]["bytes"]) for g in sinks
            }
            for group in groups:
                rag_values = []
                if rag_logs[group].exists():
                    for line in rag_logs[group].read_text(
                        encoding="utf-8"
                    ).splitlines():
                        if line.strip():
                            rag_values.append(json.loads(line)["ms"])
                summary = summarize_samples(samples[group])
                summary.update(
                    {
                        "startup_ms": startup_ms[group],
                        "idle_rss_mib": idle_rss.get(group),
                        "peak_rss_mib": round(peaks[group], 2),
                        "end_rss_mib": end_rss.get(group),
                        "rag_samples": len(rag_values),
                        "rag_p50_ms": percentile(rag_values, 50) if rag_values else None,
                        "rag_p95_ms": percentile(rag_values, 95) if rag_values else None,
                        "observations_per_run": (
                            round(delta_spans[group] / iterations, 2)
                            if group in delta_spans
                            else 0
                        ),
                        "upload_bytes_per_run": (
                            round(delta_bytes[group] / iterations, 2)
                            if group in delta_bytes
                            else 0
                        ),
                        "success_rate": round(
                            len(samples[group]) / max(1, iterations), 3
                        ),
                        "failure_types": failures[group][:10],
                        "cpu_ms_total": (
                            round(
                                (cpu_after[group] - cpu_before[group]) * 1000, 2
                            )
                            if cpu_before.get(group) is not None
                            and cpu_after.get(group) is not None
                            else None
                        ),
                        "cpu_ms_per_run": (
                            round(
                                (cpu_after[group] - cpu_before[group])
                                * 1000
                                / max(1, len(samples[group])),
                                2,
                            )
                            if cpu_before.get(group) is not None
                            and cpu_after.get(group) is not None
                            and samples[group]
                            else None
                        ),
                    }
                )
                result["groups"][group] = summary
            result["otlp_sink_measured_delta"] = {
                group: {
                    "requests": after[group]["requests"] - before[group]["requests"],
                    "bytes": delta_bytes[group],
                    "spans": delta_spans[group],
                    "failed": after[group]["failed"] - before[group]["failed"],
                }
                for group in sinks
            }
            off_run_p50 = result["groups"]["A_off"]["run_p50_ms"]
            off_first_p50 = result["groups"]["A_off"]["first_response_p50_ms"]
            off_run_p95 = result["groups"]["A_off"]["run_p95_ms"]
            for group in ("B_base", "C_new"):
                summary = result["groups"][group]
                summary["run_p50_vs_off_pct"] = round(
                    (summary["run_p50_ms"] - off_run_p50) / off_run_p50 * 100, 3
                )
                summary["run_p95_vs_off_pct"] = round(
                    (summary["run_p95_ms"] - off_run_p95) / off_run_p95 * 100, 3
                )
                if off_first_p50:
                    summary["first_response_p50_vs_off_pct"] = round(
                        (summary["first_response_p50_ms"] - off_first_p50)
                        / off_first_p50
                        * 100,
                        3,
                    )
            result["all_success"] = all(
                result["groups"][g]["success_rate"] == 1.0 for g in groups
            )
            result["all_counters_consistent"] = all(
                result["groups"][group]["model_calls_set"]
                == result["groups"][group]["tool_calls_set"]
                == []
                or (
                    result["groups"][group]["model_calls_set"] == [4]
                    and result["groups"][group]["tool_calls_set"] == [2]
                    and result["groups"][group]["search_calls_set"] == [1]
                    and result["groups"][group]["total_tokens_set"] == [48]
                )
                for group in groups
            )
    finally:
        for proc in procs.values():
            try:
                proc.send_signal(signal.SIGINT)
            except Exception:
                pass
        for proc in procs.values():
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
        for server, _url, _stats, _lock in sinks.values():
            try:
                server.shutdown()
            except Exception:
                pass
        try:
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
            admin.dispose()
        except Exception:
            pass
        shutil.rmtree(base_tmp, ignore_errors=True)

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def baseline_subprocess_head(baseline_root: Path) -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=baseline_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except Exception:
        return BASELINE_COMMIT


if __name__ == "__main__":
    raise SystemExit(main())
