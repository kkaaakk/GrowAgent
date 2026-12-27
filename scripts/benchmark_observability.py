"""Reproducible controlled benchmark for Phase 05.1 observability.

Runs two long-lived uvicorn workers (observability OFF and ON) with an identical
deterministic mock model provider and a local OTLP HTTP receiver for ON. Requests
alternate OFF/ON after per-worker warm-up. An optional third worker points
Langfuse at an unreachable local endpoint to verify fail-open behaviour.

Example (requires PostgreSQL):
    python scripts/benchmark_observability.py \
      --database-url "postgresql+psycopg://postgres:pass@127.0.0.1:55432/postgres" \
      --iterations 32 --warmup 5 \
      --output experiments/phase05_1_observability/benchmark.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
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
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402
from openai import AsyncOpenAI  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

MODEL_DELAY_MS = 20


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def otlp_sink():
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceResponse,
    )

    body = ExportTraceServiceResponse().SerializeToString()
    stats = {"requests": 0, "bytes": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("content-length", 0))
            self.rfile.read(max(0, length))
            stats["requests"] += 1
            stats["bytes"] += length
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
    return server, f"http://127.0.0.1:{server.server_port}", stats


def worker_provider():
    import por.models as models

    counter = {"requests": 0}

    async def respond(request):
        body = json.loads(request.content)
        counter["requests"] += 1
        tools = body.get("tools") or []
        messages = body.get("messages") or []
        if not tools:
            msg = {"role": "assistant", "content": '{"route":"learning"}'}
            finish = "stop"
            calls = None
        elif any(item.get("role") == "tool" for item in messages):
            msg = {"role": "assistant", "content": "fixed answer"}
            finish = "stop"
            calls = None
        else:
            calls = [
                (
                    "list_files",
                    {"path": ".", "recursive": False},
                )
            ]
            msg = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_bench_{counter['requests']}_{i}",
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(args),
                        },
                    }
                    for i, (name, args) in enumerate(calls)
                ],
            }
            finish = "tool_calls"
        await asyncio.sleep(MODEL_DELAY_MS / 1000)
        meta = {
            "id": f"bench_{counter['requests']}",
            "model": body["model"],
            "created": 100,
        }
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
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

    def client(settings):
        return AsyncOpenAI(
            api_key="fixture",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )

    models.model_client = client


def run_worker(port: int) -> None:
    pid_file = os.environ.get("BENCH_PID_FILE")
    if pid_file:
        Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")
    import uvicorn

    from por.api import app

    logging.getLogger("uvicorn.error").setLevel(logging.WARNING)
    worker_provider()
    config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=port,
        log_level="warning",
        access_log=False,
        timeout_graceful_shutdown=10,
    )
    server = uvicorn.Server(config)
    asyncio.run(server.serve())


def process_memory_mb(pid: int) -> tuple[float | None, float | None]:
    """Return (working set MiB, peak working set MiB) for the interpreter PID."""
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
                ok = get_mem(handle, ctypes.byref(counters), counters.cb)
                if not ok:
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


def percentile(values, p: float) -> float:
    return round(statistics.quantiles(values, n=100, method="inclusive")[p - 1], 3)


def run_once(client: httpx.Client, base_url: str, headers: dict) -> dict:
    session = client.post(f"{base_url}/sessions", headers=headers, json={})
    if session.status_code not in (200, 201):
        raise AssertionError(
            f"session create failed at {base_url}: {session.status_code} {session.text}"
        )
    sid = session.json()["session_id"]
    body = {
        "session_id": sid,
        "request_id": str(uuid4()),
        "message": "fixed benchmark question",
        "stream": True,
    }
    start = time.perf_counter()
    first_ms = None
    answer = ""
    done = None
    current_event = None
    with client.stream("POST", f"{base_url}/chat", json=body, headers=headers) as r:
        if r.status_code != 200:
            raise AssertionError(f"chat failed: {r.status_code} {r.read()[:300]!r}")
        for line in r.iter_lines():
            if not line:
                continue
            if line.startswith("event:"):
                current_event = line[6:].strip()
            elif line.startswith("data:"):
                payload = json.loads(line[5:].strip())
                if current_event == "delta":
                    text = payload.get("text", "")
                    if first_ms is None and text.strip():
                        first_ms = (time.perf_counter() - start) * 1000
                    answer += text
                elif current_event == "reset":
                    answer = ""
                elif current_event == "done":
                    done = payload
                elif current_event == "error":
                    raise AssertionError(f"stream error: {payload}")
    total_ms = (time.perf_counter() - start) * 1000
    assert done is not None, "stream missing done frame"
    assert answer == done["answer"] == "fixed answer", (answer, done)
    usage = done["usage"]
    assert usage["model_calls"] == 3, usage
    assert usage["tool_calls"] == 1, usage
    assert usage["search_calls"] == 0, usage
    assert usage["total_tokens"] == 36, usage
    assert usage["unknown_model_usage"] == 0, usage
    return {
        "run_ms": total_ms,
        "first_response_ms": first_ms,
        "model_calls": usage["model_calls"],
        "tool_calls": usage["tool_calls"],
        "search_calls": usage["search_calls"],
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "total_tokens": usage["total_tokens"],
        "unknown_model_usage": usage["unknown_model_usage"],
    }


def summarize(samples: list[dict]) -> dict:
    run_ms = [s["run_ms"] for s in samples]
    first_ms = [s["first_response_ms"] for s in samples if s["first_response_ms"] is not None]
    summary = {
        "count": len(samples),
        "errors": 0,
        "run_p50_ms": percentile(run_ms, 50),
        "run_p95_ms": percentile(run_ms, 95),
        "first_response_p50_ms": percentile(first_ms, 50) if first_ms else None,
        "first_response_p95_ms": percentile(first_ms, 95) if first_ms else None,
        "model_calls_set": sorted({s["model_calls"] for s in samples}),
        "tool_calls_set": sorted({s["tool_calls"] for s in samples}),
        "search_calls_set": sorted({s["search_calls"] for s in samples}),
        "total_tokens_set": sorted({s["total_tokens"] for s in samples}),
        "unknown_model_usage_set": sorted(
            {s["unknown_model_usage"] for s in samples}
        ),
        "run_ms_samples": [round(v, 3) for v in run_ms],
        "first_response_ms_samples": [round(v, 3) for v in first_ms],
    }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", type=int)
    parser.add_argument("--client-url")
    parser.add_argument("--client-warmup", type=int, default=3)
    parser.add_argument("--client-iterations", type=int, default=12)
    parser.add_argument("--database-url")
    parser.add_argument("--iterations", type=int, default=32)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--unreachable-iterations", type=int, default=16)
    parser.add_argument("--output")
    args = parser.parse_args()
    if args.worker:
        run_worker(args.worker)
        return
    if args.client_url:
        headers = {"Authorization": "Bearer bench-token-0123456789"}
        deadline = time.perf_counter() + 45
        while time.perf_counter() < deadline:
            try:
                if httpx.get(f"{args.client_url}/health", timeout=0.5).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.1)
        else:
            raise TimeoutError(f"server not ready at {args.client_url}")
        with httpx.Client(timeout=60) as client:
            for _ in range(args.client_warmup):
                run_once(client, args.client_url, headers)
            time.sleep(1.0)
            samples = [
                run_once(client, args.client_url, headers)
                for _ in range(args.client_iterations)
            ]
        print(json.dumps(summarize(samples), ensure_ascii=False))
        return
    if not args.database_url or not args.output:
        parser.error("--database-url and --output are required outside --worker")

    import langfuse

    base_url = make_url(args.database_url)
    name = "grow_bench_" + uuid4().hex[:12]
    admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    db_url = base_url.set(database=name).render_as_string(hide_password=False)
    sink_server, sink_url, sink_stats = otlp_sink()
    procs: dict[str, subprocess.Popen] = {}
    child_pids: dict[str, int] = {}
    peaks: dict[str, float] = {"off": 0.0, "on": 0.0, "unreachable": 0.0}
    stop_monitor = threading.Event()
    workspace = str(ROOT / ".tmp" / f"obs_bench_ws_{uuid4().hex[:8]}")
    Path(workspace).mkdir(parents=True, exist_ok=True)
    headers = {"Authorization": "Bearer bench-token-0123456789"}

    try:
        db_url_obj = make_url(db_url)
        assert db_url_obj.drivername.startswith("postgresql+psycopg")

        def launch(mode: str) -> tuple[subprocess.Popen, str, float]:
            port = free_port()
            env = os.environ.copy()
            for key in list(env):
                if key.startswith("LANGFUSE_") or key in {
                    "OBSERVABILITY_ENABLED",
                    "POR_ENABLE_MEMORY",
                }:
                    env.pop(key, None)
            env.update(
                {
                    "POR_DATABASE_URL": db_url,
                    "POR_API_TOKENS": json.dumps({"bench": "bench-token-0123456789"}),
                    "POR_WORKSPACE_DIR": workspace,
                    "POR_ENABLE_MEMORY": "false",
                    "POR_ENABLE_TAVILY": "false",
                    "POR_ENABLE_RAG": "false",
                    "POR_WIKI_AUTO_SAVE": "false",
                    "POR_SUMMARY_THRESHOLD_CHARS": "100000000",
                    "OPENAI_AGENTS_DISABLE_TRACING": "1",
                    "OBSERVABILITY_ENABLED": "false" if mode == "off" else "true",
                    "LANGFUSE_PUBLIC_KEY": f"pk-bench-{uuid4().hex}",
                    "LANGFUSE_SECRET_KEY": f"sk-bench-{uuid4().hex}",
                    "LANGFUSE_TRACING_ENVIRONMENT": "benchmark",
                    "LANGFUSE_TIMEOUT": "1",
                    "OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS": "1",
                    "PYTHONPATH": str(ROOT / "src"),
                }
            )
            if mode == "on":
                env["LANGFUSE_BASE_URL"] = sink_url
            elif mode == "unreachable":
                env["LANGFUSE_BASE_URL"] = f"http://127.0.0.1:{free_port()}"
            pid_file = str(
                ROOT / ".tmp" / f"obs_bench_pid_{mode}_{uuid4().hex[:6]}.txt"
            )
            env["BENCH_PID_FILE"] = pid_file
            log_path = ROOT / ".tmp" / f"obs_bench_{mode}_{uuid4().hex[:6]}.log"
            handle = open(log_path, "wb")
            t0 = time.perf_counter()
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--worker", str(port)],
                cwd=str(ROOT),
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
            )
            proc._bench_log_handle = handle
            base = f"http://127.0.0.1:{port}"
            deadline = time.perf_counter() + 30
            while time.perf_counter() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"worker {mode} exited; see {log_path}")
                try:
                    r = httpx.get(f"{base}/health", timeout=0.5)
                    if r.status_code == 200:
                        startup_ms = (time.perf_counter() - t0) * 1000
                        child_pid = int(Path(pid_file).read_text().strip())
                        return proc, base, startup_ms, child_pid
                except Exception:
                    pass
                time.sleep(0.02)
            raise TimeoutError(f"worker {mode} not ready")

        meta = {}
        for mode in ("off", "on", "unreachable"):
            proc, base, startup_ms, child_pid = launch(mode)
            procs[mode] = proc
            child_pids[mode] = child_pid
            with httpx.Client(timeout=60) as client:
                for _ in range(max(3, args.warmup)):
                    run_once(client, base, headers)
            # Drain initial background exports before idle memory sampling.
            time.sleep(1.5)
            rss, peak_rss = process_memory_mb(child_pids[mode])
            meta[mode] = {
                "startup_ms": round(startup_ms, 3),
                "idle_rss_mib": rss,
                "process_peak_rss_mib": peak_rss,
                "base_url": base,
            }

        def monitor():
            while not stop_monitor.is_set():
                for mode in ("off", "on"):
                    proc = procs.get(mode)
                    if proc is not None and proc.poll() is None:
                        rss, _ = process_memory_mb(child_pids[mode])
                        if rss is not None:
                            peaks[mode] = max(peaks[mode], rss)
                time.sleep(0.02)

        monitor_thread = threading.Thread(target=monitor, daemon=True)
        monitor_thread.start()
        samples = {"off": [], "on": []}
        with httpx.Client(timeout=60) as client:
            for i in range(args.iterations):
                order = ("off", "on") if i % 2 == 0 else ("on", "off")
                for mode in order:
                    item = run_once(client, meta[mode]["base_url"], headers)
                    samples[mode].append(item)
            unreachable_samples = []
            for _ in range(args.unreachable_iterations):
                unreachable_samples.append(
                    run_once(client, meta["unreachable"]["base_url"], headers)
                )
        stop_monitor.set()
        monitor_thread.join(timeout=2)
        for mode in ("off", "on", "unreachable"):
            rss, peak_rss = process_memory_mb(child_pids[mode])
            meta[mode]["final_rss_mib"] = rss
            meta[mode]["process_peak_rss_mib"] = peak_rss

        off_summary = summarize(samples["off"])
        on_summary = summarize(samples["on"])
        unreachable_summary = summarize(unreachable_samples)
        delta = {
            "run_p50_pct": round(
                (on_summary["run_p50_ms"] / off_summary["run_p50_ms"] - 1) * 100, 3
            ),
            "run_p95_pct": round(
                (on_summary["run_p95_ms"] / off_summary["run_p95_ms"] - 1) * 100, 3
            ),
            "first_response_p50_pct": round(
                (
                    on_summary["first_response_p50_ms"]
                    / off_summary["first_response_p50_ms"]
                    - 1
                )
                * 100,
                3,
            ),
            "idle_rss_mib_diff": round(
                meta["on"]["idle_rss_mib"] - meta["off"]["idle_rss_mib"], 2
            ),
        }
        report = {
            "environment": {
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "processor_count": os.cpu_count(),
                "langfuse": langfuse.__version__,
                "mock_model_delay_ms": MODEL_DELAY_MS,
                "workload": "stream=True; router + learning tool(list_files) + fixed answer; memory/wiki/tavily/rag off; fresh session per Run",
                "startup_measurement": "process spawn to GET /health HTTP 200",
                "idle_memory_measurement": "post-warmup RSS after 1.5s idle",
                "run_memory_measurement": "peak RSS sampled at ~20ms intervals during measured Run loop (MiB)",
                "iterations": args.iterations,
                "warmup": args.warmup,
                "unreachable_iterations": args.unreachable_iterations,
                "run_order": "alternating OFF/ON and ON/OFF per pair (both orders balanced); ON exports to local OTLP HTTP 200 receiver",
            },
            "groups": {
                "off": {
                    **meta["off"],
                    **{k: v for k, v in off_summary.items()},
                    "sampled_run_peak_rss_mib": round(peaks["off"], 2),
                },
                "on": {
                    **meta["on"],
                    **{k: v for k, v in on_summary.items()},
                    "sampled_run_peak_rss_mib": round(peaks["on"], 2),
                    "otlp_receiver_requests": sink_stats["requests"],
                    "otlp_receiver_bytes": sink_stats["bytes"],
                },
                "unreachable": {
                    **meta["unreachable"],
                    **{k: v for k, v in unreachable_summary.items()},
                    "business_success_rate": 1.0,
                },
            },
            "comparison": delta,
        }
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(report["comparison"], ensure_ascii=False))
        print(
            json.dumps(
                {
                    k: {kk: vv for kk, vv in v.items() if not kk.endswith("_samples") and kk not in {"base_url"}}
                    for k, v in report["groups"].items()
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        stop_monitor.set()
        for proc in procs.values():
            handle = getattr(proc, "_bench_log_handle", None)
            real_pid = next(
                (child_pids[m] for m, p in procs.items() if p is proc), None
            )
            try:
                if real_pid:
                    os.kill(real_pid, signal.SIGTERM)
                proc.terminate()
                proc.wait(timeout=15)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                if real_pid:
                    try:
                        os.kill(real_pid, signal.SIGKILL)
                    except Exception:
                        pass
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
        sink_server.shutdown()
        try:
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        finally:
            admin.dispose()


if __name__ == "__main__":
    main()
