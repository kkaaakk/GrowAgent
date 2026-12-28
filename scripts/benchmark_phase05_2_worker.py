"""Phase 05.2 Worker ingestion benchmark (OFF / Phase 05.1 / Phase 05.2).

Each document is processed by a fresh OS subprocess (same production process
model as ``worker serve`` -> ``python -m por.rag.worker once``) against an
isolated loopback PostgreSQL test database.  Local parsing/chunking and DB
writes are real; embedding and vector writes use deterministic local fakes with
fixed delays so external network variance is excluded.  Group A disables
observability, group B runs the Phase 05.1 baseline worktree (worker had no
tracing), group C runs the Phase 05.2 branch with a local OTLP receiver.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
BASELINE_COMMIT = "f0609e5d0780549170148acb0e6e7a3753d8d09f"


def percentile(values: list[float], p: float) -> float:
    import statistics

    if len(values) == 1:
        return round(values[0], 3)
    return round(statistics.quantiles(values, n=100, method="inclusive")[p - 1], 3)


def process_memory_mb(pid: int) -> float | None:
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
                return None
            try:
                counters = Counters()
                counters.cb = ctypes.sizeof(Counters)
                get_mem = ctypes.windll.psapi.GetProcessMemoryInfo
                get_mem.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
                if not get_mem(handle, ctypes.byref(counters), counters.cb):
                    return None
                return round(counters.PeakWorkingSetSize / (1024 * 1024), 2)
            finally:
                kernel32.CloseHandle(handle)
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        for line in status.splitlines():
            if line.startswith("VmHWM:"):
                return round(float(line.split()[1]) / 1024, 2)
    except Exception:
        return None
    return None


def otlp_sink():
    import gzip
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
        ExportTraceServiceResponse,
    )

    body = ExportTraceServiceResponse().SerializeToString()
    lock = threading.Lock()
    stats = {"requests": 0, "bytes": 0, "spans": 0, "failed": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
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
    return worktree


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url")
    parser.add_argument("--iterations", type=int, default=8)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--baseline-commit", default=BASELINE_COMMIT)
    parser.add_argument(
        "--output",
        default="experiments/phase05_2_observability/worker_benchmark.json",
    )
    args = parser.parse_args()
    if not os.environ.get("POR_TEST_DATABASE_URL") and not args.database_url:
        raise SystemExit("Provide --database-url or POR_TEST_DATABASE_URL")
    db_url_str = args.database_url or os.environ["POR_TEST_DATABASE_URL"]

    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    sys.path.insert(0, str(ROOT / "src"))
    base_db_url = make_url(db_url_str)
    if (base_db_url.host or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Refusing non-loopback database URL")
    baseline_root = ensure_baseline(args.baseline_commit)
    db_name = "grow_wbench52_" + uuid4().hex[:10]
    admin = create_engine(base_db_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    db_url = base_db_url.set(database=db_name).render_as_string(hide_password=False)
    base_tmp = ROOT / ".tmp" / f"wbench52_{uuid4().hex[:8]}"
    base_tmp.mkdir(parents=True, exist_ok=True)
    workspace = base_tmp / "workspace"
    wrapper = ROOT / "scripts" / "benchmark_phase05_2_worker_entry.py"

    env_common = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("LANGFUSE_") and not key.startswith("OBSERVABILITY_")
    }
    env_common.update(
        {
            "POR_DATABASE_URL": db_url,
            "POR_WORKSPACE_DIR": str(workspace),
            "POR_KNOWLEDGE_STORAGE_DIR": str(base_tmp / "seed"),
            "POR_ENABLE_RAG": "true",
            "POR_RAG_MODE": "cloud",
            "POR_RAG_COLLECTION": "ga_v4_wbench_" + uuid4().hex[:8],
            "POR_RAG_MILVUS_URI": "https://fixture.invalid",
            "POR_RAG_MILVUS_TOKEN": "fixture-token",
            "POR_RAG_ANALYZER": "chinese",
            "POR_RAG_INDEX_TYPE": "AUTOINDEX",
            "BENCH_WORKER_SERVICE_DELAY_MS": "4",
            "OPENAI_AGENTS_DISABLE_TRACING": "1",
        }
    )
    # Import KnowledgeDocuments from current source for row setup.
    os.environ["POR_DATABASE_URL"] = db_url
    os.environ["POR_WORKSPACE_DIR"] = str(workspace)
    os.environ["POR_ENABLE_RAG"] = "true"
    os.environ["POR_RAG_MODE"] = "cloud"
    os.environ["POR_RAG_COLLECTION"] = env_common["POR_RAG_COLLECTION"]
    os.environ["POR_RAG_MILVUS_URI"] = env_common["POR_RAG_MILVUS_URI"]
    os.environ["POR_RAG_MILVUS_TOKEN"] = env_common["POR_RAG_MILVUS_TOKEN"]
    os.environ["POR_RAG_ANALYZER"] = "chinese"
    os.environ["POR_RAG_INDEX_TYPE"] = "AUTOINDEX"
    from por.config import Settings
    from por.data_platform.documents import KnowledgeDocuments

    lib = KnowledgeDocuments.from_env(Settings.from_env())
    lib.prepare()
    body = "Phase 052 worker benchmark fixed content，固定基准内容。".encode("utf-8")

    groups = {
        "A_off": ROOT,
        "B_base": baseline_root,
        "C_new": ROOT,
    }
    sinks: dict[str, tuple] = {}
    for group in ("B_base", "C_new"):
        server, url, stats, lock = otlp_sink()
        sinks[group] = (server, url, stats, lock)

    def snapshot(group):
        server, _url, stats, lock = sinks[group]
        with lock:
            return dict(stats)

    def create_document(doc_id: str, user_id: str):
        storage_name = uuid4().hex + ".txt"
        root = lib.user_storage_path(user_id)
        root.mkdir(parents=True, exist_ok=True)
        (root / storage_name).write_bytes(body)
        with lib.engine.begin() as conn:
            conn.execute(
                text(
                    """INSERT INTO por_app.knowledge_documents
                    (document_id,user_id,title,category,organization,data_origin,
                     file_name,file_type,storage_path,file_size,sha256,metadata,
                     is_seed,processing_status)
                    VALUES (:doc,:user,'bench doc','personal','personal','synthetic',
                     'bench.txt','txt',:sp,:size,:sha,'{}'::jsonb,false,'pending')"""
                ),
                {
                    "doc": doc_id,
                    "user": user_id,
                    "sp": storage_name,
                    "size": len(body),
                    "sha": hashlib.sha256(body).hexdigest(),
                },
            )
            conn.execute(
                text(
                    """INSERT INTO por_app.rag_jobs
                    (document_id,user_id,version,generation,action)
                    VALUES (:doc,:user,:version,:gen,'index')"""
                ),
                {
                    "doc": doc_id,
                    "user": user_id,
                    "version": lib.cloud_version,
                    "gen": uuid4().hex,
                },
            )

    def run_one(group: str, seq: int) -> dict:
        user = f"wb-{group}-{seq}"
        doc_id = f"doc_{group}_{seq}_{uuid4().hex[:6]}"
        create_document(doc_id, user)
        env = dict(env_common)
        env["PYTHONPATH"] = str(groups[group] / "src")
        env["BENCH_PID_FILE"] = str(base_tmp / "pid.tmp")
        if group == "A_off":
            env["OBSERVABILITY_ENABLED"] = "false"
        else:
            env.update(
                {
                    "OBSERVABILITY_ENABLED": "true",
                    "LANGFUSE_PUBLIC_KEY": "pk-bench-local",
                    "LANGFUSE_SECRET_KEY": "sk-bench-local",
                    "LANGFUSE_BASE_URL": sinks[group][1],
                    "LANGFUSE_TRACING_ENVIRONMENT": "phase05-2-wbench",
                    "LANGFUSE_TIMEOUT": "5",
                }
            )
        pid_file = base_tmp / "pid.tmp"
        try:
            pid_file.unlink()
        except OSError:
            pass
        started = time.perf_counter()
        proc = subprocess.Popen(
            [sys.executable, str(wrapper)],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        peak = 0.0
        actual_pid = proc.pid
        while proc.poll() is None:
            try:
                if pid_file.exists():
                    actual_pid = int(pid_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                pass
            rss = process_memory_mb(actual_pid)
            if rss is not None:
                peak = max(peak, rss)
            time.sleep(0.02)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        status = lib.status(user, doc_id)
        return {
            "elapsed_ms": elapsed_ms,
            "peak_rss_mib": round(peak, 2),
            "returncode": proc.returncode,
            "status": status.get("status"),
            "attempts": None,
        }

    result: dict = {
        "iterations": args.iterations,
        "warmup": args.warmup,
        "service_delay_ms": 4,
        "groups": {},
    }
    try:
        # Distinct DB rows keep retries/leases uncontended per user/document.
        for group in groups:
            for seq in range(args.warmup):
                run_one(group, seq)
            time.sleep(6.5)
            before = {g: snapshot(g) for g in sinks}
            samples = []
            for seq in range(args.warmup, args.warmup + args.iterations):
                samples.append(run_one(group, seq))
            time.sleep(7.0)
            after = {g: snapshot(g) for g in sinks}
            elapsed = [s["elapsed_ms"] for s in samples]
            ok = all(
                s["returncode"] == 0 and s["status"] == "ready" for s in samples
            )
            summary = {
                "count": len(samples),
                "ok_rate": round(
                    sum(
                        1
                        for s in samples
                        if s["returncode"] == 0 and s["status"] == "ready"
                    )
                    / len(samples),
                    3,
                ),
                "processing_wall_p50_ms": percentile(elapsed, 50),
                "processing_wall_p95_ms": percentile(elapsed, 95),
                "peak_rss_mib_max": max(s["peak_rss_mib"] for s in samples),
                "peak_rss_mib_p50": percentile(
                    [s["peak_rss_mib"] for s in samples], 50
                ),
                "observations_per_document": (
                    round((after[group]["spans"] - before[group]["spans"]) / len(samples), 2)
                    if group in sinks
                    else 0
                ),
                "upload_bytes_per_document": (
                    round((after[group]["bytes"] - before[group]["bytes"]) / len(samples), 2)
                    if group in sinks
                    else 0
                ),
                "all_ready": ok,
            }
            result["groups"][group] = summary
        result["all_ok"] = all(g["all_ready"] for g in result["groups"].values())
    finally:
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


if __name__ == "__main__":
    raise SystemExit(main())
