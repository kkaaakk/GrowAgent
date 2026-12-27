"""Container resource-limit smoke test for Phase 05.2.

Limits follow the requested production envelope: API 512 MiB, Worker 320 MiB,
PostgreSQL 256 MiB, each container capped to 2 (API/PG) or 1 (Worker) CPUs.
The whole-host 2C2G limit is not faithfully reproduced by Windows Docker; see
the Phase 05.2 report for the boundary.  Uses the already-built image and real
DashScope for a minimal API chat; Worker ingestion uses deterministic local
embedding/index fakes while PostgreSQL, parsing, chunking and Langfuse export
remain real.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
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


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def run(cmd: list[str], **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


def docker_json(args: list[str]) -> list[dict]:
    proc = run(["docker", *args])
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr[:300])
    try:
        parsed = json.loads(proc.stdout)
        return parsed if isinstance(parsed, list) else [parsed]
    except ValueError:
        items = []
        for line in proc.stdout.splitlines():
            if line.strip():
                items.append(json.loads(line))
        return items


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

    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_port, stats, lock


def mem_usage_mib(container: str) -> float | None:
    proc = run(
        [
            "docker",
            "stats",
            "--no-stream",
            "--format",
            "{{.MemUsage}}",
            container,
        ]
    )
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip().split("/")[0].strip()
    try:
        import re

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
    except Exception:
        return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="growagent:phase05.2-test")
    parser.add_argument(
        "--output", default="experiments/phase05_2_observability/container_smoke.json"
    )
    args = parser.parse_args()
    if not os.environ.get("DASHSCOPE_API_KEY", "").strip():
        print(json.dumps({"status": "missing_DASHSCOPE_API_KEY"}))
        return 2

    suffix = uuid4().hex[:8]
    net = f"grow52-net-{suffix}"
    pg = f"grow52-pg-{suffix}"
    api_off = f"grow52-api-off-{suffix}"
    api_on = f"grow52-api-on-{suffix}"
    worker = f"grow52-worker-{suffix}"
    base = ROOT / ".tmp" / f"container52_{suffix}"
    ws = base / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    pg_port = free_port()
    sink, sink_port, sink_stats, sink_lock = otlp_sink()
    result: dict = {
        "image": args.image,
        "limits": {
            "api_mib": 512,
            "worker_mib": 320,
            "postgres_mib": 256,
            "host_note": "container-level limits only; full 2C2G host not emulated",
        },
        "containers": {},
    }

    def cleanup():
        for name in (api_off, api_on, worker, pg):
            run(["docker", "rm", "-f", name])
        run(["docker", "network", "rm", net])
        shutil.rmtree(base, ignore_errors=True)

    cleanup()
    try:
        img = docker_json(["image", "inspect", args.image])[0]
        result["image_size_bytes"] = img.get("Size")
        assert run(["docker", "network", "create", net]).returncode == 0
        pg_proc = run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                pg,
                "--network",
                net,
                "--memory",
                "256m",
                "--memory-swap",
                "256m",
                "--cpus",
                "2",
                "-p",
                f"127.0.0.1:{pg_port}:5432",
                "-e",
                "POSTGRES_PASSWORD=smokepass",
                "-e",
                "POSTGRES_DB=growagent_smoke",
                "postgres:17-alpine",
            ]
        )
        assert pg_proc.returncode == 0, pg_proc.stderr
        for _ in range(40):
            if (
                run(["docker", "exec", pg, "pg_isready", "-U", "postgres"]).returncode
                == 0
            ):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("postgres not ready")

        # Build host helpers/env to create the worker document & job row.
        collection = "ga_v4_container_" + uuid4().hex[:8]
        shared_env = {
            "POR_DATABASE_URL": (
                f"postgresql+psycopg://postgres:smokepass@127.0.0.1:{pg_port}"
                "/growagent_smoke"
            ),
            "POR_WORKSPACE_DIR": str(ws),
            "POR_RAG_MODE": "cloud",
            "POR_ENABLE_RAG": "true",
            "POR_RAG_COLLECTION": collection,
            "POR_RAG_MILVUS_URI": "https://fixture.invalid",
            "POR_RAG_MILVUS_TOKEN": "fixture-token",
            "POR_RAG_ANALYZER": "chinese",
            "POR_RAG_INDEX_TYPE": "AUTOINDEX",
            "POR_RAG_CHUNK_MAX_TOKENS": "480",
        }
        old_env = {k: os.environ.get(k) for k in shared_env}
        os.environ.update(shared_env)
        sys.path.insert(0, str(ROOT / "src"))
        from por.config import Settings
        from por.data_platform.documents import KnowledgeDocuments

        settings = Settings.from_env()
        lib = KnowledgeDocuments.from_env(settings)
        lib.prepare()
        doc_id = "doc_container_" + suffix
        user = "smoke"
        storage_name = uuid4().hex + ".txt"
        body = b"container smoke fixed document content phase 05.2"
        root_dir = lib.user_storage_path(user)
        root_dir.mkdir(parents=True, exist_ok=True)
        (root_dir / storage_name).write_bytes(body)
        with lib.engine.begin() as conn:
            from sqlalchemy import text

            conn.execute(
                text(
                    """INSERT INTO por_app.knowledge_documents
                    (document_id,user_id,title,category,organization,data_origin,
                     file_name,file_type,storage_path,file_size,sha256,metadata,
                     is_seed,processing_status)
                    VALUES (:doc,'smoke','container doc','personal','personal',
                     'synthetic','smoke.txt','txt',:sp,:size,:sha,'{}'::jsonb,
                     false,'pending')"""
                ),
                {
                    "doc": doc_id,
                    "sp": storage_name,
                    "size": len(body),
                    "sha": hashlib.sha256(body).hexdigest(),
                },
            )
            conn.execute(
                text(
                    """INSERT INTO por_app.rag_jobs
                    (document_id,user_id,version,generation,action)
                    VALUES (:doc,'smoke',:version,:gen,'index')"""
                ),
                {
                    "doc": doc_id,
                    "version": lib.cloud_version,
                    "gen": uuid4().hex,
                },
            )
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

        # Worker container: 320 MiB, 1 CPU, read-only workspace.
        worker_env = [
            "-e",
            f"POR_DATABASE_URL=postgresql+psycopg://postgres:smokepass@{pg}:5432/growagent_smoke",
            "-e",
            "POR_WORKSPACE_DIR=/workspace",
            "-e",
            "POR_ENABLE_RAG=true",
            "-e",
            "POR_RAG_MODE=cloud",
            "-e",
            f"POR_RAG_COLLECTION={collection}",
            "-e",
            "POR_RAG_MILVUS_URI=https://fixture.invalid",
            "-e",
            "POR_RAG_MILVUS_TOKEN=fixture-token",
            "-e",
            "POR_RAG_ANALYZER=chinese",
            "-e",
            "POR_RAG_INDEX_TYPE=AUTOINDEX",
            "-e",
            "POR_RAG_CHUNK_MAX_TOKENS=480",
            "-e",
            "OBSERVABILITY_ENABLED=true",
            "-e",
            f"LANGFUSE_BASE_URL=http://host.docker.internal:{sink_port}",
            "-e",
            "LANGFUSE_PUBLIC_KEY=pk-container",
            "-e",
            "LANGFUSE_SECRET_KEY=sk-container",
            "-e",
            "LANGFUSE_TRACING_ENVIRONMENT=phase05-2-container",
            "-e",
            "LANGFUSE_TIMEOUT=5",
            "-e",
            "OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS=5",
            "-e",
            "OPENAI_AGENTS_DISABLE_TRACING=1",
        ]
        worker_code = (
            "import sys,time; import numpy as np; "
            "import por.rag.embedding as embedding, por.rag.milvus as milvus; "
            "E=type('E',(),{'encode_documents':lambda self,texts: np.ones((len(texts),1024),dtype=np.float32)}); "
            "I=type('I',(),{'ensure_collection':lambda self,create=True: self, "
            "'upsert_document':lambda self,*a,**k: {'chunk_count':len(a[3]),'elapsed_ms':1.0,'collection':'c'}, "
            "'delete_document':lambda self,*a,**k: None}); "
            "embedding.embedder=lambda s: E(); milvus.index=lambda s: I(); "
            "from por.rag import worker; sys.argv=['worker','once']; worker.main(); time.sleep(4)"
        )
        wproc = run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                worker,
                "--network",
                net,
                "--add-host",
                "host.docker.internal:host-gateway",
                "--memory",
                "320m",
                "--memory-swap",
                "320m",
                "--cpus",
                "1",
                "-v",
                f"{ws}:/workspace:ro",
                *worker_env,
                args.image,
                "python",
                "-c",
                worker_code,
            ]
        )
        assert wproc.returncode == 0, wproc.stderr
        peak = 0.0
        deadline = time.time() + 60
        while time.time() < deadline:
            info = docker_json(["inspect", worker])[0]
            if not info["State"]["Running"]:
                break
            m = mem_usage_mib(worker)
            if m is not None:
                peak = max(peak, m)
            time.sleep(0.25)
        winfo = docker_json(["inspect", worker])[0]
        wstatus = lib.status(user, doc_id)
        result["containers"]["worker"] = {
            "memory_limit_mib": 320,
            "mem_peak_sampled_mib": peak,
            "oom_killed": winfo["State"]["OOMKilled"],
            "exit_code": winfo["State"]["ExitCode"],
            "document_status": wstatus.get("status"),
            "chunk_count": wstatus.get("chunk_count"),
        }

        # API containers: real DashScope chat, OFF then ON.
        token = "smoke-token-" + uuid4().hex
        headers = {"Authorization": f"Bearer {token}"}
        import httpx

        for name, enabled in ((api_off, False), (api_on, True)):
            port = free_port()
            env_args = [
                "-e",
                f"POR_DATABASE_URL=postgresql+psycopg://postgres:smokepass@{pg}:5432/growagent_smoke",
                "-e",
                "POR_WORKSPACE_DIR=/workspace",
                "-e",
                "POR_ENABLE_RAG=false",
                "-e",
                "POR_ENABLE_MEMORY=false",
                "-e",
                "POR_ENABLE_TAVILY=false",
                "-e",
                "POR_MODEL=qwen-flash",
                "-e",
                "POR_ROUTER_MODEL=qwen-flash",
                "-e",
                f"POR_API_TOKENS={json.dumps({'smoke': token})}",
                "-e",
                f"DASHSCOPE_API_KEY={os.environ['DASHSCOPE_API_KEY']}",
                "-e",
                f"OBSERVABILITY_ENABLED={'true' if enabled else 'false'}",
            ]
            if enabled:
                env_args += [
                    "-e",
                    f"LANGFUSE_BASE_URL=http://host.docker.internal:{sink_port}",
                    "-e",
                    "LANGFUSE_PUBLIC_KEY=pk-container",
                    "-e",
                    "LANGFUSE_SECRET_KEY=sk-container",
                    "-e",
                    "LANGFUSE_TRACING_ENVIRONMENT=phase05-2-container",
                    "-e",
                    "LANGFUSE_TIMEOUT=5",
                ]
            proc = run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    name,
                    "--network",
                    net,
                    "--add-host",
                    "host.docker.internal:host-gateway",
                    "--memory",
                    "512m",
                    "--memory-swap",
                    "512m",
                    "--cpus",
                    "2",
                    "-p",
                    f"127.0.0.1:{port}:8000",
                    "-v",
                    f"{ws}:/workspace:rw",
                    *env_args,
                    args.image,
                ]
            )
            assert proc.returncode == 0, proc.stderr[:300]
            base_url = f"http://127.0.0.1:{port}"
            healthy = False
            for _ in range(150):
                try:
                    if httpx.get(base_url + "/health", timeout=1).status_code == 200:
                        healthy = True
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.2)
            statuses = []
            answers = []
            peak = 0.0
            if healthy:
                with httpx.Client(timeout=120) as client:
                    sid = client.post(
                        base_url + "/sessions", headers=headers, json={}
                    ).json()["session_id"]
                    for _ in range(3):
                        resp = client.post(
                            base_url + "/chat",
                            headers=headers,
                            json={
                                "session_id": sid,
                                "request_id": str(uuid4()),
                                "message": "用一句话解释光合作用。",
                                "stream": False,
                            },
                        )
                        statuses.append(resp.status_code)
                        if resp.status_code == 200:
                            answers.append(resp.json().get("status"))
                        m = mem_usage_mib(name)
                        if m is not None:
                            peak = max(peak, m)
            info = docker_json(["inspect", name])[0]
            result["containers"][name] = {
                "observability": enabled,
                "memory_limit_mib": 512,
                "healthy": healthy,
                "http_statuses": statuses,
                "business_statuses": answers,
                "mem_peak_sampled_mib": peak,
                "oom_killed": info["State"]["OOMKilled"],
                "exit_code": info["State"]["ExitCode"],
            }
            run(["docker", "rm", "-f", name])

        with sink_lock:
            result["sink"] = dict(sink_stats)
        result["passed"] = bool(
            result["containers"]["worker"]["document_status"] == "ready"
            and not result["containers"]["worker"]["oom_killed"]
            and result["containers"][api_off]["healthy"]
            and result["containers"][api_on]["healthy"]
            and result["containers"][api_off]["http_statuses"]
            and all(s == 200 for s in result["containers"][api_off]["http_statuses"])
            and result["containers"][api_on]["http_statuses"]
            and all(s == 200 for s in result["containers"][api_on]["http_statuses"])
            and not result["containers"][api_off]["oom_killed"]
            and not result["containers"][api_on]["oom_killed"]
        )
        try:
            lib.engine.dispose()
        except Exception:
            pass
    except Exception as exc:
        result["passed"] = False
        result["error"] = {"type": type(exc).__name__, "detail": str(exc)[:400]}
    finally:
        cleanup()
        sink.shutdown()
        try:
            from sqlalchemy import create_engine, text

            admin = create_engine(
                f"postgresql+psycopg://postgres:smokepass@127.0.0.1:{pg_port}/postgres",
                isolation_level="AUTOCOMMIT",
            )
            with admin.connect() as conn:
                conn.execute(
                    text("DROP DATABASE IF EXISTS growagent_smoke WITH (FORCE)")
                )
            admin.dispose()
        except Exception:
            pass
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
