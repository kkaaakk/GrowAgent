"""Shared experiment records, dataset fingerprints, usage accounting and I/O."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DATASETS = Path(__file__).resolve().parent / "datasets"
RESULTS = Path(__file__).resolve().parent / "results"

# DashScope price in CNY per million tokens (2026-12-16 Beijing, non-thinking).
# Cache-hit pricing is not published in the frozen Phase 02 report; cached
# tokens are recorded separately and estimated cost uses the full input price.
PRICES = {
    "qwen-plus": {"input": 0.8, "output": 2.0},
    "qwen-flash": {"input": 0.15, "output": 1.5},
}
PRICE_NOTE = (
    "CNY per million tokens, DashScope 2026-12-16 Beijing non-thinking; "
    "qwen-plus input 0.8/output 2.0, qwen-flash input 0.15/output 1.5; "
    "cached tokens recorded separately and costed at full input price."
)


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def git_commit() -> str:
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=10
        )
        return output.strip()
    except Exception:
        return "unknown"


def sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def dataset_fingerprint(directory: Path, *, skip: tuple[str, ...] = ("manifest.json",)) -> dict:
    directory = Path(directory)
    files = []
    digest = sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        relative = path.relative_to(directory).as_posix()
        if relative in skip or "__pycache__" in path.parts:
            continue
        file_digest = sha256_file(path)
        files.append({"path": relative, "sha256": file_digest, "bytes": path.stat().st_size})
        digest.update(relative.encode("utf8"))
        digest.update(b"\0")
        digest.update(file_digest.encode("ascii"))
        digest.update(b"\n")
    return {"fingerprint": digest.hexdigest(), "files": files, "file_count": len(files)}


def dataset_dir(module: str, name: str | None = None) -> Path:
    if name:
        for candidate in (Path(name), DATASETS / name, ROOT / name):
            if candidate.is_dir() and (candidate / "manifest.json").is_file():
                return candidate
        for candidate in sorted(DATASETS.glob(f"{module}*")):
            if candidate.is_dir() and candidate.name == name:
                return candidate
        raise FileNotFoundError(f"Dataset not found: {name}")
    manifests = sorted(DATASETS.glob(f"{module}*/manifest.json"))
    if not manifests:
        raise FileNotFoundError(f"No frozen dataset under {DATASETS} for module {module}")
    return manifests[-1].parent


def load_dataset(directory: Path) -> tuple[dict, list[dict]]:
    directory = Path(directory)
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing dataset manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    actual = dataset_fingerprint(directory, skip=("manifest.json",))
    expected = manifest.get("fingerprint")
    if expected and expected != actual["fingerprint"]:
        raise ValueError(
            f"Dataset fingerprint mismatch for {directory.name}: {expected} != {actual['fingerprint']}"
        )
    records_path = directory / manifest.get("records", "tasks.jsonl")
    items: list[dict] = []
    if records_path.is_file():
        if records_path.suffix == ".json":
            payload = json.loads(records_path.read_text(encoding="utf8"))
            items = payload if isinstance(payload, list) else payload.get("items", [])
        else:
            items = [
                json.loads(line)
                for line in records_path.read_text(encoding="utf8").splitlines()
                if line.strip()
            ]
    manifest["_directory"] = str(directory)
    manifest["_actual_fingerprint"] = actual["fingerprint"]
    return manifest, items


def read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf8").splitlines()
        if line.strip()
    ]


def write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf8",
    )


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False, default=str) + "\n" for row in rows),
        encoding="utf8",
    )


def experiment_id(module: str, strategy: str) -> str:
    stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S")
    return f"phase04-{module}-{strategy}-{stamp}"


def new_record(
    *,
    experiment_id: str,
    module: str,
    strategy: str,
    dataset_version: str,
    dataset_fingerprint_value: str,
    sample_id: str,
    model_id: str,
    config: dict,
    commit: str,
) -> dict:
    return {
        "experiment_id": experiment_id,
        "module": module,
        "strategy": strategy,
        "dataset_version": dataset_version,
        "dataset_fingerprint": dataset_fingerprint_value,
        "sample_id": sample_id,
        "model_id": model_id,
        "config": config,
        "git_commit": commit,
        "timestamp": now(),
        "status": "pending",
        "answer": "",
        "tool_calls": [],
        "usage": {},
        "tokens": {},
        "latency": {},
        "metrics": {},
        "failure_reason": None,
        "error": None,
    }


_EMPTY_BUCKET = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cached_tokens": 0, "ms": 0}


def _add_bucket(bucket: dict, receipt: dict) -> None:
    bucket["calls"] += 1
    bucket["input_tokens"] += int(receipt.get("input_tokens") or 0)
    bucket["output_tokens"] += int(receipt.get("output_tokens") or 0)
    bucket["total_tokens"] += int(receipt.get("total_tokens") or 0)
    bucket["cached_tokens"] += int(receipt.get("cached_tokens") or 0)
    bucket["ms"] += int(receipt.get("ms") or 0)


def decompose_usage(usage: dict | None) -> dict:
    """Split a Run usage block into metric buckets using real provider usage."""
    usage = usage or {}
    buckets = {
        name: dict(_EMPTY_BUCKET)
        for name in ("business", "router", "summary", "memory", "other")
    }
    model_receipts = [r for r in usage.get("receipts", []) if r.get("kind") == "model"]
    unknown = 0
    for receipt in model_receipts:
        component = receipt.get("component", "")
        if component in ("router", "summary", "memory"):
            key = component
        elif component:
            key = "business"
        else:
            key = "other"
        _add_bucket(buckets[key], receipt)
        if receipt.get("status") != "returned" and "total_tokens" not in receipt:
            unknown += 1
    total = {k: sum(b[k] for b in buckets.values()) for k in _EMPTY_BUCKET}
    total["model_calls"] = len(model_receipts)
    total["unknown_model_usage"] = unknown + int(usage.get("unknown_model_usage") or 0)
    return {
        "buckets": buckets,
        "total": total,
        "model_calls": int(usage.get("model_calls") or 0),
        "tool_calls": int(usage.get("tool_calls") or 0),
        "search_calls": int(usage.get("search_calls") or 0),
    }


def estimate_cost(tokens: dict, model_id: str, router_model: str = "qwen-flash") -> dict:
    """Estimate CNY cost from decomposed real token usage."""
    buckets = tokens.get("buckets", {})
    total_cost = 0.0
    detail = {}
    for name in ("business", "other"):
        bucket = buckets.get(name, {})
        price = PRICES.get(model_id, {"input": 0.0, "output": 0.0})
        cost = (
            bucket.get("input_tokens", 0) * price["input"]
            + bucket.get("output_tokens", 0) * price["output"]
        ) / 1_000_000
        detail[name] = round(cost, 6)
        total_cost += cost
    for name in ("router", "summary", "memory"):
        bucket = buckets.get(name, {})
        price = PRICES.get(router_model, {"input": 0.0, "output": 0.0})
        cost = (
            bucket.get("input_tokens", 0) * price["input"]
            + bucket.get("output_tokens", 0) * price["output"]
        ) / 1_000_000
        detail[name] = round(cost, 6)
        total_cost += cost
    return {"cnfyuan": round(total_cost, 6), "buckets": detail}


def percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * ratio)))
    return float(ordered[index])


def latency_stats(values: list[float]) -> dict:
    if not values:
        return {"mean": 0.0, "p50": 0.0, "p95": 0.0, "count": 0}
    return {
        "mean": round(sum(values) / len(values), 2),
        "p50": round(percentile(values, 0.50), 2),
        "p95": round(percentile(values, 0.95), 2),
        "count": len(values),
    }


def mean(values) -> float | None:
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 4) if values else None


class Timer:
    def __init__(self):
        self.started = perf_counter()

    def ms(self) -> float:
        return round((perf_counter() - self.started) * 1000, 2)


def env_guard(**updates) -> dict:
    """Apply environment overrides and return the previous values."""
    previous = {key: os.environ.get(key) for key in updates}
    for key, value in updates.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = str(value)
    return previous


def env_restore(previous: dict) -> None:
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def append_record(output: Path, record: dict) -> None:
    path = Path(output) / "records.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def write_experiment(output: Path, manifest: dict, records: list[dict]) -> None:
    output = Path(output)
    write_jsonl(output / "records.jsonl", records)
    write_json(output / "manifest.json", manifest)
    write_json(output / "summary.json", manifest.get("summary", {}))


def failure_bucket(answer: str = "", metrics: dict | None = None) -> str | None:
    metrics = metrics or {}
    if metrics.get("retrieval_hit") is False:
        return "retrieval_miss"
    if metrics.get("route_correct") is False:
        return "routing_error"
    if metrics.get("faithful") is False:
        return "model_hallucination"
    if metrics.get("wiki_pollution"):
        return "wiki_error"
    if metrics.get("completed") is False:
        return "task_failed"
    return None
