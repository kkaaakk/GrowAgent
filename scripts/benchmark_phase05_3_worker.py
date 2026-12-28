"""Phase 05.3 Worker benchmark on the production supervisor path.

Groups: A observability OFF, B Phase 05.2 implementation (worktree), C Phase
05.3 implementation.  Each group runs the real `python -m por.rag.worker serve`
supervisor (one persistent observability client in C's supervisor, per-task
child streaming) against an isolated loopback PostgreSQL database.  Local
parsing/chunking, PostgreSQL and process isolation are real; embedding/vector
writes use fixed-latency local fakes and ParseX/OCR types use a controlled
parser fixture (labelled controlled_mock) so external network variance is
excluded.  B/C export to a local OTLP sink that decodes span metadata.
"""

from __future__ import annotations

import argparse
import ctypes
import gzip
import hashlib
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
BASELINE_COMMIT = "9a0ee722c37e92290a5fc7e6302137b0c8eddf0d"


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return round(values[0], 3)
    return round(statistics.quantiles(values, n=100, method="inclusive")[p - 1], 3)


def process_memory_mb(pid: int) -> tuple[float | None, float | None]:
    try:
        if os.name == "nt":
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
    try:
        if os.name == "nt":
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [
                wintypes.DWORD,
                wintypes.BOOL,
                wintypes.DWORD,
            ]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x0400, False, pid)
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
        return (int(fields[13]) + int(fields[14])) / os.sysconf("SC_CLK_TCK")
    except Exception:
        return None


_CHILD_LOCK = threading.Lock()
if os.name == "nt":
    from ctypes import wintypes as _wt

    class _PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", _wt.DWORD),
            ("cntUsage", _wt.DWORD),
            ("th32ProcessID", _wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", _wt.DWORD),
            ("cntThreads", _wt.DWORD),
            ("th32ParentProcessID", _wt.DWORD),
            ("pcPriClassBase", _wt.LONG),
            ("dwFlags", _wt.DWORD),
            ("szExeFile", _wt.WCHAR * 260),
        ]

    _k32 = ctypes.windll.kernel32
    _k32.CreateToolhelp32Snapshot.argtypes = [_wt.DWORD, _wt.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = _wt.HANDLE
    _k32.Process32FirstW.argtypes = [_wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32)]
    _k32.Process32NextW.argtypes = [_wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32)]
    _k32.CloseHandle.argtypes = [_wt.HANDLE]


def child_pids(parent_pid: int) -> list[int]:
    if os.name == "nt":
        with _CHILD_LOCK:
            snap = _k32.CreateToolhelp32Snapshot(0x00000002, 0)
            if snap in (0, -1):
                return []
            result: list[int] = []
            try:
                entry = _PROCESSENTRY32()
                entry.dwSize = ctypes.sizeof(_PROCESSENTRY32)
                ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
                while ok:
                    if entry.th32ParentProcessID == parent_pid:
                        result.append(int(entry.th32ProcessID))
                    ok = _k32.Process32NextW(snap, ctypes.byref(entry))
            finally:
                _k32.CloseHandle(snap)
            return result
    try:
        result = []
        for item in Path("/proc").iterdir():
            if not item.name.isdigit():
                continue
            try:
                text = (item / "status").read_text(encoding="utf-8")
            except OSError:
                continue
            for line in text.splitlines():
                if line.startswith("PPid:"):
                    if int(line.split()[1]) == parent_pid:
                        result.append(int(item.name))
                    break
        return result
    except Exception:
        return []


def otlp_sink():
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
        ExportTraceServiceResponse,
    )

    response_body = ExportTraceServiceResponse().SerializeToString()
    lock = threading.Lock()
    stats: dict = {"requests": 0, "bytes": 0, "spans": 0, "failed": 0, "records": []}

    def decode_attrs(span):
        attrs: dict = {}
        for kv in span.attributes:
            key = kv.key
            value = kv.value
            raw = None
            if value.HasField("string_value"):
                raw = value.string_value
            elif value.HasField("int_value"):
                raw = value.int_value
            elif value.HasField("bool_value"):
                raw = value.bool_value
            elif value.HasField("double_value"):
                raw = value.double_value
            if key.startswith(("langfuse.observation.metadata.", "langfuse.trace.metadata.")):
                meta_key = key.split("metadata.", 1)[1]
                try:
                    attrs[meta_key] = json.loads(raw) if isinstance(raw, str) else raw
                except (TypeError, ValueError):
                    attrs[meta_key] = raw
            else:
                attrs[key] = raw
        return attrs

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("content-length", 0) or 0)
            raw = self.rfile.read(max(0, length))
            payload = raw
            if (self.headers.get("content-encoding") or "").lower() == "gzip":
                try:
                    payload = gzip.decompress(raw)
                except Exception:
                    payload = raw
            parsed = 0
            records = []
            try:
                req = ExportTraceServiceRequest()
                req.ParseFromString(payload)
                for rs in req.resource_spans:
                    for ss in rs.scope_spans:
                        for sp in ss.spans:
                            parsed += 1
                            records.append(
                                {
                                    "name": sp.name,
                                    "trace_id": sp.trace_id.hex(),
                                    "span_id": sp.span_id.hex(),
                                    "parent_span_id": sp.parent_span_id.hex(),
                                    "attrs": decode_attrs(sp),
                                }
                            )
            except Exception:
                with lock:
                    stats["failed"] += 1
            with lock:
                stats["requests"] += 1
                stats["bytes"] += length
                stats["spans"] += parsed
                stats["records"].extend(records)
            self.send_response(200)
            self.send_header("content-type", "application/x-protobuf")
            self.send_header("content-length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", stats, lock


def ensure_baseline(commit: str) -> Path:
    worktree = ROOT / ".tmp" / f"wtp053_{commit[:8]}"
    if not (worktree / "src" / "por").is_dir():
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(worktree), commit],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
    return worktree


def _simple_pdf(text: str) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{index} 0 obj\n".encode())
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode())
    out.extend(
        b"trailer\n<< /Size "
        + str(len(objects) + 1).encode()
        + b" /Root 1 0 R >>\nstartxref\n"
        + str(xref_pos).encode()
        + b"\n%%EOF\n"
    )
    return bytes(out)


SITECUSTOMIZE = r'''
import os, time
import numpy as np
import por.rag.embedding as emb
import por.rag.milvus as milvus
import por.rag.parsing as parsing

class FakeEmbedder:
    def encode_documents(self, texts):
        time.sleep(float(os.environ.get("BENCH_EMBED_DELAY_MS", "4")) / 1000)
        return np.ones((len(texts), 1024), dtype=np.float32)

class FakeIndex:
    def ensure_collection(self, create=True):
        return self
    def upsert_document(self, user_id, document_id, file_type, chunks, vectors):
        time.sleep(float(os.environ.get("BENCH_INDEX_DELAY_MS", "4")) / 1000)
        marker = os.environ.get("BENCH_FAIL_ONCE_FILE", "")
        if marker and os.path.exists(marker):
            try:
                os.unlink(marker)
            except OSError:
                pass
            raise RuntimeError("CONTROLLED_TRANSIENT_UPSERT")
        return {"chunk_count": len(chunks), "elapsed_ms": 1.0, "collection": "bench"}
    def delete_document(self, *a, **k):
        return None

emb.embedder = lambda settings: FakeEmbedder()
milvus.index = lambda settings: FakeIndex()

_orig_parse = parsing.parse_document

def _fake_parse(path, file_type, settings, **kwargs):
    metrics = kwargs.get("metrics")
    name = os.path.basename(str(path)).lower()
    forced = None
    if file_type in ("png", "jpg", "jpeg"):
        forced = ("parsex", "image_ocr_required")
    elif file_type == "pdf" and "mixed" in name:
        forced = ("parsex", "pdf_image_may_contain_content")
    if forced:
        text = ("Controlled ParseX fixture content budget 486 million. " * 8).strip()
        seg = [{
            "index": 0, "text": text, "char_start": 0, "char_end": len(text),
            "locator": {"page": 1}, "item_type": "TextItem", "item_ref": "",
            "heading_path": [],
        }]
        if metrics is not None:
            metrics.update({
                "parse_route": forced[0],
                "parsex_reason": forced[1],
                "parsex_polls": 1,
                "parsex_poll_ms": 1200.0,
            })
        return {
            "text": text, "segments": seg, "docling": None,
            "method": "parsex", "anomalies": [],
        }
    return _orig_parse(path, file_type, settings, **kwargs)

parsing.parse_document = _fake_parse
'''


class ChildWatcher(threading.Thread):
    def __init__(self, parent_pid: int):
        super().__init__(daemon=True)
        self.parent_pid = parent_pid
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.active: dict[int, dict] = {}
        self.completed: list[dict] = []

    def reset(self) -> None:
        with self._lock:
            self.completed.clear()

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self.completed]

    def wait_child(self, min_count: int = 1, timeout: float = 30.0) -> None:
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            with self._lock:
                if len(self.completed) >= min_count:
                    return
            time.sleep(0.05)

    def run(self) -> None:
        while not self._stop.is_set():
            now = time.perf_counter()
            children = child_pids(self.parent_pid)
            with self._lock:
                for pid in children:
                    if pid not in self.active:
                        rss, peak = process_memory_mb(pid)
                        cpu = process_cpu_seconds(pid)
                        self.active[pid] = {
                            "pid": pid,
                            "spawn": now,
                            "last_seen": now,
                            "rss_mib": rss,
                            "peak_rss_mib": peak or rss or 0.0,
                            "cpu_start": cpu,
                            "cpu_last": cpu,
                        }
                    else:
                        item = self.active[pid]
                        rss, peak = process_memory_mb(pid)
                        if rss is not None:
                            item["rss_mib"] = rss
                        if peak is not None:
                            item["peak_rss_mib"] = max(item["peak_rss_mib"], peak)
                        cpu = process_cpu_seconds(pid)
                        if cpu is not None:
                            item["cpu_last"] = cpu
                        item["last_seen"] = now
                alive = set(children)
                for pid in list(self.active):
                    if pid not in alive:
                        item = self.active.pop(pid)
                        item["end"] = now
                        item["lifetime_ms"] = round((now - item["spawn"]) * 1000, 1)
                        if (
                            item.get("cpu_start") is not None
                            and item.get("cpu_last") is not None
                        ):
                            item["cpu_ms"] = round(
                                (item["cpu_last"] - item["cpu_start"]) * 1000, 1
                            )
                        self.completed.append(item)
            time.sleep(0.02)

    def stop(self) -> None:
        self._stop.set()


def terminate_tree(proc: subprocess.Popen) -> None:
    """Terminate a supervisor and all descendants (Windows venv launcher adds a level)."""
    try:
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=20,
                )
            else:
                proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url")
    parser.add_argument("--iterations", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--baseline-commit", default=BASELINE_COMMIT)
    parser.add_argument("--multi-only", action="store_true")
    parser.add_argument(
        "--output",
        default="experiments/phase05_3_observability/worker_benchmark.json",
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
    db_name = "grow_wbench53_" + uuid4().hex[:10]
    admin = create_engine(base_db_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    db_url = base_db_url.set(database=db_name).render_as_string(hide_password=False)
    base_tmp = ROOT / ".tmp" / f"wbench53_{uuid4().hex[:8]}"
    base_tmp.mkdir(parents=True, exist_ok=True)
    site_dir = base_tmp / "site"
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
    workspace = base_tmp / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)

    env_common = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("LANGFUSE_") and not key.startswith("OBSERVABILITY_")
    }
    env_common.update(
        {
            "PYTHONPATH": str(site_dir) + os.pathsep,
            "POR_WORKSPACE_DIR": str(workspace),
            "POR_KNOWLEDGE_STORAGE_DIR": str(base_tmp / "seed"),
            "POR_ENABLE_RAG": "true",
            "POR_RAG_MODE": "cloud",
            "POR_RAG_COLLECTION": "ga_v4_wbench53_" + uuid4().hex[:8],
            "POR_RAG_MILVUS_URI": "https://fixture.invalid",
            "POR_RAG_MILVUS_TOKEN": "fixture-token",
            "POR_RAG_ANALYZER": "chinese",
            "POR_RAG_INDEX_TYPE": "AUTOINDEX",
            "POR_RAG_RETRIES": "1",
            "POR_RAG_TASK_TIMEOUT": "120",
            "POR_WORKER_HEARTBEAT": str(base_tmp / "heartbeat"),
            "BENCH_EMBED_DELAY_MS": "4",
            "BENCH_INDEX_DELAY_MS": "4",
            "OPENAI_AGENTS_DISABLE_TRACING": "1",
        }
    )
    os.environ.update(
        {
            "POR_DATABASE_URL": db_url,
            "POR_WORKSPACE_DIR": str(workspace),
            "POR_ENABLE_RAG": "true",
            "POR_RAG_MODE": "cloud",
            "POR_RAG_COLLECTION": env_common["POR_RAG_COLLECTION"],
            "POR_RAG_MILVUS_URI": "https://fixture.invalid",
            "POR_RAG_MILVUS_TOKEN": "fixture-token",
            "POR_RAG_ANALYZER": "chinese",
            "POR_RAG_INDEX_TYPE": "AUTOINDEX",
            "POR_RAG_RETRIES": "1",
        }
    )
    from por import observability
    from por.config import Settings
    from por.data_platform.documents import KnowledgeDocuments

    lib = KnowledgeDocuments.from_env(Settings.from_env())
    lib.prepare()

    groups = {"A_off": ROOT, "B_p052": baseline_root, "C_p053": ROOT}
    sinks: dict[str, tuple] = {}
    for group in ("B_p052", "C_p053"):
        sinks[group] = otlp_sink()

    def create_document(user_id: str, filename: str, file_type: str, body: bytes) -> tuple[str, str, str]:
        doc_id = "doc_" + uuid4().hex
        ext = Path(filename).suffix
        storage_name = uuid4().hex + ext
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
                    VALUES (:doc,:user,:title,'personal','personal','synthetic',
                     :fname,:ftype,:sp,:size,:sha,'{}'::jsonb,false,'pending')"""
                ),
                {
                    "doc": doc_id,
                    "user": user_id,
                    "title": "bench " + filename,
                    "fname": filename,
                    "ftype": file_type,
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
        return doc_id, observability.opaque_task(doc_id), storage_name

    def wait_status(user: str, doc_id: str, timeout: float = 60.0) -> tuple[dict, float]:
        started = time.perf_counter()
        while time.perf_counter() - started < timeout:
            status = lib.status(user, doc_id)
            if status.get("status") in {"ready", "failed"}:
                return status, (time.perf_counter() - started) * 1000
            time.sleep(0.05)
        return lib.status(user, doc_id), timeout * 1000

    def wait_root(group: str, task_hash: str, timeout: float = 12.0) -> list[dict]:
        if group == "A_off":
            return []
        _, _url, stats, lock = sinks[group]
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            with lock:
                records = [
                    r
                    for r in stats["records"]
                    if r["name"] == "rag.task"
                    and r["attrs"].get("taskHash") == task_hash
                ]
            if records:
                return records
            time.sleep(0.1)
        return []

    def traces_for(group: str, task_hash: str) -> list[dict]:
        if group == "A_off":
            return []
        _, _url, stats, lock = sinks[group]
        with lock:
            records = list(stats["records"])
        roots = [
            r
            for r in records
            if r["name"] == "rag.task" and r["attrs"].get("taskHash") == task_hash
        ]
        out = []
        for root in sorted(roots, key=lambda r: int(r["attrs"].get("attemptNumber") or 0)):
            obs = [r for r in records if r["trace_id"] == root["trace_id"]]
            out.append({"root": root, "observations": obs})
        return out

    def summary_for(samples: list[dict]) -> dict:
        if not samples:
            return {"count": 0}
        keys = [
            "child_lifetime_ms",
            "child_peak_rss_mib",
            "child_cpu_ms",
            "trace_duration_ms",
            "upload_to_ready_ms",
            "parse_ms",
            "chunk_ms",
            "embed_ms",
            "index_ms",
        ]
        result = {"count": len(samples)}
        for key in keys:
            values = [s[key] for s in samples if isinstance(s.get(key), (int, float))]
            if values:
                result[key + "_p50"] = percentile(values, 50)
                result[key + "_max"] = round(max(values), 3)
                result[key + "_mean"] = round(statistics.fmean(values), 3)
        result["success_rate"] = round(
            sum(1 for s in samples if s.get("ok")) / len(samples), 3
        )
        result["observations_per_document"] = round(
            statistics.fmean([s.get("observation_count", 0) for s in samples]), 2
        )
        result["bytes_per_document"] = round(
            statistics.fmean([s.get("bytes", 0) for s in samples]), 2
        )
        return result

    result: dict = {
        "iterations": args.iterations,
        "warmup": args.warmup,
        "service_delay_ms": 4,
        "controlled_mock_note": (
            "embedding/vector writes use fixed 4ms local fakes; PNG/混合PDF parse "
            "uses controlled parser fixture; TXT/MD/文字PDF parse and PostgreSQL are real"
        ),
        "groups": {},
    }
    payloads = {
        "txt": ("note.txt", "txt", b"Phase 053 worker benchmark fixed content.\n\nSecond paragraph for chunking."),
        "md": ("note.md", "md", b"# Heading\n\nPhase 053 markdown benchmark paragraph with enough meaningful text.\n\n- item one\n- item two\n"),
        "pdf_text": ("text.pdf", "pdf", _simple_pdf("Phase 053 worker benchmark PDF text content budget 486 million.")),
        "png_ocr_mock": ("scan.png", "png", b"\x89PNG\r\n\x1a\nsynthetic image placeholder"),
        "pdf_mixed_mock": ("mixed.pdf", "pdf", _simple_pdf("mixed image placeholder")),
    }
    procs: dict[str, subprocess.Popen] = {}
    watchers: dict[str, ChildWatcher] = {}
    try:
        for group, source_root in groups.items():
            env = dict(env_common)
            env["PYTHONPATH"] = str(site_dir) + os.pathsep + str(source_root / "src")
            env["POR_DATABASE_URL"] = db_url
            if group == "A_off":
                env["OBSERVABILITY_ENABLED"] = "false"
            else:
                env.update(
                    {
                        "OBSERVABILITY_ENABLED": "true",
                        "LANGFUSE_PUBLIC_KEY": "pk-bench-local",
                        "LANGFUSE_SECRET_KEY": "sk-bench-local",
                        "LANGFUSE_BASE_URL": sinks[group][1],
                        "LANGFUSE_TRACING_ENVIRONMENT": "phase05-3-wbench",
                        "LANGFUSE_TIMEOUT": "5",
                        "OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS": "5",
                    }
                )
            fail_marker = base_tmp / f"fail_once_{group}"
            env["BENCH_FAIL_ONCE_FILE"] = str(fail_marker)
            proc = subprocess.Popen(
                [sys.executable, "-m", "por.rag.worker", "serve"],
                cwd=str(source_root),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            procs[group] = proc
            watcher = ChildWatcher(proc.pid)
            watcher.start()
            watchers[group] = watcher
            hb = Path(env["POR_WORKER_HEARTBEAT"])
            deadline = time.perf_counter() + 20
            while time.perf_counter() < deadline and not hb.exists():
                if proc.poll() is not None:
                    raise RuntimeError(f"{group} exited early")
                time.sleep(0.1)
            time.sleep(3.0)  # supervisor collector init (warm-up excluded)
            supervisor_pid = proc.pid
            if os.name == "nt":
                direct = child_pids(proc.pid)
                if direct:
                    supervisor_pid = direct[0]
            watcher.parent_pid = supervisor_pid
            group_started = time.perf_counter()
            parent_idle_rss, _ = process_memory_mb(supervisor_pid)
            parent_cpu_start = process_cpu_seconds(supervisor_pid)
            sink_before = {}
            if group in sinks:
                stats = sinks[group][2]
                lock = sinks[group][3]
                with lock:
                    sink_before = {
                        "requests": stats["requests"],
                        "bytes": stats["bytes"],
                        "spans": stats["spans"],
                        "records": len(stats["records"]),
                    }
            group_samples: dict[str, list[dict]] = {
                "txt": [], "md": [], "pdf_text": [], "png_ocr_mock": [],
                "pdf_mixed_mock": [], "multi_queue": [], "retry": [],
            }
            pending_traces: list[dict] = []
            parent_rss_after_tasks: list[float] = []

            def wait_child_done(timeout: float = 2.0) -> dict:
                deadline = time.perf_counter() + timeout
                while time.perf_counter() < deadline:
                    snap = watcher.snapshot()
                    if snap:
                        return snap[-1]
                    time.sleep(0.02)
                snap = watcher.snapshot()
                return snap[-1] if snap else {}

            def run_one(kind: str, user: str) -> dict:
                filename, ftype, body = payloads[kind]
                watcher.reset()
                doc_id, task_hash, storage_name = create_document(user, filename, ftype, body)
                status, wait_ms = wait_status(user, doc_id)
                child = wait_child_done()
                upload_ms = None
                if status.get("indexed_at") is not None:
                    row = lib.get(user, doc_id)
                    created = row.get("created_at")
                    indexed = status.get("indexed_at")
                    if created is not None and indexed is not None:
                        upload_ms = max(0.0, (indexed - created).total_seconds() * 1000)
                sample = {
                    "ok": status.get("status") == "ready",
                    "status": status.get("status"),
                    "doc_id": doc_id,
                    "task_hash": task_hash,
                    "child_lifetime_ms": child.get("lifetime_ms"),
                    "child_peak_rss_mib": child.get("peak_rss_mib"),
                    "child_cpu_ms": child.get("cpu_ms"),
                    "upload_to_ready_ms": upload_ms,
                    "parse_method": None,
                    "parse_route": None,
                    "trace_duration_ms": None,
                    "parse_ms": None,
                    "chunk_ms": None,
                    "embed_ms": None,
                    "index_ms": None,
                    "observation_count": 0,
                    "observation_names": [],
                    "trace_status": None,
                    "failure_stage": None,
                    "attempts": 0,
                }
                pending_traces.append(
                    {"kind": kind, "sample": sample, "task_hash": task_hash, "group": group}
                )
                return sample

            # Warmup
            if not args.multi_only:
                for index in range(args.warmup):
                    run_one("txt", f"warm-{group}")
                # Measured single-document cases
                for kind in (
                    "txt", "md", "pdf_text", "png_ocr_mock", "pdf_mixed_mock"
                ):
                    for index in range(args.iterations):
                        sample = run_one(kind, f"u-{group}-{kind}-{index}")
                        group_samples[kind].append(sample)
                        rss, _ = process_memory_mb(supervisor_pid)
                        if rss is not None:
                            parent_rss_after_tasks.append(rss)
            # Multi-document queue: 3 docs created back-to-back
            watcher.reset()
            multi_start = time.perf_counter()
            multi_docs = []
            user_multi = f"multi-{group}"
            for index in range(3):
                filename, ftype, body = payloads["txt"]
                doc_id, task_hash, _ = create_document(
                    user_multi,
                    f"{index}_{filename}",
                    ftype,
                    body + f" #{index}".encode(),
                )
                multi_docs.append((doc_id, task_hash))
            multi_statuses = []
            multi_upload_ms = []
            for doc_id, task_hash in multi_docs:
                status, _ = wait_status(user_multi, doc_id, timeout=60)
                multi_statuses.append(status.get("status") == "ready")
                if status.get("indexed_at") is not None:
                    row = lib.get(user_multi, doc_id)
                    created = row.get("created_at")
                    indexed = status.get("indexed_at")
                    if created is not None and indexed is not None:
                        multi_upload_ms.append(
                            round(max(0.0, (indexed - created).total_seconds() * 1000), 1)
                        )
            multi_wall = (time.perf_counter() - multi_start) * 1000
            group_samples["multi_queue"].append(
                {
                    "ok": all(multi_statuses),
                    "wall_ms": round(multi_wall, 1),
                    "per_doc_upload_to_ready_ms": multi_upload_ms,
                    "throughput_docs_per_min": round(3 / (multi_wall / 60000), 2),
                    "all_ready": all(multi_statuses),
                    "children": watcher.snapshot(),
                }
            )
            # Failure/retry scenario
            if not args.multi_only:
                fail_marker.write_text("fail-once", encoding="utf-8")
                retry_user = f"retry-{group}"
                watcher.reset()
                retry_doc, retry_hash, _ = create_document(
                    retry_user,
                    "retry.txt",
                    "txt",
                    b"Phase 053 retry benchmark content.",
                )
                retry_status, _ = wait_status(retry_user, retry_doc, timeout=60)
                pending_traces.append(
                    {
                        "kind": "retry",
                        "sample": {
                            "ok": retry_status.get("status") == "ready",
                            "status": retry_status.get("status"),
                        },
                        "task_hash": retry_hash,
                        "group": group,
                    }
                )
                retry_summary = {
                    "ok": retry_status.get("status") == "ready",
                    "status": retry_status.get("status"),
                    "doc_id": retry_doc,
                    "task_hash": retry_hash,
                    "trace_count": 0,
                    "trace_statuses": [],
                    "attempt_numbers": [],
                    "same_task_hash": True,
                    "distinct_trace_ids": True,
                }
                group_samples["retry"].append(retry_summary)

            time.sleep(6.5)  # final OTLP batch flush window
            # Resolve every deferred sample against the sink after the final batch.
            for item in pending_traces:
                if item["group"] == "A_off":
                    continue
                traces = traces_for(item["group"], item["task_hash"])
                if item["kind"] == "retry":
                    retry_summary = group_samples["retry"][0]
                    retry_summary["trace_count"] = len(traces)
                    retry_summary["trace_statuses"] = sorted(
                        str(t["root"]["attrs"].get("status")) for t in traces
                    )
                    retry_summary["attempt_numbers"] = sorted(
                        int(t["root"]["attrs"].get("attemptNumber") or 0)
                        for t in traces
                    )
                    retry_summary["same_task_hash"] = len(
                        {t["root"]["attrs"].get("taskHash") for t in traces}
                    ) <= 1
                    retry_summary["distinct_trace_ids"] = len(
                        {t["root"]["trace_id"] for t in traces}
                    ) == len(traces)
                    continue
                sample = item["sample"]
                sample["attempts"] = len(traces)
                if not traces:
                    continue
                # use latest attempt (retries not expected for single docs)
                root = traces[-1]["root"]
                attrs = root.get("attrs", {})
                obs_names = [o["name"] for o in traces[-1]["observations"]]
                sample.update(
                    {
                        "trace_duration_ms": attrs.get("durationMs"),
                        "parse_ms": attrs.get("parseMs"),
                        "chunk_ms": attrs.get("chunkMs"),
                        "embed_ms": attrs.get("embedMs"),
                        "index_ms": attrs.get("indexMs"),
                        "observation_count": len(obs_names),
                        "observation_names": sorted(obs_names),
                        "trace_status": attrs.get("status"),
                        "failure_stage": attrs.get("failureStage"),
                        "parse_method": attrs.get("parseMethod"),
                        "parse_route": attrs.get("parseRoute"),
                    }
                )
            parent_end_rss, _ = process_memory_mb(supervisor_pid)
            parent_cpu_end = process_cpu_seconds(supervisor_pid)
            sink_after = {}
            if group in sinks:
                stats = sinks[group][2]
                lock = sinks[group][3]
                with lock:
                    sink_after = {
                        "requests": stats["requests"],
                        "bytes": stats["bytes"],
                        "spans": stats["spans"],
                        "records": len(stats["records"]),
                    }
            terminate_tree(proc)
            watcher.stop()
            # temp file cleanup check
            leftovers = []
            for path in workspace.rglob("*"):
                if path.is_file() and path.suffix == ".tmp":
                    leftovers.append(path.name)
            with lib.engine.connect() as conn:
                pending_temp = conn.execute(
                    text("SELECT count(*) FROM por_app.rag_temp_files WHERE cleaned_at IS NULL")
                ).scalar()
            summary = {
                "single_document": {
                    kind: summary_for(group_samples[kind])
                    for kind in ("txt", "md", "pdf_text", "png_ocr_mock", "pdf_mixed_mock")
                },
                "multi_queue": group_samples["multi_queue"],
                "retry": group_samples["retry"],
                "parent_idle_rss_mib": parent_idle_rss,
                "parent_end_rss_mib": parent_end_rss,
                "parent_rss_after_task_p50_mib": percentile(parent_rss_after_tasks, 50),
                "parent_rss_after_task_max_mib": max(parent_rss_after_tasks)
                if parent_rss_after_tasks
                else None,
                "parent_cpu_ms_total": (
                    round((parent_cpu_end - parent_cpu_start) * 1000, 1)
                    if parent_cpu_start is not None and parent_cpu_end is not None
                    else None
                ),
                "temp_files": {
                    "workspace_leftovers": leftovers,
                    "pending_rag_temp_files": pending_temp,
                },
                "total_group_seconds": round(time.perf_counter() - group_started, 1),
            }
            if group in sinks:
                upload = {
                    "requests": sink_after["requests"] - sink_before.get("requests", 0),
                    "bytes": sink_after["bytes"] - sink_before.get("bytes", 0),
                    "spans": sink_after["spans"] - sink_before.get("spans", 0),
                }
                doc_count = sum(
                    1
                    for kind in ("txt", "md", "pdf_text", "png_ocr_mock", "pdf_mixed_mock")
                    for s in group_samples[kind]
                ) + 3 + args.warmup + 1
                upload["document_count"] = doc_count
                upload["bytes_per_document"] = round(upload["bytes"] / max(1, doc_count), 2)
                upload["spans_per_document"] = round(upload["spans"] / max(1, doc_count), 2)
                summary["upload"] = upload
            result["groups"][group] = summary
            print(f"[bench] {group} done in {summary['total_group_seconds']}s", flush=True)
    finally:
        for watcher in watchers.values():
            watcher.stop()
        for proc in procs.values():
            if proc.poll() is None:
                terminate_tree(proc)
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
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    for item in sorted(base_tmp.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        try:
            if item.is_file() or item.is_symlink():
                item.unlink()
            elif item.is_dir():
                item.rmdir()
        except OSError:
            pass
    try:
        base_tmp.rmdir()
    except OSError:
        pass
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
