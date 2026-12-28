"""Phase 05.3 local fault-injection matrix for observability isolation.

Runs the real API process (mock model/RAG fakes, local PostgreSQL) and the
production worker supervisor against a controllable local OTLP endpoint in
unreachable / DNS / refused / stall / 401 / 429 / 500 / 503 / queue-full /
recovery / SDK-init-failure / shutdown-with-pending-span modes.  Records
business success, latency overhead, memory change, accepted vs dropped spans
and recovery.  No external network is used.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import socket
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def kill_tree(pid: int | None) -> None:
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=20,
            )
        else:
            os.kill(pid, 15)
    except Exception:
        pass


def fault_sink(initial_mode: str = "ok"):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
        ExportTraceServiceResponse,
    )

    body = ExportTraceServiceResponse().SerializeToString()
    lock = threading.Lock()
    state = {
        "mode": initial_mode,
        "requests": 0,
        "failed_requests": 0,
        "accepted_requests": 0,
        "spans_seen": 0,
        "spans_accepted": 0,
        "responses": {"200": 0, "401": 0, "429": 0, "500": 0, "503": 0},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("content-length", 0) or 0)
            raw = self.rfile.read(max(0, length))
            with lock:
                mode = state["mode"]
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
                pass
            with lock:
                state["requests"] += 1
                state["spans_seen"] += spans
            if mode == "stall":
                time.sleep(30)
                return
            if mode in {"401", "429", "500", "503"}:
                code = int(mode)
                with lock:
                    state["responses"][mode] = state["responses"].get(mode, 0) + 1
                    state["failed_requests"] += 1
                self.send_response(code)
                if code == 429:
                    self.send_header("Retry-After", "0")
                self.end_headers()
                return
            with lock:
                state["accepted_requests"] += 1
                state["spans_accepted"] += spans
                state["responses"]["200"] += 1
            self.send_response(200)
            self.send_header("content-type", "application/x-protobuf")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", state, lock


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url")
    parser.add_argument(
        "--output", default="experiments/phase05_3_observability/fault_injection.json"
    )
    parser.add_argument("--runs-per-mode", type=int, default=3)
    args = parser.parse_args()
    db_url_str = args.database_url or os.environ.get("POR_TEST_DATABASE_URL", "")
    if not db_url_str:
        raise SystemExit("Provide --database-url or POR_TEST_DATABASE_URL")

    import benchmark_phase05_3 as b53
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    base_db_url = make_url(db_url_str)
    if (base_db_url.host or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Refusing non-loopback database URL")
    db_name = "grow_fault53_" + uuid4().hex[:10]
    admin = create_engine(base_db_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    db_url = base_db_url.set(database=db_name).render_as_string(hide_password=False)
    base_tmp = ROOT / ".tmp" / f"fault53_{uuid4().hex[:8]}"
    base_tmp.mkdir(parents=True, exist_ok=True)
    tokens = {f"fault-{i}": f"fault-token-{i}-{uuid4().hex[:8]}" for i in range(80)}

    results = {"modes": {}, "worker": {}, "special": {}, "environment": "local_isolated"}

    def run_api_mode(mode: str, *, sink_url: str, timeout: int = 1, group: str = "C_new", extra_env: dict | None = None, sink_state=None, lock=None):
        workspace = base_tmp / f"api_{mode}"
        workspace.mkdir(parents=True, exist_ok=True)
        rag_log = base_tmp / f"api_{mode}.jsonl"
        pid_file = base_tmp / f"api_{mode}.pid"
        proc, base_url, startup, actual_pid = b53.launch_worker(
            group,
            ROOT,
            db_url=db_url,
            tokens=tokens,
            workspace=workspace,
            sink_url=sink_url,
            rag_log=rag_log,
            pid_file=pid_file,
            extra_env=extra_env,
            langfuse_timeout=timeout,
        )
        import httpx

        rss_before, _ = b53.process_memory_mb(actual_pid)
        peak_rss = rss_before or 0.0
        stop_sample = threading.Event()

        def monitor():
            nonlocal peak_rss
            while not stop_sample.is_set():
                rss, _ = b53.process_memory_mb(actual_pid)
                if rss is not None:
                    peak_rss = max(peak_rss, rss)
                time.sleep(0.05)

        sampler = threading.Thread(target=monitor, daemon=True)
        sampler.start()
        successes = 0
        failures = []
        run_ms = []
        try:
            with httpx.Client(timeout=60) as client:
                for index in range(args.runs_per_mode):
                    token = list(tokens.values())[(index + hash(mode)) % len(tokens)]
                    # sample_run creates its own session and expects the fixed workload.
                    try:
                        sample = b53.sample_run(client, base_url, token)
                        run_ms.append(sample["run_ms"])
                        successes += 1
                    except Exception as exc:
                        failures.append(type(exc).__name__)
        finally:
            stop_sample.set()
            sampler.join(timeout=1)
        rss_after, _ = b53.process_memory_mb(actual_pid)
        time.sleep(6.0)  # allow the SDK batch interval to attempt export
        kill_tree(actual_pid)
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        return {
            "mode": mode,
            "attempts": args.runs_per_mode,
            "successes": successes,
            "success_rate": round(successes / max(1, args.runs_per_mode), 3),
            "failure_types": failures,
            "run_ms_median": round(statistics.median(run_ms), 2) if run_ms else None,
            "run_ms_p95": round(
                statistics.quantiles(run_ms, n=100, method="inclusive")[94], 2
            )
            if len(run_ms) >= 2
            else (round(run_ms[0], 2) if run_ms else None),
            "rss_before_mib": rss_before,
            "rss_after_mib": rss_after,
            "rss_peak_mib": round(peak_rss, 2),
            "startup_ms": startup,
        }

    # OFF baseline
    off_workspace = base_tmp / "api_off"
    off_workspace.mkdir(parents=True, exist_ok=True)
    b53_off = b53
    off_proc, off_base, off_startup, off_pid = b53_off.launch_worker(
        "A_off",
        ROOT,
        db_url=db_url,
        tokens=tokens,
        workspace=off_workspace,
        sink_url=None,
        rag_log=base_tmp / "api_off.jsonl",
        pid_file=base_tmp / "api_off.pid",
        langfuse_timeout=1,
    )
    import httpx

    off_runs = []
    with httpx.Client(timeout=60) as client:
        # pre-create fresh sessions via sample_run; unique tokens not required
        for index in range(args.runs_per_mode):
            sample = b53.sample_run(client, off_base, list(tokens.values())[index])
            off_runs.append(sample["run_ms"])
    off_rss_before, _ = b53.process_memory_mb(off_pid)
    kill_tree(off_pid)
    try:
        off_proc.wait(timeout=10)
    except Exception:
        off_proc.kill()
    results["modes"]["off"] = {
        "attempts": args.runs_per_mode,
        "successes": args.runs_per_mode,
        "success_rate": 1.0,
        "run_ms_median": round(statistics.median(off_runs), 2),
        "run_ms_p95": round(
            statistics.quantiles(off_runs, n=100, method="inclusive")[94], 2
        )
        if len(off_runs) >= 2
        else round(off_runs[0], 2),
        "rss_mib": off_rss_before,
        "startup_ms": off_startup,
    }
    off_median = results["modes"]["off"]["run_ms_median"]

    # Startup runtime for reuse across modes is expensive (collection initialization in API).
    # Each mode gets its own DB workspace and process; API startup ~4-6s.
    server, sink_url, sink_state, lock = fault_sink("ok")

    def snapshot(spans_only: bool = False):
        with lock:
            data = {
                k: v for k, v in sink_state.items() if k not in {"responses"}
            } | {"responses": dict(sink_state["responses"])}
        return data

    try:
        # 503 mode includes recovery after switching the sink back to ok.
        sink_state["mode"] = "503"
        before = snapshot()
        m503 = run_api_mode(
            "503", sink_url=sink_url, timeout=1, sink_state=sink_state, lock=lock
        )
        after = snapshot()
        sink_state["mode"] = "ok"
        recovery_success = 0
        rec_run_ms = []
        rw = base_tmp / "api_recovery"
        rw.mkdir(parents=True, exist_ok=True)
        rec_proc, rec_base, _, rec_pid = b53.launch_worker(
            "C_new",
            ROOT,
            db_url=db_url,
            tokens=tokens,
            workspace=rw,
            sink_url=sink_url,
            rag_log=base_tmp / "api_recovery.jsonl",
            pid_file=base_tmp / "api_recovery.pid",
            langfuse_timeout=1,
        )
        with httpx.Client(timeout=60) as client:
            for index in range(2):
                try:
                    sample = b53.sample_run(client, rec_base, list(tokens.values())[20 + index])
                    recovery_success += 1
                    rec_run_ms.append(sample["run_ms"])
                except Exception:
                    pass
        time.sleep(6.0)
        rec_after = snapshot()
        kill_tree(rec_pid)
        try:
            rec_proc.wait(timeout=10)
        except Exception:
            rec_proc.kill()
        results["modes"]["503"] = {
            **m503,
            "run_ms_vs_off_pct": round(
                (m503["run_ms_median"] - off_median) / off_median * 100, 2
            )
            if m503["run_ms_median"]
            else None,
            "sink": after,
            "spans_accepted_delta": after["spans_accepted"] - before["spans_accepted"],
        }
        results["special"]["recovery_after_503"] = {
            "successes": recovery_success,
            "run_ms_median": round(statistics.median(rec_run_ms), 2) if rec_run_ms else None,
            "spans_accepted_delta": rec_after["spans_accepted"] - after["spans_accepted"],
            "recovered": rec_after["spans_accepted"] > after["spans_accepted"],
        }

        # Other HTTP status / stall modes against fresh processes via the shared sink.
        for mode in ("401", "429", "500", "stall"):
            sink_state["mode"] = mode
            before = snapshot()
            metrics = run_api_mode(mode, sink_url=sink_url, timeout=1)
            after = snapshot()
            metrics.update(
                {
                    "run_ms_vs_off_pct": round(
                        (metrics["run_ms_median"] - off_median) / off_median * 100, 2
                    )
                    if metrics["run_ms_median"]
                    else None,
                    "sink": after,
                    "spans_accepted_delta": after["spans_accepted"]
                    - before["spans_accepted"],
                }
            )
            results["modes"][mode] = metrics

        # Unreachable / DNS / connection refused.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        for mode, url in (
            ("unreachable", "http://127.0.0.1:9"),
            ("connection_refused", f"http://127.0.0.1:{closed_port}"),
            ("dns_failure", "http://nonexistent.invalid:4318"),
        ):
            metrics = run_api_mode(mode, sink_url=url, timeout=1)
            metrics["run_ms_vs_off_pct"] = (
                round(
                    (metrics["run_ms_median"] - off_median) / off_median * 100, 2
                )
                if metrics["run_ms_median"]
                else None
            )
            results["modes"][mode] = metrics

        # Queue full: small bounded queue, stalled sink, burst of requests.
        sink_state["mode"] = "stall"
        before = snapshot()
        qw = base_tmp / "api_queue_full"
        qw.mkdir(parents=True, exist_ok=True)
        q_proc, q_base, q_startup, q_pid = b53.launch_worker(
            "C_new",
            ROOT,
            db_url=db_url,
            tokens=tokens,
            workspace=qw,
            sink_url=sink_url,
            rag_log=base_tmp / "api_queue.jsonl",
            pid_file=base_tmp / "api_queue.pid",
            extra_env={"OTEL_BSP_MAX_QUEUE_SIZE": "128"},
            langfuse_timeout=1,
        )
        q_success = 0
        q_runs = []
        rss_peak = 0.0
        with httpx.Client(timeout=60) as client:
            for index in range(12):
                try:
                    sample = b53.sample_run(client, q_base, list(tokens.values())[30 + index])
                    q_success += 1
                    q_runs.append(sample["run_ms"])
                except Exception:
                    pass
                rss, _ = b53.process_memory_mb(q_pid)
                if rss:
                    rss_peak = max(rss_peak, rss)
        time.sleep(6.0)
        after = snapshot()
        kill_tree(q_pid)
        try:
            q_proc.wait(timeout=10)
        except Exception:
            q_proc.kill()
        results["modes"]["queue_full"] = {
            "attempts": 12,
            "successes": q_success,
            "success_rate": round(q_success / 12, 3),
            "run_ms_median": round(statistics.median(q_runs), 2) if q_runs else None,
            "run_ms_vs_off_pct": round(
                (statistics.median(q_runs) - off_median) / off_median * 100, 2
            )
            if q_runs
            else None,
            "queue_size_configured": 128,
            "rss_peak_mib": round(rss_peak, 2),
            "spans_accepted_delta": after["spans_accepted"]
            - before["spans_accepted"],
            "note": "OTEL_BSP_MAX_QUEUE_SIZE=128 test override; production default 2048",
        }
    finally:
        try:
            server.shutdown()
        except Exception:
            pass

    # SDK initialization failure (isolated child process).
    init_code = """
import os, sys, json
sys.path.insert(0, 'src')
os.environ.update({'LANGFUSE_PUBLIC_KEY':'pk-x','LANGFUSE_SECRET_KEY':'sk-x','LANGFUSE_BASE_URL':'http://127.0.0.1:9'})
from por import observability
from por.config import Settings
def boom(**kw): raise ImportError('simulated')
observability._build_client = boom
s=Settings(provider='dashscope', model='qwen-plus', observability_enabled=True)
from por.harness import RunMemory
from uuid import uuid4
run=RunMemory(str(uuid4()), s, 'u', str(uuid4()))
ok=observability.configure(s)
t=observability.start_run(run)
print(json.dumps({'configure': ok, 'start_run_none': t is None, 'business_safe': True}))
"""
    probe = subprocess.run(
        [sys.executable, "-c", init_code],
        cwd=ROOT,
        env={**os.environ, "OBSERVABILITY_ENABLED": "true"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    results["special"]["sdk_init_failure"] = (
        json.loads(probe.stdout.strip().splitlines()[-1]) if probe.returncode == 0 else {"ok": False, "stderr": probe.stderr[-200:]}
    )

    # Process exit with pending spans on a stalled endpoint.
    exit_code = r"""
import os, sys, time, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        time.sleep(30)
    def log_message(self, *a): pass
srv=ThreadingHTTPServer(('127.0.0.1',0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ.update({'OBSERVABILITY_ENABLED':'true','LANGFUSE_PUBLIC_KEY':'pk-x','LANGFUSE_SECRET_KEY':'sk-x','LANGFUSE_BASE_URL':f'http://127.0.0.1:{srv.server_port}','LANGFUSE_TIMEOUT':'2','OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS':'1'})
sys.path.insert(0,'src')
from por import observability
class S: observability_enabled=True
observability.configure(S())
c=observability._controller.client
tid=c.create_trace_id(seed='exit')
sp=c.start_observation(name='probe', as_type='span', trace_context={'trace_id':tid}); sp.end()
t=time.perf_counter(); observability.shutdown_sync(0.5)
print(round(time.perf_counter()-t,3), flush=True)
"""
    started = time.perf_counter()
    exit_proc = subprocess.run(
        [sys.executable, "-c", exit_code],
        cwd=ROOT,
        env={k: v for k, v in os.environ.items() if not k.startswith("LANGFUSE_")},
        capture_output=True,
        text=True,
        timeout=20,
    )
    results["special"]["shutdown_with_pending_spans"] = {
        "returncode": exit_proc.returncode,
        "shutdown_call_seconds": float(exit_proc.stdout.strip())
        if exit_proc.stdout.strip()
        else None,
        "process_wall_seconds": round(time.perf_counter() - started, 2),
        "bounded": exit_proc.returncode == 0
        and (time.perf_counter() - started) < 12,
    }

    # Worker ingestion and retry under stalled/outage export (production serve).
    import benchmark_phase05_3_worker as bw

    from por.config import Settings
    from por.data_platform.documents import KnowledgeDocuments

    site_dir = base_tmp / "site"
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(bw.SITECUSTOMIZE, encoding="utf-8")
    workspace_w = base_tmp / "worker_ws"
    workspace_w.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        {
            "POR_DATABASE_URL": db_url,
            "POR_WORKSPACE_DIR": str(workspace_w),
            "POR_ENABLE_RAG": "true",
            "POR_RAG_MODE": "cloud",
            "POR_RAG_COLLECTION": "ga_v4_fault53_" + uuid4().hex[:8],
            "POR_RAG_MILVUS_URI": "https://fixture.invalid",
            "POR_RAG_MILVUS_TOKEN": "fixture-token",
            "POR_RAG_ANALYZER": "chinese",
            "POR_RAG_INDEX_TYPE": "AUTOINDEX",
            "POR_RAG_RETRIES": "1",
        }
    )
    lib = KnowledgeDocuments.from_env(Settings.from_env())
    lib.prepare()

    def make_doc(user: str, body: bytes, fail_marker: Path | None = None):
        doc_id = "doc_" + uuid4().hex
        storage = uuid4().hex + ".txt"
        root = lib.user_storage_path(user)
        root.mkdir(parents=True, exist_ok=True)
        (root / storage).write_bytes(body)
        with lib.engine.begin() as conn:
            conn.execute(
                text(
                    """INSERT INTO por_app.knowledge_documents
                    (document_id,user_id,title,category,organization,data_origin,
                     file_name,file_type,storage_path,file_size,sha256,metadata,
                     is_seed,processing_status)
                    VALUES (:d,:u,'fault doc','personal','personal','synthetic',
                     'fault.txt','txt',:sp,:size,:sha,'{}'::jsonb,false,'pending')"""
                ),
                {
                    "d": doc_id,
                    "u": user,
                    "sp": storage,
                    "size": len(body),
                    "sha": __import__("hashlib").sha256(body).hexdigest(),
                },
            )
            conn.execute(
                text(
                    """INSERT INTO por_app.rag_jobs
                    (document_id,user_id,version,generation,action)
                    VALUES (:d,:u,:v,:g,'index')"""
                ),
                {"d": doc_id, "u": user, "v": lib.cloud_version, "g": uuid4().hex},
            )
        return doc_id

    def run_worker_mode(mode: str, sink_url: str, fail_once: bool, timeout: int = 1):
        user = f"wfault-{mode}-{uuid4().hex[:6]}"
        marker = base_tmp / f"fail_{mode}_{uuid4().hex[:4]}"
        if fail_once:
            marker.write_text("x", encoding="utf-8")
        doc_id = make_doc(user, f"fault worker content {mode} {uuid4().hex}".encode())
        env = {
            **os.environ,
            "PYTHONPATH": str(site_dir) + os.pathsep + str(ROOT / "src"),
            "POR_DATABASE_URL": db_url,
            "POR_WORKSPACE_DIR": str(workspace_w),
            "POR_ENABLE_RAG": "true",
            "POR_RAG_MODE": "cloud",
            "POR_RAG_COLLECTION": os.environ["POR_RAG_COLLECTION"],
            "POR_RAG_MILVUS_URI": "https://fixture.invalid",
            "POR_RAG_MILVUS_TOKEN": "fixture-token",
            "POR_RAG_ANALYZER": "chinese",
            "POR_RAG_INDEX_TYPE": "AUTOINDEX",
            "POR_RAG_RETRIES": "1",
            "POR_RAG_TASK_TIMEOUT": "60",
            "POR_WORKER_HEARTBEAT": str(base_tmp / f"hb_{mode}"),
            "BENCH_EMBED_DELAY_MS": "4",
            "BENCH_INDEX_DELAY_MS": "4",
            "BENCH_FAIL_ONCE_FILE": str(marker),
            "OPENAI_AGENTS_DISABLE_TRACING": "1",
            "OBSERVABILITY_ENABLED": "true",
            "LANGFUSE_PUBLIC_KEY": "pk-fault",
            "LANGFUSE_SECRET_KEY": "sk-fault",
            "LANGFUSE_BASE_URL": sink_url,
            "LANGFUSE_TRACING_ENVIRONMENT": "phase05-3-fault",
            "LANGFUSE_TIMEOUT": str(timeout),
            "OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS": "2",
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", "por.rag.worker", "serve"],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started = time.perf_counter()
        status = None
        try:
            deadline = time.time() + 60
            while time.time() < deadline:
                status = lib.status(user, doc_id)
                if status.get("status") in {"ready", "failed"}:
                    # For retry wait for attempts to settle; ready is final.
                    break
                time.sleep(0.2)
            elapsed = round((time.perf_counter() - started) * 1000, 1)
        finally:
            try:
                # kill supervisor process tree (Windows venv launcher adds a level)
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=20,
                )
            except Exception:
                pass
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
        return {
            "mode": mode,
            "business_ok": status.get("status") == "ready" if status else False,
            "status": status.get("status") if status else None,
            "elapsed_ms": elapsed,
        }

    # Worker modes: representative outage (503), unreachable, stall.
    wserver, wurl, wstate, wlock = fault_sink("503")
    try:
        with wlock:
            wstate["mode"] = "503"
        results["worker"]["503"] = run_worker_mode("503", wurl, fail_once=False)
        with wlock:
            wstate["mode"] = "stall"
        results["worker"]["stall"] = run_worker_mode("stall", wurl, fail_once=False)
        with wlock:
            wstate["mode"] = "503"
        retry_result = run_worker_mode("retry_503", wurl, fail_once=True)
        retry_result["note"] = "fail-once index then retry; status ready proves retry recovery"
        results["worker"]["retry_503"] = retry_result
    finally:
        wserver.shutdown()
    results["worker"]["unreachable"] = run_worker_mode(
        "unreachable", "http://127.0.0.1:9", fail_once=False
    )

    results["summary"] = {
        "api_modes_all_succeeded": all(
            m.get("success_rate") == 1.0
            for m in results["modes"].values()
            if m.get("success_rate") is not None
        ),
        "worker_all_ready": all(
            v.get("business_ok") for v in results["worker"].values()
        ),
        "max_api_overhead_pct": max(
            [abs(m["run_ms_vs_off_pct"]) for m in results["modes"].values() if m.get("run_ms_vs_off_pct") is not None]
            or [0]
        ),
    }

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results["summary"], ensure_ascii=False, indent=2))
    print(json.dumps({k: {kk: vv for kk, vv in v.items() if kk in ("success_rate", "run_ms_median", "run_ms_vs_off_pct", "business_ok")} for k, v in results["modes"].items()}, ensure_ascii=False, indent=2))
    try:
        lib.engine.dispose()
    except Exception:
        pass
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()
    except Exception:
        pass
    import shutil

    shutil.rmtree(base_tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
