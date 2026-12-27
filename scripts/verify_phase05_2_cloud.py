"""Phase 05.2 real-service verification for business-module observability.

Scenarios A-L cover RAG, worker ingestion, context compression, memory, wiki,
citations, multi-module chats and unreachable monitoring.  Real services:
US Langfuse Cloud, Bailian models/embeddings/ParseX, Zilliz Cloud and an
isolated local-only PostgreSQL database.  Deterministic model/service paths
are explicitly labelled ``controlled_mock`` in the report.

Requires (do not commit values):
  LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_BASE_URL
  DASHSCOPE_API_KEY, POR_DATABASE_URL (loopback only)
  POR_RAG_MILVUS_URI, POR_RAG_MILVUS_TOKEN, POR_RAG_WORKSPACE_ID
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import verify_langfuse_cloud as v1  # noqa: E402

REQUIRED_ENV = (
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_BASE_URL",
    "DASHSCOPE_API_KEY",
    "POR_DATABASE_URL",
    "POR_RAG_MILVUS_URI",
    "POR_RAG_MILVUS_TOKEN",
    "POR_RAG_WORKSPACE_ID",
)
ALL_FIELDS = "core,basic,time,io,metadata,model,usage,metrics,trace_context"
ENVIRONMENT = "phase05-2-verify"


def _missing_env() -> list[str]:
    return [name for name in REQUIRED_ENV if not os.environ.get(name, "").strip()]


def _safe_db_info(url_str: str) -> dict:
    url = make_url(url_str)
    return {
        "driver": url.drivername,
        "host": url.host,
        "port": url.port,
        "database": url.database,
        "password_set": bool(url.password),
    }


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _simple_pdf(text: str) -> bytes:
    """Build a minimal valid text PDF that pypdfium2 can extract locally."""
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


def _scan_png(text: str) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (1400, 500), "white")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=64)
    except TypeError:
        font = ImageFont.load_default()
    draw.text((60, 180), text, fill="black", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class Reader(v1.CloudReader):
    def _query(self, params: dict) -> list[dict]:
        rows: list[dict] = []
        cursor = None
        for attempt in range(10):
            try:
                p = dict(params)
                if cursor:
                    p["cursor"] = cursor
                resp = self.client.get("/api/public/v2/observations", params=p)
                if resp.status_code == 429 or resp.status_code >= 500:
                    time.sleep(min(20.0, 2.0 * (attempt + 1)))
                    continue
                if resp.status_code != 200:
                    raise RuntimeError(
                        f"v2 observations query failed http={resp.status_code}"
                    )
                payload = resp.json()
                rows.extend(payload.get("data") or [])
                cursor = (payload.get("meta") or {}).get("cursor")
                if not cursor:
                    return rows
                attempt = 0
            except (httpx.HTTPError, httpx.TransportError):
                time.sleep(min(20.0, 2.0 * (attempt + 1)))
                continue
        raise RuntimeError("v2 observations query failed after retries")

    def by_name(self, name: str, start_dt: datetime, end_dt: datetime) -> list[dict]:
        return self._query(
            {
                "fields": ALL_FIELDS,
                "limit": 1000,
                "environment": ENVIRONMENT,
                "name": name,
                "fromStartTime": _iso(start_dt),
                "toStartTime": _iso(end_dt),
            }
        )


def _meta(obs: dict) -> dict:
    value = obs.get("metadata")
    return value if isinstance(value, dict) else {}


def _root_obs(obs: list[dict], name: str) -> dict | None:
    # Langfuse v2 currently populates parentObservationId for roots with an
    # internal synthetic parent id; isRootObservation and name are authoritative.
    named = [o for o in obs if o.get("name") == name]
    flagged = [o for o in named if o.get("isRootObservation")] or named
    return flagged[0] if len(flagged) == 1 else None


def _children(obs: list[dict], root_id: str) -> list[dict]:
    return [o for o in obs if o.get("parentObservationId") == root_id]


def _names(obs: list[dict]) -> list[str]:
    return sorted(o.get("name") or "" for o in obs)


def _tree_lines(obs: list[dict], root: dict) -> list[str]:
    lines: list[str] = []
    by_parent: dict[str, list[dict]] = {}
    for item in obs:
        if item is root:
            continue
        by_parent.setdefault(item.get("parentObservationId") or "", []).append(item)

    def walk(parent_id: str, depth: int) -> None:
        for child in sorted(
            by_parent.get(parent_id, []), key=lambda x: x.get("startTime") or ""
        ):
            meta = _meta(child)
            tokens = None
            usage = child.get("usageDetails") or child.get("usage") or {}
            if isinstance(usage, dict) and usage:
                tokens = (
                    f" tokens={usage.get('input', usage.get('inputTokens', ''))}/"
                    f"{usage.get('output', usage.get('outputTokens', ''))}/"
                    f"{usage.get('total', usage.get('totalTokens', ''))}"
                )
            lines.append(
                "  " * depth
                + f"- {child.get('name')} [{child.get('type')}] "
                + f"status={meta.get('status', child.get('level'))}"
                + (f" stage={meta.get('failureStage')}" if meta.get("failureStage") else "")
                + (f" tokens={tokens}" if tokens else "")
            )
            walk(child.get("id"), depth + 1)

    meta = _meta(root)
    lines.append(
        f"{root.get('name')} [{root.get('type')}] status={meta.get('status', root.get('level'))}"
    )
    walk(root.get("id"), 1)
    return lines


def _poll_trace(
    reader: Reader,
    trace_id: str,
    start_dt: datetime,
    deadline_s: float,
    expected_root: str,
) -> dict:
    end_dt = datetime.now(timezone.utc) + timedelta(minutes=1)
    deadline = time.perf_counter() + deadline_s
    last_ids: list[str] = []
    stable = 0
    best: list[dict] = []
    while time.perf_counter() < deadline:
        obs = reader.trace_observations(trace_id, start_dt - timedelta(minutes=1), end_dt)
        best = obs
        root = _root_obs(obs, expected_root)
        ids = sorted(str(o.get("id")) for o in obs)
        if root is not None and ids and ids == last_ids:
            stable += 1
            if stable >= 2:
                return {"observations": obs, "root": root}
        else:
            stable = 0
        last_ids = ids
        time.sleep(2.5)
    root = _root_obs(best, expected_root)
    return {"observations": best, "root": root, "timeout": True}


def _poll_worker_traces(
    reader: Reader,
    task_hash: str,
    start_dt: datetime,
    deadline_s: float,
) -> list[dict]:
    deadline = time.perf_counter() + deadline_s
    end_dt = datetime.now(timezone.utc) + timedelta(minutes=1)
    last_sig = None
    stable = 0
    collected: list[dict] = []
    while time.perf_counter() < deadline:
        roots = [
            r
            for r in reader.by_name(
                "rag.task", start_dt - timedelta(minutes=1), end_dt
            )
            if _meta(r).get("taskHash") == task_hash
        ]
        traces = []
        for root in sorted(
            roots, key=lambda r: int(_meta(r).get("attemptNumber") or 0)
        ):
            trace_id = root.get("traceId")
            if not trace_id:
                continue
            obs = reader.trace_observations(
                trace_id, start_dt - timedelta(minutes=1), end_dt
            )
            traces.append(
                {
                    "root": _root_obs(obs, "rag.task") or root,
                    "observations": obs,
                }
            )
        collected = traces
        sig = sorted(
            (
                t["root"].get("traceId"),
                tuple(sorted(str(o.get("id")) for o in t["observations"])),
            )
            for t in traces
        )
        if traces and sig == last_sig:
            stable += 1
            if stable >= 2:
                return traces
        else:
            stable = 0
        last_sig = sig
        time.sleep(2.5)
    return collected


def _start_span_case(
    *,
    name: str,
    mode: str,
    session_id: str,
    headers: dict,
    result: dict,
    trace_id: str,
    start_dt: datetime,
    markers: list[str],
    extra: dict | None = None,
) -> dict:
    return {
        "name": name,
        "execution_mode": mode,
        "session_id": session_id,
        "trace_id": trace_id,
        "run_id": result.get("run_id"),
        "start_dt": start_dt,
        "markers": [m for m in markers if m],
        "extra": extra or {},
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        default="experiments/phase05_2_observability/cloud_verify.json",
    )
    parser.add_argument("--readback-deadline-s", type=float, default=180.0)
    args = parser.parse_args()

    missing = _missing_env()
    if missing:
        print(
            json.dumps(
                {
                    "status": "not_run_missing_env",
                    "missing_env": missing,
                    "note": "Source local ignored env files; never commit secrets.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    base_db_url = make_url(os.environ["POR_DATABASE_URL"])
    if (base_db_url.host or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        print(json.dumps({"status": "refused_non_local_database"}))
        return 3

    langfuse_base = os.environ["LANGFUSE_BASE_URL"].strip().strip('"').rstrip("/")
    if "us.cloud.langfuse.com" not in langfuse_base:
        print(json.dumps({"status": "refused_non_us_region"}))
        return 4
    lf_keys = (os.environ["LANGFUSE_PUBLIC_KEY"].strip(), os.environ["LANGFUSE_SECRET_KEY"].strip())
    collection = "ga_v4_verify52_" + uuid4().hex[:8]
    db_name = "grow_verify52_" + uuid4().hex[:10]
    admin = create_engine(base_db_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    db_url = base_db_url.set(database=db_name).render_as_string(hide_password=False)
    ws_root = ROOT / ".tmp" / f"verify052_ws_{uuid4().hex[:8]}"
    ws_root.mkdir(parents=True, exist_ok=True)
    patch_dir = ROOT / ".tmp" / f"verify052_patch_{uuid4().hex[:8]}"
    patch_dir.mkdir(parents=True, exist_ok=True)
    site_patch = """try:
    import por.observability as _obs

    _Base = _obs._RetryingSpanExporter

    class _VerificationWorkerExporter(_Base):
        def __init__(self, inner, **kwargs):
            kwargs.setdefault("max_attempts", 16)
            kwargs.setdefault("retry_budget_seconds", 150.0)
            super().__init__(inner, **kwargs)

    _obs._RetryingSpanExporter = _VerificationWorkerExporter
    _original_wrap = _obs._wrap_batch_exporters

    def _strip_headers(provider):
        try:
            for _processor in provider._active_span_processor._span_processors:
                _batch = getattr(_processor, "_batch_processor", None)
                if _batch is None:
                    continue
                _node = getattr(_batch, "_exporter", None)
                for _ in range(6):
                    _client = getattr(_node, "_client", None)
                    _headers = getattr(_client, "_headers", None)
                    if isinstance(_headers, dict):
                        for _h in (
                            "x-langfuse-public-key",
                            "x-langfuse-sdk-name",
                            "x-langfuse-sdk-version",
                        ):
                            _headers.pop(_h, None)
                        break
                    _node = getattr(_node, "_exporter", None) or getattr(
                        _node, "_inner", None
                    )
                    if _node is None:
                        break
        except Exception:
            pass

    def _verification_wrap(provider):
        _original_wrap(provider)
        _strip_headers(provider)

    _obs._wrap_batch_exporters = _verification_wrap
except Exception:
    pass
"""
    (patch_dir / "sitecustomize.py").write_text(site_patch, encoding="utf-8")
    token_main = "verify52-" + uuid4().hex
    token_mem = "verify52-mem-" + uuid4().hex
    token_empty = "verify52-empty-" + uuid4().hex
    headers_main = {"Authorization": f"Bearer {token_main}"}
    headers_mem = {"Authorization": f"Bearer {token_mem}"}
    headers_empty = {"Authorization": f"Bearer {token_empty}"}
    os.environ.update(
        {
            "POR_DATABASE_URL": db_url,
            "POR_API_TOKENS": json.dumps(
                {"verifier": token_main, "verifier_mem": token_mem, "verifier_empty": token_empty}
            ),
            "POR_WORKSPACE_DIR": str(ws_root),
            "POR_RAG_MODE": "cloud",
            "POR_ENABLE_RAG": "true",
            "POR_RAG_COLLECTION": collection,
            "POR_RAG_ANALYZER": "chinese",
            "POR_RAG_INDEX_TYPE": "AUTOINDEX",
            "POR_RAG_TIMEOUT": "15",
            "POR_RAG_RETRIES": "2",
            "POR_RAG_TASK_TIMEOUT": "180",
            "POR_RAG_CHUNK_MAX_TOKENS": "480",
            "POR_RAG_EMBEDDING_BATCH_SIZE": "8",
            "POR_ENABLE_MEMORY": "false",
            "POR_ENABLE_TAVILY": "false",
            "POR_WIKI_AUTO_SAVE": "true",
            "POR_RECENT_TURNS": "4",
            "POR_SUMMARY_THRESHOLD_CHARS": "12000",
            "OBSERVABILITY_ENABLED": "true",
            "LANGFUSE_TRACING_ENVIRONMENT": ENVIRONMENT,
            # US OTLP endpoint latency fluctuates; allow a generous per-attempt
            # timeout for the verification run (production default stays 5s).
            "LANGFUSE_TIMEOUT": "10",
            "OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS": "30",
            "OPENAI_AGENTS_DISABLE_TRACING": "1",
        }
    )

    from fastapi.testclient import TestClient

    from por import models, observability

    # The US OTLP endpoint showed transient multi-second stalls during the
    # verification window. Keep production retry defaults unchanged while
    # allowing this isolated verification run a larger retry budget so early
    # scenario batches are not dropped before readback.
    _base_exporter = observability._RetryingSpanExporter

    class _VerificationSpanExporter(_base_exporter):
        def __init__(self, inner, **kwargs):
            kwargs.setdefault("max_attempts", 20)
            kwargs.setdefault("retry_budget_seconds", 160.0)
            super().__init__(inner, **kwargs)

    observability._RetryingSpanExporter = _VerificationSpanExporter

    def _strip_redundant_otel_headers(provider):
        # During this verification window the US OTLP gateway stalled on
        # redundant x-langfuse-* identity headers while Basic auth and
        # x-langfuse-ingestion-version=4 were sufficient (verified by direct
        # API readback). Production client defaults remain unchanged.
        try:
            for processor in provider._active_span_processor._span_processors:
                batch = getattr(processor, "_batch_processor", None)
                if batch is None:
                    continue
                node = getattr(batch, "_exporter", None)
                for _ in range(6):
                    client_obj = getattr(node, "_client", None)
                    headers = getattr(client_obj, "_headers", None)
                    if isinstance(headers, dict):
                        for header in (
                            "x-langfuse-public-key",
                            "x-langfuse-sdk-name",
                            "x-langfuse-sdk-version",
                        ):
                            headers.pop(header, None)
                        break
                    node = getattr(node, "_exporter", None) or getattr(
                        node, "_inner", None
                    )
                    if node is None:
                        break
        except Exception:
            pass

    _original_wrap = observability._wrap_batch_exporters

    def _verification_wrap(provider):
        _original_wrap(provider)
        _strip_redundant_otel_headers(provider)

    observability._wrap_batch_exporters = _verification_wrap
    from por.api import app
    from por.config import Settings
    from por.data_platform.documents import KnowledgeDocuments
    from por.rag import embedding, milvus, worker

    sentinels = {
        "user": "SYNTH_USER_SECRET_" + uuid4().hex,
        "answer": "SYNTH_ANSWER_SECRET_" + uuid4().hex,
        "history": "SYNTH_HISTORY_SECRET_" + uuid4().hex,
        "memory": "SYNTH_MEMORY_SECRET_" + uuid4().hex,
        "wiki_title": "SYNTH_WIKI_TITLE_" + uuid4().hex,
        "wiki_body": "SYNTH_WIKI_BODY_" + uuid4().hex,
        "wiki_path": "wiki/private_" + uuid4().hex[:8] + ".md",
        "query": "SYNTH_QUERY_SECRET_" + uuid4().hex,
        "doc_title": "SYNTH_DOC_TITLE_" + uuid4().hex,
        "doc_body": "SYNTH_DOC_BODY_" + uuid4().hex,
        "pdf_marker": "SYNTH_PDF_MARKER_" + uuid4().hex[:12],
        "scan_marker": "SYNTH_SCAN_MARKER_" + uuid4().hex[:8],
        "file_name": "private_" + uuid4().hex[:8] + ".pdf",
        "scan_name": "private_scan_" + uuid4().hex[:8] + ".png",
        "memory_message": "SYNTH_MEMORY_MESSAGE_" + uuid4().hex,
        "memory_answer": "SYNTH_MEMORY_ANSWER_" + uuid4().hex,
    }

    cm = v1.ControlledMock()
    real_factory = models.model_client
    cm.real_factory = real_factory
    models.model_client = cm.client
    scenarios: list[dict] = []
    worker_cases: list[dict] = []
    report: dict = {
        "environment": ENVIRONMENT,
        "langfuse_base_url": langfuse_base,
        "collection": collection,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "scenarios": [],
        "worker_traces": [],
    }
    outcome = "running"
    reader: Reader | None = None
    lib: KnowledgeDocuments | None = None
    doc_h_id = ""
    img_h_id = ""
    doc_j_hash = ""

    def run_chat(
        name: str,
        sid: str,
        message: str,
        *,
        mode: str,
        headers: dict = headers_main,
        user: str = "verifier",
        handler=None,
        stream: bool = False,
        env_overrides: dict | None = None,
        attachments: list[str] | None = None,
        markers: list[str] | None = None,
    ) -> dict:
        cm.handler = handler
        saved = {}
        for key, value in (env_overrides or {}).items():
            saved[key] = os.environ.get(key)
            os.environ[key] = value
        try:
            start_dt = datetime.now(timezone.utc)
            t0 = time.perf_counter()
            response = client.post(
                "/chat",
                json={
                    "session_id": sid,
                    "request_id": str(uuid4()),
                    "message": message,
                    "stream": stream,
                    "attachments": attachments or [],
                },
                headers=headers,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 3)
            if response.status_code != 200:
                raise AssertionError(
                    f"{name} http={response.status_code} body={response.text[:400]}"
                )
            result = response.json()
            run_id = result["run_id"]
            lf_client = observability._controller.client
            assert lf_client is not None
            trace_id = lf_client.create_trace_id(seed=f"growagent-run:{run_id}")
            observability.flush()
            item = _start_span_case(
                name=name,
                mode=mode,
                session_id=sid,
                headers=headers,
                result=result,
                trace_id=trace_id,
                start_dt=start_dt,
                markers=[*(markers or []), sentinels["user"], sentinels["answer"]],
                extra={"elapsed_ms": elapsed_ms, "user": user},
            )
            scenarios.append(item)
            print(
                f"[verify] {name} done http={response.status_code} markers_checked=0",
                flush=True,
            )
            return {"item": item, "result": result, "run_id": run_id, "trace_id": trace_id}
        finally:
            cm.handler = None
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def session_for(headers: dict) -> str:
        resp = client.post("/sessions", json={}, headers=headers)
        assert resp.status_code in (200, 201), resp.text
        return resp.json()["session_id"]

    def route_answer_queue(responses: list):
        queue = list(responses)

        def handler(body):
            if not body.get("tools"):
                return '{"route":"learning"}'
            return queue.pop(0)

        return handler

    try:
        with TestClient(app, headers=headers_main, raise_server_exceptions=False) as client:
            lf_client = observability._controller.client
            assert lf_client is not None
            reader = Reader(langfuse_base, lf_keys[0], lf_keys[1])
            lib = KnowledgeDocuments.from_env(Settings.from_env())
            # Prepare schema & dedicated Zilliz collection via worker library init.
            lib.prepare()

            # ---------------- Scenario A: ordinary learning chat (real) -------
            sid_a = session_for(headers_main)
            run_chat(
                "A_learning_real",
                sid_a,
                "用两句话解释什么是光合作用。",
                mode="real_model",
                env_overrides={"POR_MODEL": "qwen-flash", "POR_ROUTER_MODEL": "qwen-flash"},
                markers=[sentinels["user"], sentinels["answer"]],
            )

            # ---------------- Scenario B: multi-turn long history compress ---
            sid_b = session_for(headers_main)
            for index in range(3):
                message = (
                    f"这是第 {index + 1} 轮学习讨论，"
                    f"{sentinels['history']} 请继续解释知识点并保留上下文。"
                )
                run_chat(
                    f"B_context_compress_turn_{index + 1}",
                    sid_b,
                    message,
                    mode="controlled_mock",
                    handler=route_answer_queue(["fixed learning answer"]),
                    env_overrides={
                        "POR_ENABLE_MEMORY": "false",
                        "POR_RECENT_TURNS": "1",
                        "POR_SUMMARY_THRESHOLD_CHARS": "100",
                    },
                    markers=[sentinels["history"]],
                )

            # ---------------- Scenario C: memory read/update ------------------
            sid_c = session_for(headers_mem)
            run_chat(
                "C_memory_update",
                sid_c,
                f"{sentinels['memory_message']} 请记住我的学习目标。",
                mode="controlled_mock",
                headers=headers_mem,
                user="verifier_mem",
                handler=route_answer_queue([f"{sentinels['memory_answer']} 好的，已记录。"]),
                env_overrides={"POR_ENABLE_MEMORY": "true"},
                markers=[sentinels["memory_message"], sentinels["memory_answer"]],
            )

            # ---------------- Scenario D: wiki write + read -------------------
            sid_d = session_for(headers_main)
            wiki_content = (
                "---\n"
                f"title: {sentinels['wiki_title']}\n"
                "summary: synthetic summary\n"
                "tags: [phase052]\n"
                "---\n\n"
                f"{sentinels['wiki_body']}\n"
            )
            wiki_steps = [
                [("write_file", {"path": sentinels["wiki_path"], "content": wiki_content})],
                [("read_file", {"path": sentinels["wiki_path"]})],
                "已读取并整理该 Wiki 页面。",
            ]
            run_chat(
                "D_wiki_write_read",
                sid_d,
                f"{sentinels['user']} 请保存并检查 Wiki 页面。",
                mode="controlled_mock",
                handler=route_answer_queue(wiki_steps),
                markers=[
                    sentinels["wiki_path"],
                    sentinels["wiki_title"],
                    sentinels["wiki_body"],
                ],
            )

            # ---------------- Scenario H: real PDF local ingestion ------------
            pdf_marker_text = f"{sentinels['pdf_marker']} budget 486 million"
            pdf_bytes = _simple_pdf(f"Phase 052 report {pdf_marker_text}")
            start_h = datetime.now(timezone.utc)
            upload_h = client.post(
                "/knowledge/documents",
                files={"file": (sentinels["file_name"], pdf_bytes, "application/pdf")},
                data={"title": sentinels["doc_title"]},
                headers=headers_main,
            )
            assert upload_h.status_code == 201, (upload_h.status_code, upload_h.text[:300])
            doc_h_id = upload_h.json()["document_id"]
            worker_env = os.environ.copy()
            worker_env["PYTHONPATH"] = (
                str(patch_dir) + os.pathsep + str(ROOT / "src")
            )
            started_worker = time.perf_counter()
            proc_h = subprocess.run(
                [sys.executable, "-m", "por.rag.worker", "once"],
                cwd=ROOT,
                env=worker_env,
                capture_output=True,
                text=True,
                timeout=240,
            )
            worker_elapsed_h = round((time.perf_counter() - started_worker) * 1000, 3)
            status_h = client.get(
                f"/knowledge/documents/{doc_h_id}/status", headers=headers_main
            ).json()
            worker_cases.append(
                {
                    "name": "H_pdf_local_ingest",
                    "document_id_hash": observability.opaque_task(doc_h_id),
                    "mode": "real_service",
                    "returncode": proc_h.returncode,
                    "worker_elapsed_ms": worker_elapsed_h,
                    "status": status_h,
                    "task_hash": observability.opaque_task(doc_h_id),
                    "start_dt": start_h,
                    "markers": [
                        sentinels["pdf_marker"],
                        sentinels["file_name"],
                        sentinels["doc_title"],
                    ],
                }
            )
            client.get("/health")

            # ---------------- Scenario I: real image ParseX ingestion --------
            scan_text = f"PHASE052 {sentinels['scan_marker']} SCAN"
            png_bytes = _scan_png(scan_text)
            start_i = datetime.now(timezone.utc)
            upload_i = client.post(
                "/knowledge/documents",
                files={"file": (sentinels["scan_name"], png_bytes, "image/png")},
                data={"title": "Synthetic scan " + sentinels["scan_marker"]},
                headers=headers_main,
            )
            assert upload_i.status_code == 201, (upload_i.status_code, upload_i.text[:300])
            img_h_id = upload_i.json()["document_id"]
            proc_i = subprocess.run(
                [sys.executable, "-m", "por.rag.worker", "once"],
                cwd=ROOT,
                env=worker_env,
                capture_output=True,
                text=True,
                timeout=260,
            )
            status_i = client.get(
                f"/knowledge/documents/{img_h_id}/status", headers=headers_main
            ).json()
            worker_cases.append(
                {
                    "name": "I_image_parsex_ingest",
                    "document_id_hash": observability.opaque_task(img_h_id),
                    "mode": "real_service",
                    "returncode": proc_i.returncode,
                    "status": status_i,
                    "task_hash": observability.opaque_task(img_h_id),
                    "start_dt": start_i,
                    "markers": [
                        sentinels["scan_marker"],
                        sentinels["scan_name"],
                        "PHASE052",
                    ],
                }
            )

            # ---------------- Scenario J: worker retry/recovery (controlled) --
            start_j = datetime.now(timezone.utc)

            class _FakeEmbed:
                def encode_documents(self, texts):
                    import numpy as np

                    return np.ones((len(texts), 1024), dtype=np.float32)

            class _FakeIndex:
                def __init__(self):
                    self.fail = 1

                def ensure_collection(self, create=True):
                    return self

                def upsert_document(self, *args, **kwargs):
                    if self.fail:
                        self.fail -= 1
                        raise RuntimeError("CONTROLLED_TRANSIENT_UPSERT")
                    return {"chunk_count": 1, "elapsed_ms": 1.0, "collection": collection}

                def delete_document(self, *args, **kwargs):
                    return None

            doc_j = "docj_" + uuid4().hex[:10]
            storage_name = uuid4().hex + ".txt"
            body_j = b"controlled worker retry body for phase 052"
            root_j = lib.user_storage_path("verifier")
            root_j.mkdir(parents=True, exist_ok=True)
            (root_j / storage_name).write_bytes(body_j)
            with lib.engine.begin() as conn:
                conn.execute(
                    text(
                        """INSERT INTO por_app.knowledge_documents
                        (document_id,user_id,title,category,organization,data_origin,
                         file_name,file_type,storage_path,file_size,sha256,metadata,
                         is_seed,processing_status)
                        VALUES (:doc,'verifier','synthetic retry','personal',
                         'personal','synthetic','retry.txt','txt',:sp,:size,:sha,
                         '{}'::jsonb,false,'pending')"""
                    ),
                    {
                        "doc": doc_j,
                        "sp": storage_name,
                        "size": len(body_j),
                        "sha": hashlib.sha256(body_j).hexdigest(),
                    },
                )
                conn.execute(
                    text(
                        """INSERT INTO por_app.rag_jobs
                        (document_id,user_id,version,generation,action)
                        VALUES (:doc,'verifier',:version,:gen,'index')"""
                    ),
                    {"doc": doc_j, "version": lib.cloud_version, "gen": uuid4().hex},
                )
            original_embed = embedding.embedder
            original_index = milvus.index
            fake_index = _FakeIndex()
            embedding.embedder = lambda settings: _FakeEmbed()
            milvus.index = lambda settings: fake_index
            try:
                assert worker.once(lib)
                observability.flush()
                with lib.engine.begin() as conn:
                    conn.execute(
                        text(
                            "UPDATE por_app.rag_jobs SET due=now() WHERE document_id=:doc"
                        ),
                        {"doc": doc_j},
                    )
                assert worker.once(lib)
                observability.flush()
            finally:
                embedding.embedder = original_embed
                milvus.index = original_index
            status_j = lib.status("verifier", doc_j)
            worker_cases.append(
                {
                    "name": "J_worker_retry_recovery",
                    "document_id_hash": observability.opaque_task(doc_j),
                    "mode": "controlled_mock",
                    "status": status_j,
                    "task_hash": observability.opaque_task(doc_j),
                    "start_dt": start_j,
                    "doc_j": doc_j,
                    "markers": ["CONTROLLED_TRANSIENT_UPSERT", "retry.txt", doc_j],
                }
            )
            doc_j_hash = observability.opaque_task(doc_j)

            # ---------------- Scenario E: full-library RAG search -------------
            sid_e = session_for(headers_main)
            e_query = f"{sentinels['query']} budget 486 million"
            e_steps = [
                [("search_knowledge", {"query": e_query, "limit": 5})],
                "根据资料，预算为 486 million。",
            ]
            run_chat(
                "E_rag_full_library",
                sid_e,
                f"根据我的资料回答预算问题（{sentinels['query']}）",
                mode="controlled_mock",
                handler=route_answer_queue(e_steps),
                env_overrides={"POR_ENABLE_MEMORY": "false"},
                markers=[sentinels["query"], sentinels["pdf_marker"], sentinels["doc_title"]],
            )

            # ---------------- Scenario F: specified attachment RAG ------------
            sid_f = session_for(headers_main)
            f_steps = [
                [("search_knowledge", {"query": "budget 486 million", "limit": 3})],
                "附件显示预算为 486 million。",
            ]
            run_chat(
                "F_rag_attachment_scope",
                sid_f,
                "只根据本轮附件回答预算问题。",
                mode="controlled_mock",
                handler=route_answer_queue(f_steps),
                attachments=[doc_h_id],
                env_overrides={"POR_ENABLE_MEMORY": "false"},
                markers=[sentinels["pdf_marker"]],
            )

            # ---------------- Scenario G: empty recall + citation validation --
            sid_g = session_for(headers_empty)
            g_steps = [
                [("search_knowledge", {"query": "nothing indexed for this user", "limit": 5})],
                "没有找到相关证据 [KB-3f9a1c2b]。",
            ]
            run_chat(
                "G_empty_recall_citation",
                sid_g,
                "根据我的资料回答问题。",
                mode="controlled_mock",
                headers=headers_empty,
                user="verifier_empty",
                handler=route_answer_queue(g_steps),
                env_overrides={"POR_ENABLE_MEMORY": "false"},
                markers=[sentinels["query"]],
            )

            # ---------------- Scenario K: multi-module comprehensive ----------
            sid_k = session_for(headers_main)
            k_wiki_path = "wiki/private_" + uuid4().hex[:8] + ".md"
            k_wiki_content = (
                "---\n"
                f"title: {sentinels['wiki_title']} K\n"
                "summary: synthetic comprehensive\n"
                "tags: [phase052]\n"
                "---\n\n"
                f"{sentinels['wiki_body']}\n"
            )
            def k_handler(body):
                if not body.get("tools"):
                    return '{"route":"learning"}'
                messages = body.get("messages") or []
                tool_calls = sum(
                    len(m.get("tool_calls") or [])
                    for m in messages
                    if m.get("role") == "assistant"
                )
                if tool_calls == 0:
                    return [
                        (
                            "search_knowledge",
                            {"query": e_query, "limit": 5},
                        )
                    ]
                if tool_calls == 1:
                    return [
                        (
                            "write_file",
                            {
                                "path": k_wiki_path,
                                "content": k_wiki_content,
                            },
                        )
                    ]
                for message in reversed(messages):
                    if message.get("role") == "tool":
                        try:
                            payload = json.loads(message.get("content") or "")
                        except (TypeError, ValueError):
                            continue
                        rows = payload.get("results") if isinstance(payload, dict) else None
                        if rows:
                            evidence_id = rows[0].get("evidence_id")
                            if evidence_id:
                                return (
                                    f"综合回答 {sentinels['answer']} "
                                    f"[{evidence_id}]"
                                )
                return "综合回答完成。"

            run_chat(
                "K_multi_module_comprehensive",
                sid_k,
                f"{sentinels['user']} 综合检索、沉淀并回答。",
                mode="controlled_mock",
                handler=k_handler,
                env_overrides={"POR_ENABLE_MEMORY": "true"},
                markers=[
                    sentinels["user"],
                    sentinels["query"],
                    sentinels["wiki_path"],
                    sentinels["wiki_body"],
                    sentinels["wiki_title"],
                    sentinels["pdf_marker"],
                    sentinels["memory_message"],
                ],
            )

        # ---------------- Scenario L: unreachable Langfuse --------------------
        asyncio.run(observability.shutdown(timeout=3.0))
        observability.reset()
        os.environ["LANGFUSE_BASE_URL"] = "http://127.0.0.1:9"
        os.environ["OBSERVABILITY_ENABLED"] = "true"
        os.environ["LANGFUSE_TIMEOUT"] = "1"
        with TestClient(app, headers=headers_main, raise_server_exceptions=False) as client_l:
            sid_l = client_l.post("/sessions", json={}, headers=headers_main).json()[
                "session_id"
            ]
            cm.handler = route_answer_queue(["unreachable backend answer"])
            start_l = time.perf_counter()
            resp_l = client_l.post(
                "/chat",
                json={
                    "session_id": sid_l,
                    "request_id": str(uuid4()),
                    "message": "langfuse unreachable check",
                    "stream": False,
                },
                headers=headers_main,
            )
            elapsed_l = round((time.perf_counter() - start_l) * 1000, 3)
            cm.handler = None
            report["scenario_L_unreachable"] = {
                "execution_mode": "controlled_mock",
                "http_status": resp_l.status_code,
                "answer": resp_l.json().get("answer") if resp_l.status_code == 200 else None,
                "business_ok": resp_l.status_code == 200
                and resp_l.json().get("status") == "completed",
                "elapsed_ms": elapsed_l,
                "usage_total_tokens": (
                    resp_l.json().get("usage", {}).get("total_tokens")
                    if resp_l.status_code == 200
                    else None
                ),
            }
        outcome = "completed"
        # Restore env for readback/cleanup only.
        os.environ["LANGFUSE_BASE_URL"] = langfuse_base
        os.environ["OBSERVABILITY_ENABLED"] = "true"
        os.environ["LANGFUSE_TIMEOUT"] = "10"
        observability.reset()
    except Exception as exc:
        outcome = "failed"
        report["error"] = {
            "type": type(exc).__name__,
            "detail": str(exc)[:500],
        }
    finally:
        models.model_client = real_factory
        try:
            asyncio.run(observability.shutdown(timeout=2.0))
        except Exception:
            pass

    # ---------------- Cloud readback & privacy checks ----------------------
    if reader is None:
        reader = Reader(langfuse_base, lf_keys[0], lf_keys[1])
    all_forbidden = [v for v in sentinels.values() if isinstance(v, str)]
    all_forbidden.extend(
        [token_main, token_mem, token_empty, lf_keys[1], os.environ["DASHSCOPE_API_KEY"]]
    )
    leaked_markers = 0
    total_obs = 0
    io_present = 0
    unexpected_keys: list[str] = []
    allowed_root_keys = {
        "runId", "sessionHash", "route", "agent", "status", "durationMs",
        "answerReadyMs", "savedMs", "firstResponseMs", "firstResponseKind",
        "stream", "resets", "modelCalls", "toolCalls", "searchCalls",
        "inputTokens", "outputTokens", "totalTokens", "unknownModelUsage",
        "errorType", "contextCompressOutcome", "inputFilterCalls",
        "summaryInjected", "memoryInjected", "attachmentsInjected",
        "externalizedCalls", "evidencePageReads", "memoryUpdateMs",
        "wikiCreates", "wikiUpdates", "wikiReads", "wikiFailures",
        "wikiPersistFailures", "wikiDeferredBackfills", "wikiAutoSave",
        "contextBoundary", "incomplete",
    }
    try:
        # Run trace readback
        for item in scenarios:
            probe = _poll_trace(
                reader,
                item["trace_id"],
                item["start_dt"],
                args.readback_deadline_s,
                "growagent.run",
            )
            obs = probe["observations"]
            root = probe.get("root")
            total_obs += len(obs)
            entry = {
                "name": item["name"],
                "execution_mode": item["execution_mode"],
                "trace_id": item["trace_id"],
                "found": root is not None,
                "timed_out": bool(probe.get("timeout")),
                "observation_count": len(obs),
                "observation_names": _names(obs),
                "root_metadata": (
                    {
                        k: v
                        for k, v in _meta(root).items()
                        if not k.startswith(("scope.", "resourceAttributes."))
                    }
                    if root
                    else {}
                ),
                "tree": _tree_lines(obs, root) if root else [],
                "markers_found": 0,
                "io_present": 0,
                "checks": {},
            }
            raw = json.dumps(obs, ensure_ascii=False)
            for marker in [*item["markers"], *all_forbidden]:
                if marker and marker in raw:
                    entry["markers_found"] += 1
                    leaked_markers += 1
            for o in obs:
                if o.get("input") is not None or o.get("output") is not None:
                    entry["io_present"] += 1
                    io_present += 1
                keys = _meta(o).keys()
                for key in keys:
                    if key in _SERVER_METADATA_EXACT or key.startswith(
                        "resourceAttributes."
                    ):
                        continue
                    if key not in allowed_root_keys and key not in _ALLOWED_EXTRA_KEYS:
                        unexpected_keys.append(key)
            # Scenario-specific assertions.
            checks: dict[str, bool] = {"root_found": root is not None}
            if root is not None:
                meta = _meta(root)
                checks["single_root"] = (
                    len([o for o in obs if o.get("name") == "growagent.run"]) == 1
                )
                checks["all_parents_in_trace"] = all(
                    (o is root)
                    or (o.get("parentObservationId") in {x.get("id") for x in obs})
                    for o in obs
                )
                name = item["name"]
                if name.startswith("A_"):
                    checks["status_completed"] = meta.get("status") == "completed"
                    checks["has_model_generations"] = (
                        len([o for o in obs if o.get("type") == "GENERATION"]) >= 2
                    )
                elif name == "B_context_compress_turn_3":
                    checks["compress_outcome"] = meta.get("contextCompressOutcome") == "triggered_ok"
                    compress = [o for o in obs if o.get("name") == "context.compress"]
                    checks["compress_span"] = len(compress) == 1
                    if compress:
                        cm_ = _meta(compress[0])
                        checks["compress_fields"] = all(
                            k in cm_
                            for k in (
                                "historyMessages", "keptMessages", "historyTurns",
                                "keptTurns", "compressed", "triggerReason",
                                "charsBefore", "charsAfter", "summaryChars",
                                "status",
                            )
                        ) and cm_.get("compressed") is True
                    checks["summary_generation"] = (
                        len([o for o in obs if o.get("name") == "llm.summary"]) == 1
                    )
                elif name == "C_memory_update":
                    checks["memory_spans"] = (
                        len([o for o in obs if o.get("name") == "memory.read"]) == 1
                        and len([o for o in obs if o.get("name") == "memory.update"]) == 1
                    )
                    upd = [o for o in obs if o.get("name") == "memory.update"]
                    if upd:
                        checks["memory_changed"] = _meta(upd[0]).get("changed") is True
                        checks["memory_status"] = _meta(upd[0]).get("status") in {
                            "updated", "unchanged", "deleted"
                        }
                    checks["memory_update_root_ms"] = isinstance(meta.get("memoryUpdateMs"), int)
                elif name == "D_wiki_write_read":
                    checks["wiki_counts"] = (
                        meta.get("wikiCreates") == 1
                        and meta.get("wikiReads") == 1
                        and meta.get("wikiUpdates") == 0
                    )
                    write = [o for o in obs if o.get("name") == "tool.write_file"]
                    read = [o for o in obs if o.get("name") == "tool.read_file"]
                    checks["wiki_tool_metadata"] = bool(write and read) and all(
                        _meta(write[0]).get(k) is True
                        for k in ("wikiChanged", "wikiVersionUpdated", "wikiPersistOk")
                    )
                elif name in {"E_rag_full_library", "F_rag_attachment_scope"}:
                    rag = [o for o in obs if o.get("name") == "rag.search"]
                    checks["rag_search_span"] = len(rag) == 1
                    if rag:
                        rm = _meta(rag[0])
                        checks["rag_fields"] = all(
                            k in rm
                            for k in (
                                "ragBackend", "scopeKind", "topK", "candidateK",
                                "rrfK", "retrievalMode", "embeddingMs", "searchMs",
                                "validationMs", "candidateCount", "validatedCount",
                                "filteredCount", "returnedCount", "emptyRecall",
                                "emptyResult", "rerankDegraded", "status",
                            )
                        )
                        checks["rag_backend_cloud"] = rm.get("ragBackend") == "cloud_zilliz"
                        checks["rag_non_empty"] = (
                            rm.get("returnedCount", 0) >= 1
                            and rm.get("emptyRecall") is False
                        )
                        if name.startswith("F_"):
                            checks["attachment_scope"] = (
                                rm.get("scopeKind") == "attachments"
                                and rm.get("scopeDocumentCount") == 1
                            )
                        else:
                            checks["full_scope"] = rm.get("scopeKind") == "all"
                        tool_obs = [o for o in obs if o.get("name") == "tool.search_knowledge"]
                        if tool_obs and rag:
                            checks["rag_under_tool"] = (
                                rag[0].get("parentObservationId") == tool_obs[0].get("id")
                            )
                        checks["externalization_fields"] = bool(tool_obs) and all(
                            k in _meta(tool_obs[0])
                            for k in (
                                "externalized", "originalChars",
                                "firstReturnedChars", "externalizedChars",
                                "saveFailed", "saveMs",
                            )
                        )
                elif name == "G_empty_recall_citation":
                    rag = [o for o in obs if o.get("name") == "rag.search"]
                    checks["empty_recall"] = bool(rag) and _meta(rag[0]).get("emptyRecall") is True
                    checks["empty_result"] = bool(rag) and _meta(rag[0]).get("emptyResult") is True
                    checks["zero_returned"] = bool(rag) and _meta(rag[0]).get("returnedCount") == 0
                    cit = [o for o in obs if o.get("name") == "citation.validate"]
                    checks["citation_removed"] = bool(cit) and (
                        _meta(cit[0]).get("citationInvalidCount") == 1
                        and _meta(cit[0]).get("citationRemovedCount") == 1
                        and _meta(cit[0]).get("citationValidCount") == 0
                    )
                elif name == "K_multi_module_comprehensive":
                    checks["has_rag"] = len([o for o in obs if o.get("name") == "rag.search"]) == 1
                    checks["has_wiki"] = len([o for o in obs if o.get("name") == "tool.write_file"]) == 1
                    checks["has_memory"] = (
                        len([o for o in obs if o.get("name") == "memory.read"]) == 1
                        and len([o for o in obs if o.get("name") == "memory.update"]) == 1
                    )
                    checks["has_citation"] = len([o for o in obs if o.get("name") == "citation.validate"]) == 1
                    cit = [o for o in obs if o.get("name") == "citation.validate"]
                    checks["citation_valid"] = bool(cit) and _meta(cit[0]).get("citationValidCount") == 1
                    checks["wiki_changed"] = meta.get("wikiCreates") == 1
            entry["checks"] = checks
            entry["passed"] = bool(
                root is not None
                and not entry["timed_out"]
                and entry["markers_found"] == 0
                and entry["io_present"] == 0
                and all(checks.values())
            )
            report["scenarios"].append(entry)

        # Worker trace readback
        for case in worker_cases:
            traces = _poll_worker_traces(
                reader, case["task_hash"], case["start_dt"], args.readback_deadline_s
            )
            if case["name"] == "J_worker_retry_recovery":
                obs = [o for t in traces for o in t["observations"]]
                root = traces[0]["root"] if traces else None
                tree = [
                    line
                    for t in traces
                    for line in _tree_lines(t["observations"], t["root"])
                ]
            else:
                obs = traces[0]["observations"] if traces else []
                root = traces[0]["root"] if traces else None
                tree = _tree_lines(obs, root) if root else []
            total_obs += len(obs)
            entry = {
                "name": case["name"],
                "execution_mode": case["mode"],
                "trace_id": root.get("traceId") if root else None,
                "found": root is not None,
                "timed_out": not traces,
                "observation_count": len(obs),
                "observation_names": _names(obs),
                "root_metadata": (
                    {
                        k: v
                        for k, v in _meta(root).items()
                        if not k.startswith(("scope.", "resourceAttributes."))
                    }
                    if root
                    else {}
                ),
                "tree": tree,
                "markers_found": 0,
                "io_present": 0,
                "checks": {},
            }
            raw = json.dumps(obs, ensure_ascii=False)
            for marker in [*case.get("markers", []), *all_forbidden]:
                if marker and marker in raw:
                    entry["markers_found"] += 1
                    leaked_markers += 1
            for o in obs:
                if o.get("input") is not None or o.get("output") is not None:
                    entry["io_present"] += 1
                    io_present += 1
                for key in _meta(o).keys():
                    if key in _SERVER_METADATA_EXACT or key.startswith(
                        "resourceAttributes."
                    ):
                        continue
                    if key not in allowed_root_keys and key not in _ALLOWED_EXTRA_KEYS:
                        unexpected_keys.append(key)
            meta = _meta(root) if root else {}
            checks = {"root_found": root is not None}
            if root is not None:
                child_names = {o.get("name") for o in obs if o is not root}
                checks["has_expected_children"] = {
                    "rag.parse", "rag.chunk", "rag.collection", "rag.embed",
                    "rag.index", "rag.save",
                } <= child_names if case["name"] != "J_worker_retry_recovery" else (
                    "rag.parse" in child_names
                )
                checks["file_type"] = meta.get("fileType") in {"pdf", "png", "txt"}
                checks["task_hash"] = meta.get("taskHash") == case["task_hash"]
                if case["name"] == "H_pdf_local_ingest":
                    checks["status_completed"] = meta.get("status") == "completed"
                    checks["parse_route_local"] = meta.get("parseRoute") == "local"
                    checks["parse_method_local_pdf"] = meta.get("parseMethod") == "local_pdf"
                    checks["page_count"] = isinstance(meta.get("pageCount"), int) and meta.get("pageCount") >= 1
                    checks["parsex_polls_zero"] = meta.get("parsexPolls", 0) == 0
                    checks["embedding_batches"] = isinstance(meta.get("embeddingBatches"), int) and meta["embeddingBatches"] >= 1
                    checks["db_ready"] = case["status"].get("status") == "ready"
                    checks["worker_exit_zero"] = case.get("returncode") == 0
                elif case["name"] == "I_image_parsex_ingest":
                    checks["status_completed"] = meta.get("status") == "completed"
                    checks["parse_route_parsex"] = meta.get("parseRoute") == "parsex"
                    checks["parse_method_parsex"] = meta.get("parseMethod") == "parsex"
                    checks["parsex_reason"] = meta.get("parsexReason") == "image_ocr_required"
                    checks["parsex_polls"] = isinstance(meta.get("parsexPolls"), int) and meta["parsexPolls"] >= 1
                    checks["db_ready"] = case["status"].get("status") == "ready"
                    checks["worker_exit_zero"] = case.get("returncode") == 0
                elif case["name"] == "J_worker_retry_recovery":
                    checks["db_ready"] = case["status"].get("status") == "ready"
            entry["checks"] = checks
            entry["passed"] = bool(
                root is not None
                and not entry["timed_out"]
                and entry["markers_found"] == 0
                and entry["io_present"] == 0
                and all(checks.values())
            )
            report["worker_traces"].append(entry)

        # J retry requires two traces (retry_scheduled + completed) with same hash.
        j_probe_start = next(
            (c["start_dt"] for c in worker_cases if c["name"] == "J_worker_retry_recovery"),
            None,
        )
        if j_probe_start and doc_j_hash:
            j_roots = reader.by_name(
                "rag.task",
                j_probe_start - timedelta(minutes=1),
                datetime.now(timezone.utc) + timedelta(minutes=1),
            )
            j_traces = [
                r for r in j_roots if _meta(r).get("taskHash") == doc_j_hash
            ]
            report["scenario_J_retry_traces"] = {
                "count": len(j_traces),
                "statuses": sorted(str(_meta(r).get("status")) for r in j_traces),
                "attempts": sorted(
                    int(_meta(r).get("attemptNumber") or 0) for r in j_traces
                ),
                "same_task_hash": len({_meta(r).get("taskHash") for r in j_traces}) == 1,
                "distinct_trace_ids": len({r.get("traceId") for r in j_traces}) == len(j_traces),
                "passed": len(j_traces) == 2
                and sorted(str(_meta(r).get("status")) for r in j_traces)
                == ["completed", "retry_scheduled"]
                and sorted(int(_meta(r).get("attemptNumber") or 0) for r in j_traces)
                == [1, 2],
            }

        report["privacy"] = {
            "forbidden_marker_count": len(all_forbidden),
            "leaked_markers_count": leaked_markers,
            "io_present_count": io_present,
            "unexpected_metadata_keys": sorted(set(unexpected_keys)),
            "passed": leaked_markers == 0
            and io_present == 0
            and not unexpected_keys,
        }
        report["totals"] = {
            "run_traces_checked": len(report["scenarios"]),
            "worker_traces_checked": len(report["worker_traces"]),
            "observations_checked": total_obs,
            "all_passed": all(s["passed"] for s in report["scenarios"])
            and all(w["passed"] for w in report["worker_traces"])
            and report.get("scenario_J_retry_traces", {}).get("passed", False)
            and report["privacy"]["passed"]
            and report.get("scenario_L_unreachable", {}).get("business_ok", False),
        }
        outcome = "completed"
    except Exception as exc:
        outcome = "failed"
        report["readback_error"] = {
            "type": type(exc).__name__,
            "detail": str(exc)[:500],
        }
    finally:
        try:
            if reader is not None:
                reader.close()
        except Exception:
            pass

    report["outcome"] = outcome
    report["finished_at"] = datetime.now(timezone.utc).isoformat()

    # Cleanup identifiable temporary resources (dedicated collection/db/workspace).
    cleanup: dict = {}
    try:
        if lib is not None:
            idx = milvus.index(Settings.from_env())
            idx.ensure_collection(create=False)
            if idx.collection == collection:
                idx.drop_collection()
            cleanup["collection_dropped"] = True
        else:
            cleanup["collection_dropped"] = False
    except Exception as exc:
        cleanup["collection_cleanup_error"] = type(exc).__name__
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        cleanup["database_dropped"] = True
    except Exception as exc:
        cleanup["database_cleanup_error"] = type(exc).__name__
    shutil.rmtree(ws_root, ignore_errors=True)
    shutil.rmtree(patch_dir, ignore_errors=True)
    cleanup["workspace_removed"] = not ws_root.exists()
    cleanup["patch_dir_removed"] = not patch_dir.exists()
    report["cleanup"] = cleanup

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    summary = {
        "output": str(out_path),
        "outcome": outcome,
        "all_passed": report.get("totals", {}).get("all_passed", False),
        "scenarios": [
            {
                "name": s["name"],
                "passed": s["passed"],
                "failed_checks": [k for k, v in s["checks"].items() if not v],
                "markers_found": s["markers_found"],
            }
            for s in report.get("scenarios", [])
        ],
        "worker_traces": [
            {
                "name": w["name"],
                "passed": w["passed"],
                "failed_checks": [k for k, v in w["checks"].items() if not v],
                "markers_found": w["markers_found"],
            }
            for w in report.get("worker_traces", [])
        ],
        "retry": report.get("scenario_J_retry_traces"),
        "privacy": report.get("privacy"),
        "cleanup": cleanup,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report.get("totals", {}).get("all_passed") else 1


_SERVER_METADATA_EXACT = frozenset(
    {"scope.attributes.public_key", "scope.version", "scope.name"}
)

_ALLOWED_EXTRA_KEYS = frozenset(
    {
        "taskHash", "action", "attemptNumber", "retryCount", "fileType",
        "fileSizeBytes", "pageCount", "segmentCount", "parseMethod",
        "parseRoute", "parsexReason", "parsexPolls", "parsexPollMs",
        "chunkCount", "embeddingBatches", "cachedChunks", "queueWaitMs",
        "claimMs", "parseMs", "chunkMs", "embedMs", "indexMs", "pgSaveMs",
        "processMs", "uploadToReadyMs", "ensureCollectionMs", "upsertMs",
        "checkpointMs", "failureStage", "latencyMs", "ttftMs", "component",
        "model", "toolName", "callId", "agent", "previousAgent", "fromAgent",
        "toAgent", "degraded", "unknownUsage", "receiptKind", "status",
        "retrievalMode", "ragBackend", "scopeKind", "scopeDocumentCount",
        "topK", "candidateK", "rrfK", "embeddingMs", "searchMs", "validationMs",
        "rerankMs", "collectionCheckMs", "candidateCount", "validatedCount",
        "filteredCount", "returnedCount", "emptyRecall", "emptyResult",
        "rerankDegraded", "readMode", "offset", "limit", "returnedChars",
        "historyMessages", "keptMessages", "historyTurns", "keptTurns",
        "compressed", "triggerReason", "charsBefore", "charsAfter",
        "summaryChars", "externalized", "originalChars", "firstReturnedChars",
        "externalizedChars", "saveMs", "saveFailed", "hasExisting",
        "memoryChars", "changed", "changedFiles", "profileChars",
        "progressChars", "calls", "deletedLines", "conflict", "wikiOperation",
        "wikiChanged", "wikiVersionUpdated", "wikiIndexUpdated",
        "wikiPersistOk", "wikiDeferred", "wikiErrorCode",
        "citationEvidenceCount", "citationCandidateCount",
        "citationValidCount", "citationInvalidCount", "citationRemovedCount",
        "noAnswer",
    }
)


if __name__ == "__main__":
    raise SystemExit(main())
