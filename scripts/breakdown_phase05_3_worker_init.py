"""Measure worker child startup/observability initialization phases (Phase 05.3)."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def external_wall_ms(code: str, env: dict[str, str], runs: int = 5) -> dict:
    values = []
    samples = []
    for _ in range(runs):
        started = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr[-300:])
        value = (time.perf_counter() - started) * 1000
        values.append(value)
        samples.append(round(value, 2))
    return {
        "median_ms": round(statistics.median(values), 2),
        "min_ms": round(min(values), 2),
        "max_ms": round(max(values), 2),
        "samples_ms": samples,
    }


def median_ms(code: str, env: dict[str, str], runs: int = 5) -> dict:
    values = []
    samples = []
    for _ in range(runs):
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr[-300:])
        value = float(proc.stdout.strip().splitlines()[-1])
        values.append(value)
        samples.append(round(value, 2))
    return {
        "median_ms": round(statistics.median(values), 2),
        "min_ms": round(min(values), 2),
        "max_ms": round(max(values), 2),
        "samples_ms": samples,
    }


def main() -> int:
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "OPENAI_AGENTS_DISABLE_TRACING": "1",
        "OBSERVABILITY_ENABLED": "true",
        "LANGFUSE_PUBLIC_KEY": "pk-breakdown",
        "LANGFUSE_SECRET_KEY": "sk-breakdown",
        "LANGFUSE_BASE_URL": "http://127.0.0.1:9",
        "LANGFUSE_TIMEOUT": "1",
        "LANGFUSE_TRACING_ENVIRONMENT": "phase05-3-breakdown",
    }
    env_off = {**env, "OBSERVABILITY_ENABLED": "false"}
    result = {
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "runs_per_phase": 5,
        "phases": {
            "python_process_start_wall": external_wall_ms("pass", env_off),
            "import_por_rag_worker": median_ms(
                "import time; t=time.perf_counter(); import por.rag.worker; print((time.perf_counter()-t)*1000)",
                env_off,
            ),
            "import_langfuse": median_ms(
                "import time; t=time.perf_counter(); import langfuse; print((time.perf_counter()-t)*1000)",
                env_off,
            ),
            "build_langfuse_client_from_fresh_process": median_ms(
                "import time; from por import observability; "
                "t=time.perf_counter(); c=observability._build_client("
                "public_key='pk-x',secret_key='sk-x',base_url='http://127.0.0.1:9',"
                "environment='b',timeout=1); print((time.perf_counter()-t)*1000); "
                "c.shutdown()",
                env_off,
            ),
            "stream_child_start_task_and_stage": median_ms(
                (
                    "import time, io, contextlib\n"
                    "from por import observability\n"
                    "from por.config import Settings\n"
                    "s=Settings(provider='dashscope', model='qwen-plus', observability_enabled=True)\n"
                    "buf=io.StringIO()\n"
                    "t=time.perf_counter()\n"
                    "with contextlib.redirect_stdout(buf):\n"
                    "    tel=observability.start_worker_task(s, document_id='doc', attempt_key='doc:g1')\n"
                    "    with tel.step('rag.parse', {'fileType': 'txt'}) as st:\n"
                    "        st.set(parseMethod='local_txt')\n"
                    "    tel.finish(status='completed')\n"
                    "print((time.perf_counter()-t)*1000)\n"
                ),
                {**env, "POR_WORKER_STREAM_TELEMETRY": "1"},
            ),
        },
        "notes": {
            "stream_child_mode": "OBSERVABILITY_ENABLED=true + POR_WORKER_STREAM_TELEMETRY=1; imports no Langfuse/OTel",
            "build_client": "includes `from langfuse import Langfuse`, TracerProvider and API client construction",
            "legacy_phase05_2_child_overhead_ms": 2281,
        },
    }
    out = ROOT / "experiments/phase05_3_observability/worker_init_breakdown.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
