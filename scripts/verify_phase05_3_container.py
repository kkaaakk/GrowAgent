"""Phase 05.3 official-Compose container verification (linux/amd64 image).

Runs the real deploy/compose.yaml stack (API 512 MiB, Worker 448 MiB / 0.8 CPU,
PostgreSQL 256 MiB) on the local Docker engine with real DashScope, Zilliz and
an isolated collection.  Langfuse export points at a controllable local OTLP
sink so outage/recovery and stalled-shutdown behaviour can be injected without
touching business networks or real user data.  Results are local container
limits only; a Guangzhou 2C2G host is verified separately by the operator.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def run(cmd: list[str], **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def controllable_sink():
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
        ExportTraceServiceResponse,
    )

    body = ExportTraceServiceResponse().SerializeToString()
    lock = threading.Lock()
    state = {"mode": "ok", "requests": 0, "bytes": 0, "spans": 0, "failed": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("content-length", 0) or 0)
            raw = self.rfile.read(max(0, length))
            with lock:
                mode = state["mode"]
            if mode == "stall":
                time.sleep(45)
                return
            if mode == "503":
                self.send_response(503)
                self.send_header("Retry-After", "1")
                self.end_headers()
                return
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
                    state["failed"] += 1
            with lock:
                state["requests"] += 1
                state["bytes"] += length
                state["spans"] += spans
            self.send_response(200)
            self.send_header("content-type", "application/x-protobuf")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_port, state, lock


def mem_mib(container: str) -> float | None:
    proc = run(
        ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", container]
    )
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip().split("/")[0].strip()
    match = re.match(r"([0-9.]+)\s*([A-Za-z]+)", raw)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).lower()
    if unit.startswith("g"):
        value *= 1024
    elif unit.startswith("k"):
        value /= 1024
    elif unit.startswith("b"):
        value /= 1024 * 1024
    return round(value, 2)


def inspect(container: str) -> dict:
    proc = run(["docker", "inspect", container])
    if proc.returncode != 0:
        return {}
    data = json.loads(proc.stdout)[0]
    return {
        "running": data["State"]["Running"],
        "oom_killed": data["State"]["OOMKilled"],
        "exit_code": data["State"]["ExitCode"],
        "restart_count": data["RestartCount"],
        "health": (data["State"].get("Health") or {}).get("Status"),
        "memory_limit_bytes": data["HostConfig"].get("Memory"),
        "nano_cpus": data["HostConfig"].get("NanoCpus"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="growagent:phase05.3-test")
    parser.add_argument("--output", default="experiments/phase05_3_observability/container_verify.json")
    parser.add_argument("--soak-seconds", type=int, default=0)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    missing = [
        name
        for name in (
            "DASHSCOPE_API_KEY",
            "POR_RAG_MILVUS_URI",
            "POR_RAG_MILVUS_TOKEN",
        )
        if not os.environ.get(name, "").strip()
    ]
    if missing:
        print(json.dumps({"status": "missing_env", "missing": missing}))
        return 2
    suffix = uuid4().hex[:8]
    project = f"grow53_{suffix}"
    collection = "ga_v4_cont53_" + suffix
    base = ROOT / ".tmp" / f"cont53_{suffix}"
    workspace = base / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    env_file = base / ".env"
    sink, sink_port, sink_state, sink_lock = controllable_sink()
    result: dict = {
        "image": args.image,
        "compose_file": "deploy/compose.yaml",
        "project": project,
        "limits_expected": {
            "api_mib": 512,
            "worker_mib": 448,
            "worker_cpus": 0.8,
            "postgres_mib": 256,
        },
        "soak_seconds": args.soak_seconds,
        "stages": {},
        "local_note": "Local Docker Desktop container limits only; not a 2C2G host acceptance.",
    }
    token = uuid4().hex + uuid4().hex
    api_port = free_port()
    env_values = {
        "RELEASE": args.image.split(":", 1)[1],
        "PG_ADMIN_PASSWORD": uuid4().hex + uuid4().hex,
        "DB_PASSWORD": uuid4().hex + uuid4().hex,
        "API_TOKEN": token,
        "OWNER": "demo",
        "DASHSCOPE_API_KEY": os.environ["DASHSCOPE_API_KEY"],
        "POR_ENABLE_RAG": "true",
        "POR_RAG_MILVUS_URI": os.environ["POR_RAG_MILVUS_URI"],
        "POR_RAG_MILVUS_TOKEN": os.environ["POR_RAG_MILVUS_TOKEN"],
        "POR_RAG_COLLECTION": collection,
        "POR_RAG_ANALYZER": "chinese",
        "POR_RAG_INDEX_TYPE": "AUTOINDEX",
        "POR_RAG_WORKSPACE_ID": os.environ.get("POR_RAG_WORKSPACE_ID", ""),
        "POR_MODEL": "qwen-flash",
        "POR_ROUTER_MODEL": "qwen-flash",
        "POR_SUMMARY_MODEL": "qwen-flash",
        "POR_MEMORY_MODEL": "qwen-flash",
        "OBSERVABILITY_ENABLED": "true",
        "LANGFUSE_PUBLIC_KEY": "pk-container-verify",
        "LANGFUSE_SECRET_KEY": "sk-container-verify",
        "LANGFUSE_BASE_URL": f"http://host.docker.internal:{sink_port}",
        "LANGFUSE_TRACING_ENVIRONMENT": "phase05-3-container",
        "LANGFUSE_TIMEOUT": "5",
        "OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS": "5",
        "WORKSPACE": str(workspace).replace("\\", "/"),
        "API_PORT": str(api_port),
        "POR_ENABLE_TAVILY": "false",
    }
    env_file.write_text(
        "".join(f"{k}={v}\n" for k, v in env_values.items()), encoding="utf-8"
    )
    compose = [
        "docker",
        "compose",
        "-p",
        project,
        "--env-file",
        str(env_file),
        "--profile",
        "rag",
        "-f",
        str(ROOT / "deploy/compose.yaml"),
    ]

    def compose_run(*cmd: str, timeout: int = 240):
        return subprocess.run(
            [*compose, *cmd],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    headers = {"Authorization": f"Bearer {token}"}
    import httpx

    def api_chat(client: httpx.Client) -> dict:
        base = f"http://127.0.0.1:{api_port}"
        session = client.post(base + "/sessions", headers=headers, json={})
        if session.status_code not in (200, 201):
            return {"ok": False, "status": session.status_code, "body": session.text[:200]}
        sid = session.json()["session_id"]
        started = time.perf_counter()
        resp = client.post(
            base + "/chat",
            headers=headers,
            json={
                "session_id": sid,
                "request_id": str(uuid4()),
                "message": "用一句话解释光合作用。",
                "stream": True,
            },
            timeout=120,
        )
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        events = 0
        done = None
        for line in resp.text.splitlines():
            if line.startswith("event:"):
                events += 1
            if line.startswith("data:") and '"answer"' in line:
                try:
                    done = json.loads(line[5:].strip())
                except Exception:
                    pass
        return {
            "ok": resp.status_code == 200 and done is not None,
            "http_status": resp.status_code,
            "events": events,
            "has_answer": bool(done and done.get("answer")),
            "elapsed_ms": elapsed,
            "usage_total_tokens": (done or {}).get("usage", {}).get("total_tokens"),
        }

    def upload_and_wait(client: httpx.Client, label: str, timeout_s: float = 120) -> dict:
        base = f"http://127.0.0.1:{api_port}"
        body = f"Phase 053 container verification {label} {suffix} budget 486 million".encode()
        start = time.perf_counter()
        resp = client.post(
            base + "/knowledge/documents",
            headers=headers,
            files={"file": (f"{label}.txt", body, "text/plain")},
            data={"title": f"container verify {label}"},
            timeout=60,
        )
        if resp.status_code != 201:
            return {"ok": False, "upload_status": resp.status_code, "body": resp.text[:200]}
        doc_id = resp.json()["document_id"]
        status = None
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            s = client.get(
                base + f"/knowledge/documents/{doc_id}/status", headers=headers, timeout=20
            )
            if s.status_code == 200:
                payload = s.json()
                status = payload.get("status")
                if status in {"ready", "failed"}:
                    break
            time.sleep(1.0)
        return {
            "ok": status == "ready",
            "status": status,
            "document_id": doc_id,
            "elapsed_ms": round((time.perf_counter() - start) * 1000, 1),
            "upload_to_ready_ms": round((time.perf_counter() - start) * 1000, 1),
        }

    def container_names():
        # Determine project container names from compose ps.
        proc = compose_run("ps", "-q", "db")
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        db_id = proc.stdout.strip().splitlines()[0]
        info = run(["docker", "inspect", db_id])
        if info.returncode != 0:
            return {}
        data = json.loads(info.stdout)[0]
        project_name = data["Config"]["Labels"].get("com.docker.compose.project")
        result = {}
        listing = run(
            ["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project_name}", "--format", "{{.Names}} {{.Label \"com.docker.compose.service\"}}"]
        )
        for line in listing.stdout.splitlines():
            if " " in line:
                name, service = line.split(" ", 1)
                result[service] = name
        return result

    mem_samples: dict[str, list[float]] = {"api": [], "worker": [], "db": []}
    cleaned = False
    try:
        # Validate compose config interpolation / no syntax errors before start.
        cfg = compose_run("config", "-q")
        result["compose_config_ok"] = cfg.returncode == 0
        if cfg.returncode != 0:
            result["compose_config_error"] = cfg.stderr[:300]
            raise RuntimeError("compose config failed")
        up = compose_run("up", "-d", "--wait", "--wait-timeout", "180", timeout=220)
        result["compose_up_returncode"] = up.returncode
        if up.returncode != 0:
            result["compose_up_stderr"] = up.stderr[-600:]
            raise RuntimeError("compose up failed")
        services = container_names()
        result["containers"] = services
        inspects = {svc: inspect(name) for svc, name in services.items()}
        result["stages"]["startup"] = {
            "healthy": all(
                inspects.get(s, {}).get("health") == "healthy"
                for s in ("db", "api", "worker")
            ),
            "inspect": inspects,
            "limits_match": (
                inspects.get("api", {}).get("memory_limit_bytes") == 512 * 1024 * 1024
                and inspects.get("worker", {}).get("memory_limit_bytes") == 448 * 1024 * 1024
                and inspects.get("worker", {}).get("nano_cpus") == 800_000_000
                and inspects.get("db", {}).get("memory_limit_bytes") == 256 * 1024 * 1024
            ),
        }
        # Worker heartbeat probe executed inside container while running.
        hb = run(
            ["docker", "exec", services["worker"], "python", "-m", "por.rag.heartbeat"]
        )
        result["stages"]["worker_heartbeat"] = {
            "exit_code": hb.returncode,
            "stdout": hb.stdout.strip(),
        }
        with httpx.Client() as client:
            # Baseline chat and ingestion under healthy Langfuse sink.
            chats = [api_chat(client) for _ in range(2)]
            result["stages"]["chat_baseline"] = chats
            ingest1 = upload_and_wait(client, "doc1")
            result["stages"]["ingest_healthy"] = ingest1
            time.sleep(7.0)
            with sink_lock:
                spans_after_healthy = sink_state["spans"]
            result["stages"]["sink_after_healthy"] = dict(sink_state)
            # Langfuse outage (HTTP 503): business must still work.
            with sink_lock:
                sink_state["mode"] = "503"
            ingest_outage = upload_and_wait(client, "doc2")
            chat_outage = api_chat(client)
            time.sleep(6.0)
            with sink_lock:
                spans_outage = sink_state["spans"]
            result["stages"]["outage_503"] = {
                "ingest": ingest_outage,
                "chat": chat_outage,
                "spans_delta": spans_outage - spans_after_healthy,
            }
            # Recovery: new traces must upload again.
            with sink_lock:
                sink_state["mode"] = "ok"
            ingest_recovered = upload_and_wait(client, "doc3")
            time.sleep(7.0)
            with sink_lock:
                spans_recovered = sink_state["spans"]
            result["stages"]["recovery"] = {
                "ingest": ingest_recovered,
                "spans_delta_after_recovery": spans_recovered - spans_outage,
            }
            # Memory sampling / optional soak.
            soak_start = time.perf_counter()
            chat_count = 0
            doc_count = 0
            next_chat = 0.0
            next_doc = 0.0
            sample_deadline = soak_start + max(0, args.soak_seconds)
            while True:
                now = time.perf_counter()
                for svc in ("api", "worker", "db"):
                    name = services.get(svc)
                    if name:
                        m = mem_mib(name)
                        if m is not None:
                            mem_samples[svc].append(m)
                if now >= sample_deadline:
                    break
                # keep the stack exercised lightly during long soak
                if args.soak_seconds > 0:
                    if now >= next_chat and now + 10 < sample_deadline:
                        chat_count += 1
                        result.setdefault("soak_chats", []).append(api_chat(client))
                        next_chat = now + 60
                    if now >= next_doc and now + 30 < sample_deadline:
                        doc_count += 1
                        result.setdefault("soak_docs", []).append(
                            upload_and_wait(client, f"soak{doc_count}")
                        )
                        next_doc = now + 120
                time.sleep(5.0)
            result["stages"]["soak"] = {
                "duration_seconds": round(time.perf_counter() - soak_start, 1),
                "chats": chat_count,
                "documents": doc_count,
                "memory_samples": {
                    svc: {
                        "count": len(values),
                        "min_mib": min(values) if values else None,
                        "max_mib": max(values) if values else None,
                        "last_mib": values[-1] if values else None,
                    }
                    for svc, values in mem_samples.items()
                },
            }
            inspects = {svc: inspect(name) for svc, name in services.items()}
            result["stages"]["during_run_inspect"] = inspects
            # Stopped monitor sink (stalled exporter) then graceful stop timing.
            with sink_lock:
                sink_state["mode"] = "stall"
            ingest_stall = upload_and_wait(client, "doc4")
            stop_started = time.perf_counter()
            stop_proc = compose_run("stop", "-t", "20", timeout=90)
            stop_elapsed = round(time.perf_counter() - stop_started, 2)
            result["stages"]["stalled_shutdown"] = {
                "ingest": ingest_stall,
                "compose_stop_returncode": stop_proc.returncode,
                "stop_elapsed_seconds": stop_elapsed,
            }
            final_inspects = {svc: inspect(name) for svc, name in services.items()}
            result["stages"]["final_inspect"] = final_inspects
            result["passed"] = bool(
                result["stages"]["startup"]["healthy"]
                and result["stages"]["startup"]["limits_match"]
                and result["stages"]["worker_heartbeat"]["exit_code"] == 0
                and all(c.get("ok") for c in chats)
                and ingest1.get("ok")
                and ingest_outage.get("ok")
                and chat_outage.get("ok")
                and ingest_recovered.get("ok")
                and result["stages"]["recovery"]["spans_delta_after_recovery"] > 0
                and result["stages"]["stalled_shutdown"]["stop_elapsed_seconds"] < 20
                and all(
                    not inspects.get(s, {}).get("oom_killed")
                    for s in ("api", "worker", "db")
                )
                and all(
                    not v.get("oom_killed") and v.get("restart_count", 0) == 0
                    for v in final_inspects.values()
                )
            )
    except Exception as exc:
        result["passed"] = False
        result["error"] = {"type": type(exc).__name__, "detail": str(exc)[:500]}
    finally:
        if not args.keep:
            compose_run("down", "-v", "-t", "10", timeout=90)
            cleaned = True
        try:
            sink.shutdown()
        except Exception:
            pass
        # Drop dedicated Zilliz collection using test credentials only.
        try:
            sys.path.insert(0, str(ROOT / "src"))
            os.environ.update(
                {
                    "POR_RAG_MODE": "cloud",
                    "POR_ENABLE_RAG": "true",
                    "POR_RAG_COLLECTION": collection,
                    "POR_RAG_ANALYZER": "chinese",
                    "POR_RAG_INDEX_TYPE": "AUTOINDEX",
                    "POR_RAG_MILVUS_URI": os.environ["POR_RAG_MILVUS_URI"],
                    "POR_RAG_MILVUS_TOKEN": os.environ["POR_RAG_MILVUS_TOKEN"],
                }
            )
            from por.config import Settings
            from por.rag.milvus import index

            idx = index(Settings.from_env())
            idx.ensure_collection(create=False)
            if idx.collection == collection:
                idx.drop_collection()
            result["cleanup"] = {"collection_dropped": True, "compose_down": cleaned}
        except Exception as exc:
            result["cleanup"] = {
                "collection_dropped": False,
                "error": type(exc).__name__,
            }
        try:
            env_file.unlink(missing_ok=True)
            shutil.rmtree(base, ignore_errors=True)
        except Exception:
            pass
        with sink_lock:
            result["sink"] = {
                "requests": sink_state["requests"],
                "bytes": sink_state["bytes"],
                "spans": sink_state["spans"],
                "failed": sink_state["failed"],
            }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: result.get(k) for k in ("passed", "error", "stages", "cleanup")}, ensure_ascii=False, indent=2)[:4000])
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
