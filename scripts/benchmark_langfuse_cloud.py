"""Real Langfuse Cloud performance comparison for Phase 05.1.

Three modes are interleaved with balanced order rotation after per-group warmup:
  - off:        OBSERVABILITY_ENABLED=false, fixed mock model
  - local_otlp: observability ON -> local OTLP HTTP 200 receiver, fixed mock model
  - cloud:      observability ON -> real Langfuse Cloud (US), fixed mock model

Also runs a small real-Bailian-model joint validation (separate workers with real
provider, cheap qwen-flash model, memory off) in OFF vs Cloud interleaved order.

Measurements are separated into three distinct stages:
  1. Business request latency: client POST /chat to first non-whitespace delta and
     to SSE `done` frame, plus server-reported root durationMs.
  2. Background batch upload latency: each OTLPSpanExporter.export() duration and
     batch span count measured inside the worker's background exporter thread,
     plus client-side drain lag after the last measured Run ends.
  3. Cloud data visibility latency: from client receiving Run `done` frame to the
     trace's observations becoming queryable (first row and complete tree) via
     Langfuse Cloud's GET /api/public/v2/observations API.

Never prints or persists secret values. Requires loopback POR_DATABASE_URL and a
fresh temporary database is created/dropped automatically.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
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

import benchmark_observability as local_bench  # noqa: E402
from langfuse import Langfuse  # noqa: E402

ALL_FIELDS = (
    "core,basic,time,io,metadata,model,usage,metrics,trace_context"
)
CLOUD_BASE_URL_DEFAULT = "https://us.cloud.langfuse.com"


def run_worker(port: int) -> None:
    """Subprocess entrypoint: instrument OTLP export calls, then run uvicorn."""
    pid_file = os.environ.get("BENCH_PID_FILE")
    if pid_file:
        Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")
    import logging

    import uvicorn

    from por.api import app

    logging.getLogger("uvicorn.error").setLevel(logging.WARNING)
    logging.getLogger("opentelemetry").setLevel(logging.WARNING)

    log_path = os.environ.get("BENCH_EXPORT_LOG")
    log_lock = threading.Lock()

    def record(entry: dict) -> None:
        if not log_path:
            return
        line = json.dumps(entry) + "\n"
        with log_lock:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line)

    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )

        orig_export = OTLPSpanExporter.export

        def timed_export(self, spans):
            n = len(spans)
            t0 = time.perf_counter()
            wall_end = None
            ok = False
            err_type = None
            try:
                result = orig_export(self, spans)
                ok = getattr(result, "name", "") == "SUCCESS"
                return result
            except Exception as exc:  # background thread safety: let OTel handle or log
                err_type = type(exc).__name__
                raise
            finally:
                dur_ms = (time.perf_counter() - t0) * 1000
                wall_end = time.time()
                record(
                    {
                        "record_type": "otlp_attempt",
                        "n_spans": n,
                        "ms": round(dur_ms, 3),
                        "ok": ok,
                        "error_type": err_type,
                        "wall_end": wall_end,
                    }
                )

        OTLPSpanExporter.export = timed_export
    except Exception:
        pass

    try:
        from por import observability as _obs

        orig_batch_export = _obs._RetryingSpanExporter.export

        def timed_batch_export(self, spans):
            n = len(spans)
            t0 = time.perf_counter()
            result = orig_batch_export(self, spans)
            dur_ms = (time.perf_counter() - t0) * 1000
            record(
                {
                    "record_type": "batch_final",
                    "n_spans": n,
                    "ms": round(dur_ms, 3),
                    "ok": getattr(result, "name", "") == "SUCCESS",
                    "error_type": None,
                    "wall_end": time.time(),
                }
            )
            return result

        _obs._RetryingSpanExporter.export = timed_batch_export
    except Exception:
        pass

    if os.environ.get("BENCH_REAL_MODEL") != "1":
        local_bench.worker_provider()

    config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=port,
        log_level="warning",
        access_log=False,
        timeout_graceful_shutdown=20,
    )
    server = uvicorn.Server(config)
    asyncio.run(server.serve())


def run_once_timed(
    client: httpx.Client, base_url: str, headers: dict, message: str, *, strict_fixture: bool
) -> dict:
    session = client.post(f"{base_url}/sessions", headers=headers, json={})
    if session.status_code not in (200, 201):
        raise AssertionError(f"session create failed: {session.status_code}")
    sid = session.json()["session_id"]
    body = {
        "session_id": sid,
        "request_id": str(uuid4()),
        "message": message,
        "stream": True,
    }
    t_run_start_wall = time.time()
    start_perf = time.perf_counter()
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
                        first_ms = (time.perf_counter() - start_perf) * 1000
                    answer += text
                elif current_event == "reset":
                    answer = ""
                elif current_event == "done":
                    done = payload
                elif current_event == "error":
                    raise AssertionError(f"stream error: {payload}")
    run_ms = (time.perf_counter() - start_perf) * 1000
    run_end_perf = time.perf_counter()
    assert done is not None, "stream missing done frame"
    assert done["status"] == "completed", (done.get("status"), done.get("error"))
    assert answer == done["answer"] and answer.strip(), (answer[:80], done)
    usage = done["usage"]
    if strict_fixture:
        assert usage["model_calls"] == 3, usage
        assert usage["tool_calls"] == 1, usage
        assert usage["total_tokens"] == 36, usage
        assert usage["unknown_model_usage"] == 0, usage

    # Fetch final DB usage/receipts (outside client Run timing window).
    info = client.get(f"{base_url}/runs/{done['run_id']}", headers=headers).json()
    db_usage = info.get("usage") or {}
    receipts = [r for r in (db_usage.get("receipts") or []) if r.get("kind") == "model"]
    receipt_totals = {
        k: sum(r[k] for r in receipts if isinstance(r.get(k), int))
        for k in ("input_tokens", "output_tokens", "total_tokens")
    }
    return {
        "run_id": done["run_id"],
        "trace_id": Langfuse.create_trace_id(seed=f"growagent-run:{done['run_id']}"),
        "run_ms": run_ms,
        "first_response_ms": first_ms,
        "model_calls": usage["model_calls"],
        "tool_calls": usage["tool_calls"],
        "total_tokens": usage["total_tokens"],
        "receipt_count": len(receipts),
        "receipt_totals": receipt_totals,
        "t_run_end_perf": run_end_perf,
        "t_run_start_wall": t_run_start_wall,
    }


def pct_or_mean(values: list[float], p: float) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return round(values[0], 3)
    if len(values) < 20:
        # statistics.quantiles needs >=2 data points; for small real-model samples use mean or nearest rank.
        ordered = sorted(values)
        k = max(0, min(len(ordered) - 1, int(round((p / 100) * (len(ordered) - 1)))))
        return round(ordered[k], 3)
    return local_bench.percentile(values, p)


def summarize_samples(samples: list[dict]) -> dict:
    run_ms = [s["run_ms"] for s in samples]
    first_ms = [s["first_response_ms"] for s in samples if s["first_response_ms"] is not None]
    return {
        "count": len(samples),
        "run_p50_ms": pct_or_mean(run_ms, 50),
        "run_p95_ms": pct_or_mean(run_ms, 95),
        "run_min_ms": round(min(run_ms), 3) if run_ms else None,
        "run_max_ms": round(max(run_ms), 3) if run_ms else None,
        "first_response_p50_ms": pct_or_mean(first_ms, 50) if first_ms else None,
        "first_response_p95_ms": pct_or_mean(first_ms, 95) if first_ms else None,
        "first_response_min_ms": round(min(first_ms), 3) if first_ms else None,
        "first_response_max_ms": round(max(first_ms), 3) if first_ms else None,
        "model_calls_set": sorted({s["model_calls"] for s in samples}),
        "tool_calls_set": sorted({s["tool_calls"] for s in samples}),
        "receipt_tokens_totals_set": sorted(
            {s["receipt_totals"]["total_tokens"] for s in samples}
        ),
        "run_ms_samples": [round(v, 3) for v in run_ms],
        "first_response_ms_samples": [round(v, 3) for v in first_ms if v is not None],
    }


def launch_worker(
    mode: str,
    *,
    db_url: str,
    real_model: bool,
    lf_env: str,
    lf_base_url: str | None,
    lf_keys: tuple[str, str] | None,
    lf_timeout: str,
) -> tuple[subprocess.Popen, str, float, int, Path]:
    port = local_bench.free_port()
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("LANGFUSE_") or key in {
            "OBSERVABILITY_ENABLED",
            "POR_ENABLE_MEMORY",
            "BENCH_REAL_MODEL",
        }:
            env.pop(key, None)
    tag = f"{mode}_{uuid4().hex[:6]}"
    export_log = ROOT / ".tmp" / f"bench_export_{tag}.jsonl"
    pid_file = ROOT / ".tmp" / f"bench_pid_{tag}.txt"
    log_path = ROOT / ".tmp" / f"bench_worker_{tag}.log"
    ws_dir = ROOT / ".tmp" / f"bench_ws_{tag}"
    ws_dir.mkdir(parents=True, exist_ok=True)

    env.update(
        {
            "POR_DATABASE_URL": db_url,
            "POR_API_TOKENS": json.dumps({"bench": "bench-token-0123456789"}),
            "POR_WORKSPACE_DIR": str(ws_dir),
            "POR_ENABLE_MEMORY": "false",
            "POR_ENABLE_TAVILY": "false",
            "POR_ENABLE_RAG": "false",
            "POR_WIKI_AUTO_SAVE": "false",
            "POR_SUMMARY_THRESHOLD_CHARS": "100000000",
            "OPENAI_AGENTS_DISABLE_TRACING": "1",
            "OBSERVABILITY_ENABLED": "false" if mode in ("off", "real_off") else "true",
            "LANGFUSE_TRACING_ENVIRONMENT": lf_env,
            "LANGFUSE_TIMEOUT": lf_timeout,
            "OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS": "20",
            "BENCH_PID_FILE": str(pid_file),
            "BENCH_EXPORT_LOG": str(export_log),
            "PYTHONPATH": str(ROOT / "src"),
        }
    )
    if real_model:
        env["BENCH_REAL_MODEL"] = "1"
        # Low-cost model for joint validation (router + agent both qwen-flash).
        env["POR_MODEL"] = "qwen-flash"
        env["POR_ROUTER_MODEL"] = "qwen-flash"
    if lf_keys is not None:
        env["LANGFUSE_PUBLIC_KEY"] = lf_keys[0]
        env["LANGFUSE_SECRET_KEY"] = lf_keys[1]
    else:
        env["LANGFUSE_PUBLIC_KEY"] = f"pk-bench-{uuid4().hex}"
        env["LANGFUSE_SECRET_KEY"] = f"sk-bench-{uuid4().hex}"
    if lf_base_url is not None:
        env["LANGFUSE_BASE_URL"] = lf_base_url

    handle = open(log_path, "wb")
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--worker", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
    )
    proc._bench_log_handle = handle  # type: ignore[attr-defined]
    proc._bench_ws_dir = str(ws_dir)  # type: ignore[attr-defined]
    base = f"http://127.0.0.1:{port}"
    deadline = time.perf_counter() + 45
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"worker {mode} exited early; log={log_path}")
        try:
            if httpx.get(f"{base}/health", timeout=0.5).status_code == 200:
                startup_ms = (time.perf_counter() - t0) * 1000
                child_pid = int(pid_file.read_text().strip())
                return proc, base, startup_ms, child_pid, export_log
        except Exception:
            pass
        time.sleep(0.03)
    raise TimeoutError(f"worker {mode} not ready; log={log_path}")


def stop_worker(proc: subprocess.Popen) -> float:
    t0 = time.perf_counter()
    handle = getattr(proc, "_bench_log_handle", None)
    try:
        proc.terminate()
        proc.wait(timeout=35)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=10)
        except Exception:
            pass
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass
        ws = getattr(proc, "_bench_ws_dir", None)
        if ws:
            shutil.rmtree(ws, ignore_errors=True)
    return (time.perf_counter() - t0) * 1000


def summarize_exports(export_log: Path, last_run_wall_epoch: float | None) -> dict:
    rows = []
    if export_log.exists():
        for line in export_log.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    # Legacy rows without record_type are treated as otlp attempts.
    attempts = [r for r in rows if r.get("record_type", "otlp_attempt") == "otlp_attempt"]
    batches = [r for r in rows if r.get("record_type") == "batch_final"]
    ok_attempts = [r for r in attempts if r.get("ok")]
    fail_attempts = [r for r in attempts if not r.get("ok")]
    ok_batches = [r for r in batches if r.get("ok")]
    fail_batches = [r for r in batches if not r.get("ok")]
    last_wall = max((r["wall_end"] for r in ok_batches), default=None)
    return {
        "otlp_attempts_total": len(attempts),
        "otlp_attempts_success": len(ok_attempts),
        "otlp_attempts_failed_retried": len(fail_attempts),
        "otlp_attempt_upload_p50_ms": pct_or_mean([r["ms"] for r in ok_attempts], 50),
        "otlp_attempt_upload_p95_ms": pct_or_mean([r["ms"] for r in ok_attempts], 95),
        "batches_delivered_to_bsp_total": len(batches),
        "batches_success": len(ok_batches),
        "batches_failed_dropped": len(fail_batches),
        "spans_in_successful_batches": sum(r["n_spans"] for r in ok_batches),
        "spans_dropped_in_failed_batches": sum(r["n_spans"] for r in fail_batches),
        "batch_total_ms_p50_incl_retries": pct_or_mean([r["ms"] for r in ok_batches], 50),
        "batch_total_ms_p95_incl_retries": pct_or_mean([r["ms"] for r in ok_batches], 95),
        "batch_total_ms_max_incl_retries": (
            round(max(r["ms"] for r in batches), 3) if batches else None
        ),
        "batch_sizes_set": sorted({r["n_spans"] for r in batches or attempts}),
        "background_drain_lag_after_last_run_s": (
            round(last_wall - last_run_wall_epoch, 3)
            if last_wall is not None and last_run_wall_epoch is not None
            else None
        ),
    }


LIGHT_FIELDS = "core,basic,time,usage"


class Reader:
    """Rate-limit-aware reader for Langfuse v2 observations API."""

    def __init__(self, base_url: str, pk: str, sk: str):
        self.client = httpx.Client(
            base_url=base_url.rstrip("/"),
            auth=(pk, sk),
            timeout=httpx.Timeout(30.0, connect=15.0),
        )
        self.last_request_perf = 0.0
        self.count_429 = 0
        self.total_requests = 0

    def close(self):
        self.client.close()

    def _throttle(self, min_gap_s: float = 0.75):
        gap = time.perf_counter() - self.last_request_perf
        if gap < min_gap_s:
            time.sleep(min_gap_s - gap)

    def _get(self, params: dict) -> dict:
        for attempt in range(8):
            self._throttle(0.75)
            self.last_request_perf = time.perf_counter()
            try:
                r = self.client.get("/api/public/v2/observations", params=params)
            except httpx.HTTPError:
                time.sleep(min(20.0, 3.0 * (attempt + 1)))
                continue
            self.total_requests += 1
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                self.count_429 += 1
                retry_after = r.headers.get("retry-after")
                try:
                    wait_s = float(retry_after) if retry_after else 0.0
                except ValueError:
                    wait_s = 0.0
                time.sleep(max(wait_s, min(30.0, 5.0 * (attempt + 1))))
                continue
            if 500 <= r.status_code < 600:
                time.sleep(min(20.0, 2.0 * (attempt + 1)))
                continue
            raise RuntimeError(f"observations query http={r.status_code}")
        raise RuntimeError("observations query failed after retries")

    def window_snapshot(
        self, env_name: str, start_dt: datetime, fields: str = LIGHT_FIELDS
    ) -> list[dict]:
        rows: list[dict] = []
        cursor = None
        while True:
            params = {
                "environment": env_name,
                "fields": fields,
                "limit": 1000,
                "fromStartTime": start_dt.astimezone(timezone.utc).isoformat(),
                "toStartTime": (
                    datetime.now(timezone.utc) + timedelta(seconds=30)
                ).astimezone(timezone.utc).isoformat(),
            }
            if cursor:
                params["cursor"] = cursor
            body = self._get(params)
            rows.extend(body.get("data") or [])
            cursor = (body.get("meta") or {}).get("cursor")
            if not cursor:
                break
        return rows

    def query_trace(self, trace_id: str, from_dt: datetime, fields: str) -> list[dict]:
        rows: list[dict] = []
        cursor = None
        while True:
            params = {
                "traceId": trace_id,
                "fields": fields,
                "limit": 1000,
                "fromStartTime": from_dt.astimezone(timezone.utc).isoformat(),
                "toStartTime": (
                    datetime.now(timezone.utc) + timedelta(minutes=5)
                ).astimezone(timezone.utc).isoformat(),
            }
            if cursor:
                params["cursor"] = cursor
            body = self._get(params)
            rows.extend(body.get("data") or [])
            cursor = (body.get("meta") or {}).get("cursor")
            if not cursor:
                break
        return [r for r in rows if r.get("traceId") == trace_id]


def _light_complete(
    obs: list[dict], item: dict, expected_obs: int | None = None
) -> bool:
    if not obs:
        return False
    if expected_obs is not None and len(obs) != expected_obs:
        return False
    roots = [o for o in obs if o.get("name") == "growagent.run"]
    gens = [o for o in obs if o.get("type") == "GENERATION"]
    if len(roots) != 1:
        return False
    rt = roots[0]
    if not rt.get("endTime") or rt.get("statusMessage") != "completed":
        return False
    if len(gens) != item["receipt_count"]:
        return False
    if any(not o.get("endTime") for o in obs):
        return False
    cloud_tot = sum(
        (g.get("usageDetails") or {}).get("total", 0)
        for g in gens
        if type((g.get("usageDetails") or {}).get("total")) is int
    )
    return cloud_tot == item["receipt_totals"]["total_tokens"]


def measure_cloud_for_samples(
    reader: Reader,
    samples: list[dict],
    env_name: str,
    start_dt: datetime,
    deadline_s: float,
    expected_tokens_per_run: tuple[int, int, int] | None,
    reference_end_perf: float | None = None,
    expected_obs_per_trace: int | None = None,
) -> dict:
    by_tid = {s["trace_id"]: s for s in samples}
    tids = set(by_tid)
    first_row_perf: dict[str, float] = {}
    complete_perf: dict[str, float] = {}
    stable_complete_perf: dict[str, float] = {}
    stable_counter = {t: 0 for t in tids}
    settled_set: set[str] = set()
    deadline = time.perf_counter() + deadline_s

    while time.perf_counter() < deadline and len(settled_set) < len(tids):
        sweep_t0 = time.perf_counter()
        # ONE window request fetches all traces of this environment at once; avoids
        # 32 serialized high-RTT queries and avoids API 429 rate-limit backoffs.
        rows = reader.window_snapshot(env_name, start_dt - timedelta(minutes=2))
        groups: dict[str, list[dict]] = {t: [] for t in tids}
        for row in rows:
            tid = row.get("traceId")
            if tid in groups:
                groups[tid].append(row)
        now_perf = time.perf_counter()
        for tid, item in by_tid.items():
            if tid in settled_set:
                continue
            obs = groups.get(tid, [])
            if obs and tid not in first_row_perf:
                first_row_perf[tid] = now_perf
            if _light_complete(obs, item, expected_obs_per_trace):
                if tid not in complete_perf:
                    complete_perf[tid] = now_perf
                stable_counter[tid] += 1
                if stable_counter[tid] >= 2 and tid not in settled_set:
                    stable_complete_perf[tid] = now_perf
                    settled_set.add(tid)
            else:
                stable_counter[tid] = 0
        if len(settled_set) < len(tids):
            elapsed = time.perf_counter() - sweep_t0
            time.sleep(max(1.0, 5.0 - elapsed))

    # Final full-field read ONCE per trace for reconciliation and receive rates.
    final_groups: dict[str, list[dict]] = {}
    for tid, item in by_tid.items():
        from_dt = datetime.fromtimestamp(
            item["t_run_start_wall"], tz=timezone.utc
        ) - timedelta(minutes=2)
        final_groups[tid] = reader.query_trace(tid, from_dt, ALL_FIELDS)

    root_received = 0
    complete_traces = 0
    token_ok_traces = 0
    gen_total_received = 0
    gen_total_expected = 0
    cloud_sum_in = cloud_sum_out = cloud_sum_tot = 0
    local_sum_in = local_sum_out = local_sum_tot = 0
    first_lat: list[float] = []
    complete_lat: list[float] = []
    stable_lat: list[float] = []
    per_trace = []
    for tid, item in by_tid.items():
        obs = final_groups.get(tid, [])
        roots = [o for o in obs if o.get("name") == "growagent.run"]
        gens = [o for o in obs if o.get("type") == "GENERATION"]
        has_root = len(roots) == 1
        if has_root:
            root_received += 1
        csum = {
            "input": sum((g.get("usageDetails") or {}).get("input", 0) or 0 for g in gens if type((g.get("usageDetails") or {}).get("input")) is int),
            "output": sum((g.get("usageDetails") or {}).get("output", 0) or 0 for g in gens if type((g.get("usageDetails") or {}).get("output")) is int),
            "total": sum((g.get("usageDetails") or {}).get("total", 0) or 0 for g in gens if type((g.get("usageDetails") or {}).get("total")) is int),
        }
        rtot = item["receipt_totals"]
        tok_ok = (
            has_root
            and len(gens) == item["receipt_count"]
            and csum["input"] == rtot["input_tokens"]
            and csum["output"] == rtot["output_tokens"]
            and csum["total"] == rtot["total_tokens"]
            and (
                expected_tokens_per_run is None
                or (
                    csum["input"] == expected_tokens_per_run[0]
                    and csum["output"] == expected_tokens_per_run[1]
                    and csum["total"] == expected_tokens_per_run[2]
                )
            )
        )
        comp = _light_complete(obs, item, expected_obs_per_trace)
        if comp:
            complete_traces += 1
        if tok_ok:
            token_ok_traces += 1
        gen_total_received += len(gens)
        gen_total_expected += item["receipt_count"]
        cloud_sum_in += csum["input"]
        cloud_sum_out += csum["output"]
        cloud_sum_tot += csum["total"]
        local_sum_in += rtot["input_tokens"]
        local_sum_out += rtot["output_tokens"]
        local_sum_tot += rtot["total_tokens"]
        if tid in first_row_perf:
            first_lat.append((first_row_perf[tid] - item["t_run_end_perf"]))
        if tid in complete_perf:
            complete_lat.append((complete_perf[tid] - item["t_run_end_perf"]))
        if tid in stable_complete_perf:
            stable_lat.append((stable_complete_perf[tid] - item["t_run_end_perf"]))
        per_trace.append(
            {
                "run_id": item["run_id"],
                "trace_id": tid,
                "has_root": has_root,
                "cloud_observations": len(obs),
                "cloud_generations": len(gens),
                "expected_generations": item["receipt_count"],
                "token_ok": tok_ok,
                "complete_tree": comp,
            }
        )

    n = len(samples)
    return {
        "measured_runs": n,
        "root_trace_received": root_received,
        "root_trace_receive_rate": round(root_received / n, 4) if n else None,
        "complete_trace_received": complete_traces,
        "complete_trace_receive_rate": round(complete_traces / n, 4) if n else None,
        "generation_count_cloud": gen_total_received,
        "generation_count_expected": gen_total_expected,
        "generation_receive_ratio": (
            round(gen_total_received / gen_total_expected, 4) if gen_total_expected else None
        ),
        "token_reconciliation_ok_traces": token_ok_traces,
        "token_reconciliation_ok_rate": round(token_ok_traces / n, 4) if n else None,
        "local_token_sums": {"input": local_sum_in, "output": local_sum_out, "total": local_sum_tot},
        "cloud_token_sums": {"input": cloud_sum_in, "output": cloud_sum_out, "total": cloud_sum_tot},
        "cohort_visibility_from_reference_end_s": (
            {
                "all_first_row_visible_s": round(
                    max(first_row_perf.values()) - reference_end_perf, 3
                )
                if len(first_row_perf) == len(tids)
                else None,
                "all_complete_visible_s": round(
                    max(complete_perf.values()) - reference_end_perf, 3
                )
                if len(complete_perf) == len(tids)
                else None,
                "all_stable_complete_visible_s": round(
                    max(stable_complete_perf.values()) - reference_end_perf, 3
                )
                if len(stable_complete_perf) == len(tids)
                else None,
            }
            if reference_end_perf is not None
            else None
        ),
        "readback_api_stats": {
            "api_requests_total": reader.total_requests,
            "api_http_429_count": reader.count_429,
        },
        "visibility_from_client_done_s": {
            "first_row_count": len(first_lat),
            "first_row_p50": pct_or_mean(first_lat, 50),
            "first_row_p95": pct_or_mean(first_lat, 95),
            "first_row_min": round(min(first_lat), 3) if first_lat else None,
            "first_row_max": round(max(first_lat), 3) if first_lat else None,
            "complete_tree_count": len(complete_lat),
            "complete_tree_p50": pct_or_mean(complete_lat, 50),
            "complete_tree_p95": pct_or_mean(complete_lat, 95),
            "complete_tree_min": round(min(complete_lat), 3) if complete_lat else None,
            "complete_tree_max": round(max(complete_lat), 3) if complete_lat else None,
            "stable_complete_count": len(stable_lat),
            "stable_complete_p50": pct_or_mean(stable_lat, 50),
        },
        "per_trace": per_trace,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", type=int)
    parser.add_argument("--database-url")
    parser.add_argument("--iterations", type=int, default=32)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--real-model-pairs", type=int, default=3)
    parser.add_argument("--cloud-deadline-s", type=float, default=240.0)
    parser.add_argument(
        "--output",
        default="experiments/phase05_1_observability/cloud_benchmark.json",
    )
    args = parser.parse_args()
    if args.worker:
        run_worker(args.worker)
        return 0

    db_url_str = args.database_url or os.environ.get("POR_DATABASE_URL", "")
    if not db_url_str:
        raise SystemExit("Provide --database-url (loopback test PostgreSQL)")
    base_db_url = make_url(db_url_str)
    if (base_db_url.host or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Refusing non-loopback database URL (production safety guard)")
    for k in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        if not os.environ.get(k, "").strip():
            raise SystemExit(f"Missing {k} for cloud benchmark")

    cloud_base = (
        os.environ.get("LANGFUSE_BASE_URL", "").strip() or CLOUD_BASE_URL_DEFAULT
    )
    lf_timeout = os.environ.get("LANGFUSE_TIMEOUT", "5").strip() or "5"
    lf_keys = (
        os.environ["LANGFUSE_PUBLIC_KEY"],
        os.environ["LANGFUSE_SECRET_KEY"],
    )
    lf_env = "phase05-1-bench"
    lf_env_real = "phase05-1-bench-real"

    iterations = max(30, args.iterations)
    db_name = "grow_perf_" + uuid4().hex[:12]
    admin = create_engine(base_db_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    db_url = base_db_url.set(database=db_name).render_as_string(hide_password=False)

    sink_server, sink_url, _sink_stats = local_bench.otlp_sink()
    procs: list[subprocess.Popen] = []
    headers = {"Authorization": "Bearer bench-token-0123456789"}
    result: dict = {}

    # Pre-flight: verify real OTLP ingestion + v2 readback works before running load.
    preflight_client = Langfuse(
        public_key=lf_keys[0],
        secret_key=lf_keys[1],
        base_url=cloud_base,
        environment=lf_env,
        timeout=int(lf_timeout),
    )
    pf_t0 = time.perf_counter()
    pf_span = preflight_client.start_observation(
        name="preflight-check", as_type="span", metadata={"status": "completed"}
    )
    pf_span.end()
    preflight_client.flush()
    pf_flush_ms = round((time.perf_counter() - pf_t0) * 1000, 3)
    preflight_client.shutdown()
    preflight_reader = Reader(cloud_base, lf_keys[0], lf_keys[1])
    try:
        pf_deadline = time.perf_counter() + 60
        pf_ok = False
        while time.perf_counter() < pf_deadline:
            try:
                body = preflight_reader.client.get(
                    "/api/public/v2/observations",
                    params={
                        "environment": lf_env,
                        "name": "preflight-check",
                        "fromStartTime": (
                            datetime.now(timezone.utc) - timedelta(minutes=5)
                        ).isoformat(),
                        "toStartTime": (
                            datetime.now(timezone.utc) + timedelta(minutes=1)
                        ).isoformat(),
                        "limit": 5,
                        "fields": "core,basic",
                    },
                )
                if body.status_code == 200 and body.json().get("data"):
                    pf_ok = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(4.0)
    finally:
        preflight_reader.close()
    if not pf_ok:
        raise SystemExit(
            f"Pre-flight OTLP/readback check failed (flush_ms={pf_flush_ms}); "
            "refusing to run benchmark on unhealthy network path."
        )
    print(
        json.dumps({"preflight_ok": True, "preflight_flush_ms": pf_flush_ms}),
        flush=True,
    )

    try:
        # ---------------- Phase 1: fixed mock 3-mode interleaved ----------------
        child_pids: dict[str, int] = {}
        peaks = {"off": 0.0, "local_otlp": 0.0, "cloud": 0.0}
        stop_monitor = threading.Event()
        export_logs: dict[str, Path] = {}
        base_urls: dict[str, str] = {}
        startup_ms: dict[str, float] = {}
        idle_rss: dict[str, float | None] = {}
        procs_by_key: dict[str, subprocess.Popen] = {}

        configs = {
            "off": ("off", False, lf_env, None, False),
            "local_otlp": ("local_otlp", False, lf_env, sink_url, False),
            "cloud": ("cloud", False, lf_env, cloud_base, True),
        }
        for key, (mode, real_m, env_name, url, real_keys) in configs.items():
            proc, base, s_ms, child_pid, exp_log = launch_worker(
                mode,
                db_url=db_url,
                real_model=real_m,
                lf_env=env_name,
                lf_base_url=url,
                lf_keys=lf_keys if real_keys else None,
                lf_timeout=lf_timeout,
            )
            procs.append(proc)
            procs_by_key[key] = proc
            child_pids[key] = child_pid
            startup_ms[key] = s_ms
            export_logs[key] = exp_log
            base_urls[key] = base

        with httpx.Client(timeout=120) as client:
            for key in ("off", "local_otlp", "cloud"):
                for _ in range(args.warmup):
                    run_once_timed(
                        client,
                        base_urls[key],
                        headers,
                        "fixed benchmark question",
                        strict_fixture=True,
                    )
            time.sleep(6.5)
            for key in ("off", "local_otlp", "cloud"):
                rss, _ = local_bench.process_memory_mb(child_pids[key])
                idle_rss[key] = rss

            def monitor():
                while not stop_monitor.is_set():
                    for key in ("off", "local_otlp", "cloud"):
                        rss, _ = local_bench.process_memory_mb(child_pids[key])
                        if rss is not None:
                            peaks[key] = max(peaks[key], rss)
                    time.sleep(0.03)

            mon_thread = threading.Thread(target=monitor, daemon=True)
            mon_thread.start()
            samples: dict[str, list[dict]] = {
                "off": [],
                "local_otlp": [],
                "cloud": [],
            }
            rotations = [
                ("off", "local_otlp", "cloud"),
                ("local_otlp", "cloud", "off"),
                ("cloud", "off", "local_otlp"),
            ]
            t_loop_start_dt = datetime.now(timezone.utc)
            for i in range(iterations):
                for mode in rotations[i % 3]:
                    samples[mode].append(
                        run_once_timed(
                            client,
                            base_urls[mode],
                            headers,
                            "fixed benchmark question",
                            strict_fixture=True,
                        )
                    )
            stop_monitor.set()
            mon_thread.join(timeout=2)
            last_run_wall_epoch = time.time()
            t_loop_end_perf = time.perf_counter()
            final_rss = {}
            for key in ("off", "local_otlp", "cloud"):
                rss, _ = local_bench.process_memory_mb(child_pids[key])
                final_rss[key] = rss

            # Let background flush_interval (5s) and bounded export retries drain
            # naturally without client-triggered flush (covers retry budget).
            time.sleep(50.0)
            post_drain_rss = {}
            for key in ("off", "local_otlp", "cloud"):
                rss, _ = local_bench.process_memory_mb(child_pids[key])
                post_drain_rss[key] = rss

            export_summaries = {
                key: summarize_exports(export_logs[key], last_run_wall_epoch)
                for key in ("off", "local_otlp", "cloud")
            }

        # Read cloud v2 API for the measured cloud traces while workers idle.
        reader = Reader(cloud_base, lf_keys[0], lf_keys[1])
        try:
            fixed_cloud_readback = measure_cloud_for_samples(
                reader,
                samples["cloud"],
                lf_env,
                t_loop_start_dt,
                args.cloud_deadline_s,
                expected_tokens_per_run=(30, 6, 36),
                reference_end_perf=t_loop_end_perf,
                expected_obs_per_trace=7,
            )
            # Sequential single-trace visibility probe (no burst cohort offset).
            probe_items = []
            with httpx.Client(timeout=120) as client:
                for _ in range(5):
                    it = run_once_timed(
                        client,
                        base_urls["cloud"],
                        headers,
                        "fixed benchmark question",
                        strict_fixture=True,
                    )
                    t_first_poll = time.perf_counter()
                    first_row = None
                    complete_at = None
                    from_dt = datetime.fromtimestamp(
                        it["t_run_start_wall"], tz=timezone.utc
                    ) - timedelta(minutes=1)
                    deadline_p = time.perf_counter() + 60
                    while time.perf_counter() < deadline_p:
                        obs = reader.query_trace(it["trace_id"], from_dt, LIGHT_FIELDS)
                        if obs and first_row is None:
                            first_row = time.perf_counter() - it["t_run_end_perf"]
                        if _light_complete(obs, it, 7):
                            complete_at = time.perf_counter() - it["t_run_end_perf"]
                            break
                        time.sleep(2.0)
                    probe_items.append(
                        {
                            "run_id": it["run_id"],
                            "trace_id": it["trace_id"],
                            "first_row_s": round(first_row, 3) if first_row is not None else None,
                            "complete_s": round(complete_at, 3) if complete_at is not None else None,
                            "poll_window_s": round(time.perf_counter() - t_first_poll, 3),
                        }
                    )
            comp_s = [p["complete_s"] for p in probe_items if p["complete_s"] is not None]
            fr_s = [p["first_row_s"] for p in probe_items if p["first_row_s"] is not None]
            sequential_visibility_probe = {
                "note": "5 sequential fixed-mock runs on cloud worker; each polled individually immediately after Run end (no burst cohort offset; includes natural 5s flush_interval batching).",
                "samples": probe_items,
                "first_row_p50_s": pct_or_mean(fr_s, 50),
                "first_row_min_s": round(min(fr_s), 3) if fr_s else None,
                "first_row_max_s": round(max(fr_s), 3) if fr_s else None,
                "complete_p50_s": pct_or_mean(comp_s, 50),
                "complete_min_s": round(min(comp_s), 3) if comp_s else None,
                "complete_max_s": round(max(comp_s), 3) if comp_s else None,
            }
        finally:
            reader.close()

        # Checkpoint phase-1 data before real-model phase so partial failures never lose it.
        checkpoint = {
            "fixed_mock_groups": {
                k: {
                    **{kk: vv for kk, vv in summarize_samples(v).items()},
                    "background_export": export_summaries[k],
                }
                for k, v in samples.items()
            },
            "fixed_cloud_readback": fixed_cloud_readback,
            "sequential_visibility_probe": sequential_visibility_probe,
        }
        ckpt_path = Path(f".tmp/phase05_1_cloud_benchmark_checkpoint_{uuid4().hex[:6]}.json")
        ckpt_path.parent.mkdir(parents=True, exist_ok=True)
        ckpt_path.write_text(json.dumps(checkpoint, ensure_ascii=False, indent=2), encoding="utf-8")

        fixed_groups = {}
        for key in ("off", "local_otlp", "cloud"):
            fixed_groups[key] = {
                "startup_ms": round(startup_ms[key], 3),
                "idle_rss_mib": idle_rss[key],
                "sampled_run_peak_rss_mib": round(peaks[key], 2),
                "final_rss_mib_after_measured": final_rss[key],
                "post_drain_rss_mib": post_drain_rss[key],
                **summarize_samples(samples[key]),
                "background_export": export_summaries[key],
            }

        off_s = fixed_groups["off"]
        loc_s = fixed_groups["local_otlp"]
        cld_s = fixed_groups["cloud"]
        fixed_comparison = {
            "cloud_vs_off_run_p50_pct": round(
                (cld_s["run_p50_ms"] / off_s["run_p50_ms"] - 1) * 100, 3
            ),
            "cloud_vs_off_run_p95_pct": round(
                (cld_s["run_p95_ms"] / off_s["run_p95_ms"] - 1) * 100, 3
            ),
            "cloud_vs_off_first_p50_pct": round(
                (cld_s["first_response_p50_ms"] / off_s["first_response_p50_ms"] - 1)
                * 100,
                3,
            ),
            "cloud_vs_off_idle_rss_mib_diff": round(
                cld_s["idle_rss_mib"] - off_s["idle_rss_mib"], 2
            ),
            "local_otlp_vs_off_run_p50_pct": round(
                (loc_s["run_p50_ms"] / off_s["run_p50_ms"] - 1) * 100, 3
            ),
            "local_otlp_vs_off_run_p95_pct": round(
                (loc_s["run_p95_ms"] / off_s["run_p95_ms"] - 1) * 100, 3
            ),
            "local_otlp_vs_off_idle_rss_mib_diff": round(
                loc_s["idle_rss_mib"] - off_s["idle_rss_mib"], 2
            ),
        }

        # Stop fixed workers cleanly to isolate RSS/CPU for real-model phase.
        for key, proc in procs_by_key.items():
            stop_worker(proc)
        procs.clear()

        # ---------------- Phase 2: small real Bailian joint validation ----------------
        real_procs: dict[str, subprocess.Popen] = {}
        real_bases: dict[str, str] = {}
        real_logs: dict[str, Path] = {}
        try:
            for key, mode, url, use_keys in (
                ("real_off", "real_off", None, False),
                ("real_cloud", "real_cloud", cloud_base, True),
            ):
                proc, base, _s, _pid, exp_log = launch_worker(
                    mode,
                    db_url=db_url,
                    real_model=True,
                    lf_env=lf_env_real,
                    lf_base_url=url,
                    lf_keys=lf_keys if use_keys else None,
                    lf_timeout=lf_timeout,
                )
                procs.append(proc)
                real_procs[key] = proc
                real_bases[key] = base
                real_logs[key] = exp_log

            real_samples = {"real_off": [], "real_cloud": []}
            prompt_real = (
                "请用一句话（不超过40字）解释什么是 Python 生成器，"
                "不需要调用任何工具，直接简短回答。"
            )
            with httpx.Client(timeout=120) as client:
                # 1 warmup pair (not counted in measured stats).
                run_once_timed(
                    client, real_bases["real_off"], headers, prompt_real, strict_fixture=False
                )
                run_once_timed(
                    client, real_bases["real_cloud"], headers, prompt_real, strict_fixture=False
                )
                for i in range(max(0, args.real_model_pairs)):
                    order = ("real_off", "real_cloud") if i % 2 == 0 else ("real_cloud", "real_off")
                    for key in order:
                        real_samples[key].append(
                            run_once_timed(
                                client,
                                real_bases[key],
                                headers,
                                prompt_real,
                                strict_fixture=False,
                            )
                        )
            # Reference time right at the end of last measured real-model Run.
            last_real_wall = time.time()
            last_real_wall_perf = time.perf_counter()
            # Allow background export (flush_interval 5s) to run naturally.
            time.sleep(12.0)

            reader = Reader(cloud_base, lf_keys[0], lf_keys[1])
            try:
                real_cloud_readback = measure_cloud_for_samples(
                    reader,
                    real_samples["real_cloud"],
                    lf_env_real,
                    datetime.now(timezone.utc) - timedelta(minutes=20),
                    args.cloud_deadline_s,
                    expected_tokens_per_run=None,
                    reference_end_perf=last_real_wall_perf,
                )
            finally:
                reader.close()

            real_summary = {
                "model": "qwen-flash (router + business), memory off, stream=True",
                "warmup_pairs": 1,
                "measured_per_group": len(real_samples["real_off"]),
                "note": "Small sample joint validation; P50/P95 are indicative, not a large-N benchmark.",
                "off": summarize_samples(real_samples["real_off"]),
                "cloud": summarize_samples(real_samples["real_cloud"]),
                "cloud_background_export": summarize_exports(
                    real_logs["real_cloud"], last_real_wall
                ),
                "cloud_readback": real_cloud_readback,
            }
            if real_summary["off"]["run_p50_ms"] and real_summary["cloud"]["run_p50_ms"]:
                real_summary["cloud_vs_off_run_p50_pct"] = round(
                    (
                        real_summary["cloud"]["run_p50_ms"]
                        / real_summary["off"]["run_p50_ms"]
                        - 1
                    )
                    * 100,
                    3,
                )
                real_summary["cloud_vs_off_first_p50_pct"] = round(
                    (
                        real_summary["cloud"]["first_response_p50_ms"]
                        / real_summary["off"]["first_response_p50_ms"]
                        - 1
                    )
                    * 100,
                    3,
                )
        finally:
            for key, proc in real_procs.items():
                stop_worker(proc)
            procs.clear()

        import langfuse

        result = {
            "benchmark_type": "langfuse_cloud_interleaved_live",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "environment": {
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "langfuse": langfuse.__version__,
                "cloud_base_url": cloud_base,
                "cloud_tracing_environment_fixed": lf_env,
                "cloud_tracing_environment_real": lf_env_real,
                "langfuse_timeout_s": int(lf_timeout),
                "mock_model_delay_ms": local_bench.MODEL_DELAY_MS,
                "iterations_per_group": iterations,
                "warmup_per_group": args.warmup,
                "run_order": "Latin-square rotation over (off, local_otlp, cloud) so each mode occupies each slot equally and alternates with other modes",
                "cloud_export_config": {
                    "flush_at": 64,
                    "flush_interval_s": 5.0,
                    "observability_enabled_off_group": False,
                },
                "latency_stage_definitions": {
                    "business_request_ms": "client POST /chat start -> SSE first non-whitespace delta (first_response_ms) / SSE done frame (run_ms)",
                    "background_batch_upload_ms": "duration of OTLPSpanExporter.export() per batch on the background BatchSpanProcessor thread",
                    "cloud_visibility_s": "from client receiving SSE done frame (t_run_end_perf) to trace observations queryable via GET /api/public/v2/observations (first row / complete tree / twice-confirmed stable)",
                },
            },
            "fixed_mock_groups": fixed_groups,
            "fixed_mock_comparison": fixed_comparison,
            "fixed_cloud_readback": fixed_cloud_readback,
            "sequential_visibility_probe": sequential_visibility_probe,
            "real_model_joint": real_summary,
        }
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        brief = {
            "fixed_comparison": fixed_comparison,
            "fixed_groups_summary": {
                k: {
                    kk: vv
                    for kk, vv in v.items()
                    if not kk.endswith("_samples")
                }
                for k, v in fixed_groups.items()
            },
            "fixed_cloud_readback_headline": {
                k: v
                for k, v in fixed_cloud_readback.items()
                if k != "per_trace"
            },
            "real_model_joint_summary": {
                k: v
                for k, v in real_summary.items()
                if k != "cloud_readback"
            },
            "real_model_cloud_readback": {
                k: v
                for k, v in real_cloud_readback.items()
                if k != "per_trace"
            },
        }
        print(json.dumps(brief, ensure_ascii=False, indent=2))
        return 0
    finally:
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        for p in procs:
            try:
                p.wait(timeout=35)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            h = getattr(p, "_bench_log_handle", None)
            if h is not None:
                try:
                    h.close()
                except Exception:
                    pass
            ws = getattr(p, "_bench_ws_dir", None)
            if ws:
                shutil.rmtree(ws, ignore_errors=True)
        sink_server.shutdown()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
