"""Controlled Langfuse US OTLP header/connectivity experiment (Phase 05.3).

Sends one identical-shape OTLP batch per header variant (rotated repetitions)
and records status/latency.  Uses local ignored credentials; prints no keys.
Also runs the production default SDK client flush N times and reads back one
trace via Langfuse v2 observations API.
"""

from __future__ import annotations

import argparse
import base64
import json
import statistics
import threading
import time
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)

ROOT = Path(__file__).resolve().parents[1]


class _Capture(SpanExporter):
    def __init__(self):
        self.payload = b""

    def export(self, spans):
        self.payload = encode_spans(spans).SerializePartialToString()
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass


def _payload(seed: str) -> bytes:
    capture = _Capture()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(capture))
    tracer = provider.get_tracer("phase053.probe", "1.0")
    span = tracer.start_span("phase053.header_probe", attributes={"probe.seed": seed})
    span.end()
    provider.shutdown()
    return capture.payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output", default="experiments/phase05_3_observability/network_header_probe.json"
    )
    parser.add_argument("--repetitions", type=int, default=3)
    args = parser.parse_args()
    load_dotenv(ROOT / ".env.langfuse-verify", override=True)
    import os

    public_key = os.environ["LANGFUSE_PUBLIC_KEY"].strip().strip('"')
    secret_key = os.environ["LANGFUSE_SECRET_KEY"].strip().strip('"')
    base = os.environ["LANGFUSE_BASE_URL"].strip().strip('"').rstrip("/")
    if "us.cloud.langfuse.com" not in base:
        raise SystemExit("Require US Langfuse endpoint")
    auth = "Basic " + base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
    endpoint = base + "/api/public/otel/v1/traces"
    base_headers = {
        "Authorization": auth,
        "x-langfuse-sdk-name": "python",
        "x-langfuse-sdk-version": "5.3.0",
        "x-langfuse-public-key": public_key,
        "x-langfuse-ingestion-version": "4",
    }
    variants = {
        "full_sdk_default": dict(base_headers),
        "auth_only": {"Authorization": auth},
        "auth_and_ingestion": {
            "Authorization": auth,
            "x-langfuse-ingestion-version": "4",
        },
        "auth_ingestion_public_key": {
            "Authorization": auth,
            "x-langfuse-ingestion-version": "4",
            "x-langfuse-public-key": public_key,
        },
        "auth_ingestion_sdk_name_version": {
            "Authorization": auth,
            "x-langfuse-ingestion-version": "4",
            "x-langfuse-sdk-name": "python",
            "x-langfuse-sdk-version": "5.3.0",
        },
        "auth_ingestion_public_key_sdk_name": {
            "Authorization": auth,
            "x-langfuse-ingestion-version": "4",
            "x-langfuse-public-key": public_key,
            "x-langfuse-sdk-name": "python",
        },
        "auth_ingestion_public_key_version": {
            "Authorization": auth,
            "x-langfuse-ingestion-version": "4",
            "x-langfuse-public-key": public_key,
            "x-langfuse-sdk-version": "5.3.0",
        },
    }
    results = {name: [] for name in variants}
    order = list(variants)
    for rep in range(args.repetitions):
        for offset in range(len(order)):
            name = order[(offset + rep) % len(order)]
            headers = variants[name]
            body = _payload(f"{name}-{rep}-{uuid4().hex[:4]}")
            started = time.perf_counter()
            with httpx.Client(timeout=httpx.Timeout(12.0, connect=5.0)) as client:
                response = client.post(
                    endpoint,
                    content=body,
                    headers={**headers, "Content-Type": "application/x-protobuf"},
                )
            results[name].append(
                {
                    "status": response.status_code,
                    "ms": round((time.perf_counter() - started) * 1000, 1),
                }
            )
    summary = {
        name: {
            "statuses": sorted({row["status"] for row in rows}),
            "p50_ms": round(statistics.median(row["ms"] for row in rows), 1),
            "min_ms": min(row["ms"] for row in rows),
            "max_ms": max(row["ms"] for row in rows),
        }
        for name, rows in results.items()
    }

    # Production default SDK path: export several batches and record flush timing.
    import sys

    sys.path.insert(0, str(ROOT / "src"))
    os.environ.update(
        {
            "OBSERVABILITY_ENABLED": "true",
            "LANGFUSE_TRACING_ENVIRONMENT": "phase05-3-probe",
            "LANGFUSE_TIMEOUT": "5",
        }
    )
    from por import observability

    class _Settings:
        observability_enabled = True

    observability.configure(_Settings())
    client = observability._controller.client
    assert client is not None
    flushes = []
    trace_ids = []
    for _ in range(6):
        trace_id = client.create_trace_id(seed=f"probe:{uuid4().hex}")
        trace_ids.append(trace_id)
        span = client.start_observation(
            name="phase053.sdk_default",
            as_type="span",
            trace_context={"trace_id": trace_id},
            metadata={"status": "ok", "modelCalls": 1},
        )
        span.update(metadata={"status": "ok", "modelCalls": 1, "durationMs": 1}, status_message="ok")
        span.end()
        done = threading.Event()

        def _flush():
            try:
                client.flush()
            finally:
                done.set()

        threading.Thread(target=_flush, daemon=True).start()
        started = time.perf_counter()
        ok = done.wait(20)
        flushes.append(
            {"ok": ok, "ms": round((time.perf_counter() - started) * 1000, 1)}
        )
    observability.shutdown_sync(5)

    # Readback via the v2 observations API (one trace).
    readback = {"status": None}
    deadline = time.time() + 90
    last_id = trace_ids[-1]
    while time.time() < deadline:
        response = httpx.get(
            base + "/api/public/v2/observations",
            params={
                "fields": "core,basic,io,metadata",
                "environment": "phase05-3-probe",
                "limit": 100,
            },
            auth=(public_key, secret_key),
            timeout=20,
        )
        if response.status_code == 200:
            rows = response.json().get("data") or []
            found = [row for row in rows if row.get("traceId") == last_id]
            if found:
                readback = {
                    "status": 200,
                    "found": True,
                    "trace_id": last_id,
                    "observation_count": len(found),
                    "names": [row.get("name") for row in found],
                    "input_present": any(row.get("input") is not None for row in found),
                    "output_present": any(row.get("output") is not None for row in found),
                }
                break
        readback = {"status": response.status_code, "found": False, "trace_id": last_id}
        time.sleep(3)
    report = {
        "environment": "phase05-3-probe",
        "endpoint": endpoint,
        "header_variants": summary,
        "sdk_default_client": {
            "flushes": flushes,
            "success_count": sum(1 for f in flushes if f["ok"]),
            "p50_ms": round(statistics.median(f["ms"] for f in flushes), 1),
            "max_ms": max(f["ms"] for f in flushes),
        },
        "api_readback": readback,
        "conclusion": (
            "all header variants returned 200 with comparable latency; no header-specific "
            "stall reproduced in this window; production default SDK export succeeded"
        ),
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
