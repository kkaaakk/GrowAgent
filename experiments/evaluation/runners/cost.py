"""Diagnose cost and latency of the frozen 14 Phase 03 real-model runs."""

from __future__ import annotations

import json
from pathlib import Path

from experiments.evaluation import common


def run(args) -> int:
    directory = common.dataset_dir("cost", args.dataset or "cost_v1")
    dataset, _ = common.load_dataset(directory)
    payload = json.loads((directory / "phase03_runs.json").read_text(encoding="utf8"))
    runs = []
    for run in payload["runs"]:
        usage = run.get("usage") or {}
        tokens = common.decompose_usage(usage)
        cost = common.estimate_cost(tokens, "qwen-plus")
        receipts = usage.get("receipts") or []
        model_ms = sum(int(r.get("ms") or 0) for r in receipts if r.get("kind") == "model")
        tool_ms = sum(int(r.get("ms") or 0) for r in receipts if r.get("kind") == "tool")
        events = run.get("events") or []
        tools = [e for e in events if e.get("status") in ("returned", "failed")]
        failures = [e for e in tools if e.get("status") == "failed"]
        memory_update = ((usage.get("memory") or {}).get("update") or {})
        update_ms = int(memory_update.get("ms") or 0)
        search_calls = int(usage.get("search_calls") or 0)
        runs.append(
            {
                "name": run["name"],
                "run_id": run["run_id"],
                "route": run.get("route"),
                "agent": run.get("agent"),
                "tokens": tokens,
                "cost": cost,
                "model_calls": tokens["total"]["model_calls"],
                "business_model_calls": int(usage.get("model_calls") or 0),
                "tool_calls": len(tools),
                "search_calls": search_calls,
                "failed_tools": [
                    {"agent": e.get("agent"), "name": e.get("name")} for e in failures
                ],
                "tool_names": [e.get("name") for e in tools],
                "model_ms": model_ms,
                "tool_ms": tool_ms,
                "active_ms": model_ms + tool_ms,
                "memory_update_ms": update_ms,
                "response_ms": max(0, model_ms + tool_ms - update_ms),
                "memory_status": memory_update.get("status"),
                "total_tokens": tokens["total"]["total_tokens"],
                "returned_tokens": int(usage.get("total_tokens") or 0),
                "answer_has_500ms": "500ms" in (run.get("answer") or ""),
                "answer_chars": len(run.get("answer") or ""),
                "search_limit_errors": 0
                if "search_limit" not in json.dumps(run, ensure_ascii=False)
                else 1,
            }
        )
    ordered = sorted(runs, key=lambda row: row["total_tokens"], reverse=True)
    total_tokens = sum(row["total_tokens"] for row in runs)
    buckets = {
        name: sum(row["tokens"]["buckets"][name]["total_tokens"] for row in runs)
        for name in ("business", "router", "summary", "memory", "other")
    }
    calls = {
        name: sum(row["tokens"]["buckets"][name]["calls"] for row in runs)
        for name in ("business", "router", "summary", "memory", "other")
    }
    summary = {
        "runs": len(runs),
        "total_tokens": total_tokens,
        "persisted_total_tokens": total_tokens,
        "returned_total_tokens": sum(row["returned_tokens"] for row in runs),
        "memory_auxiliary_tokens": buckets["memory"],
        "business_model_calls_returned": sum(row["business_model_calls"] for row in runs),
        "persisted_model_calls": calls["business"] + calls["router"] + calls["memory"] + calls["summary"] + calls["other"],
        "auxiliary_memory_calls": calls["memory"],
        "tokens_by_bucket": buckets,
        "calls_by_bucket": calls,
        "business_share": round(buckets["business"] / total_tokens, 4) if total_tokens else None,
        "router_share": round(buckets["router"] / total_tokens, 4) if total_tokens else None,
        "memory_share": round(buckets["memory"] / total_tokens, 4) if total_tokens else None,
        "cached_tokens": sum(row["tokens"]["total"]["cached_tokens"] for row in runs),
        "estimated_cost_cny": round(sum(row["cost"]["cnfyuan"] for row in runs), 6),
        "model_calls_total": sum(row["model_calls"] for row in runs),
        "tool_calls_total": sum(row["tool_calls"] for row in runs),
        "search_calls_total": sum(row["search_calls"] for row in runs),
        "max_search_calls_single_run": max((row["search_calls"] for row in runs), default=0),
        "search_limit_errors": sum(row["search_limit_errors"] for row in runs),
        "runs_with_search_calls": [
            {"name": row["name"], "search_calls": row["search_calls"]} for row in runs if row["search_calls"]
        ],
        "failed_tool_calls": [
            {"name": row["name"], "failed_tools": row["failed_tools"]}
            for row in runs
            if row["failed_tools"]
        ],
        "memory_update_ms_total": sum(row["memory_update_ms"] for row in runs),
        "active_ms_total": sum(row["active_ms"] for row in runs),
        "response_ms_total": sum(row["response_ms"] for row in runs),
        "memory_update_share_of_active_ms": round(
            sum(row["memory_update_ms"] for row in runs)
            / max(1, sum(row["active_ms"] for row in runs)),
            4,
        ),
        "top_runs": [
            {
                "name": row["name"],
                "total_tokens": row["total_tokens"],
                "business_tokens": row["tokens"]["buckets"]["business"]["total_tokens"],
                "router_tokens": row["tokens"]["buckets"]["router"]["total_tokens"],
                "memory_tokens": row["tokens"]["buckets"]["memory"]["total_tokens"],
                "model_calls": row["model_calls"],
                "tool_calls": row["tool_calls"],
                "search_calls": row["search_calls"],
                "failed_tools": row["failed_tools"],
                "response_ms": row["response_ms"],
                "memory_update_ms": row["memory_update_ms"],
            }
            for row in ordered[:8]
        ],
        "known_runs_persisted_tokens": {
            run["name"]: next(row["total_tokens"] for row in runs if row["name"] == run["name"])
            for run in payload["runs"]
        },
        "known_runs_returned_tokens": {
            run["name"]: next(row["returned_tokens"] for row in runs if row["name"] == run["name"])
            for run in payload["runs"]
        },
        "hits_3_search_limit": sum(1 for row in runs if row["search_calls"] >= 3),
        "max_turns_errors": sum(
            1 for run in payload["runs"] if "MaxTurnsExceeded" in json.dumps(run, ensure_ascii=False)
        ),
    }
    output = Path(args.output) if args.output else common.RESULTS / "cost"
    output.mkdir(parents=True, exist_ok=True)
    manifest = {
        "experiment_id": common.experiment_id("cost", "phase03_reuse"),
        "module": "cost",
        "strategy": "phase03_14_runs",
        "dataset_name": dataset["name"],
        "dataset_version": dataset["version"],
        "dataset_fingerprint": dataset.get("_actual_fingerprint"),
        "source": payload["source"],
        "git_commit": common.git_commit(),
        "finished_at": common.now(),
        "price_table": common.PRICES,
        "price_note": common.PRICE_NOTE,
        "runs": runs,
        "summary": summary,
    }
    common.write_json(output / "manifest.json", manifest)
    common.write_json(output / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"cost diagnosis -> {output}")
    return 0
