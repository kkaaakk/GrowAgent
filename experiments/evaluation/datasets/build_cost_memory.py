"""Freeze the Memory comparison table and Phase 03 14-run usage snapshot."""

from __future__ import annotations

import json

from _build import ROOT, common, freeze

MEMORY_DIR = ROOT / "experiments" / "evaluation" / "datasets" / "memory_v1"
COST_DIR = ROOT / "experiments" / "evaluation" / "datasets" / "cost_v1"

# Values verified against experiments/memory/RESULTS_FILE.md and RESULTS.md on
# 2026-12-17. F is also cross-checked against the committed raw artifacts below.
MEMORY_ROWS = [
    {
        "group": "A1",
        "label": "Mem0 智能提取 + 混合检索",
        "history_dir": "A1_*",
        "memory_model": "qwen-plus",
        "write_precision": 0.711,
        "coverage_recall": 0.978,
        "f1": 0.823,
        "downstream_pass": 12,
        "downstream_total": 25,
        "update_correct_both": 15,
        "update_correct_old_only": 1,
        "update_questions": 20,
        "updates": 100,
        "update_tokens": 858523,
        "answer_tokens": 6179,
        "cumulative_tokens": 864702,
        "cost_actual_cny": 0.2100,
        "cost_full_cny": 0.7026,
        "update_p50_ms": 2453,
        "update_p95_ms": 4117,
        "read_tokens_each": 114.5,
    },
    {
        "group": "E",
        "label": "Mem0 原文存储 + 混合检索",
        "history_dir": "E_*",
        "memory_model": "text-embedding-v4 (infer=False)",
        "write_precision": 0.950,
        "coverage_recall": 1.0,
        "f1": 0.974,
        "downstream_pass": 18,
        "downstream_total": 25,
        "update_correct_both": 19,
        "update_correct_old_only": 0,
        "update_questions": 20,
        "updates": 0,
        "update_tokens": 0,
        "answer_tokens": 4769,
        "cumulative_tokens": 4769,
        "cost_actual_cny": 0.0050,
        "cost_full_cny": 0.0050,
        "update_p50_ms": 164,
        "update_p95_ms": 292,
        "read_tokens_each": 60.4,
    },
    {
        "group": "F",
        "label": "qwen-flash 维护 Markdown + 全量加载",
        "history_dir": "results/file-4654116489",
        "memory_model": "qwen-flash",
        "write_precision": 0.9851,
        "coverage_recall": 0.7778,
        "valid_coverage": 0.8625,
        "f1": 0.8692,
        "valid_f1": 0.9197,
        "downstream_pass": 25,
        "downstream_total": 25,
        "update_correct_both": 2,
        "update_correct_old_only": 1,
        "update_questions": 20,
        "updates": 100,
        "update_tokens": 135664,
        "answer_tokens": 12223,
        "cumulative_tokens": 147887,
        "cost_actual_cny": 0.0634,
        "cost_full_cny": 0.0634,
        "update_p50_ms": 2260,
        "update_p95_ms": 3411,
        "answer_p50_ms": 1293,
        "answer_p95_ms": 1555,
        "read_tokens_each": 358.2,
        "file_avg_chars": 429,
        "file_avg_tokens": 322,
    },
    {
        "group": "A0",
        "label": "Mem0 Plus 生产提示",
        "history_dir": "A0_*",
        "memory_model": "qwen-plus",
        "write_precision": 0.947,
        "coverage_recall": 0.789,
        "f1": 0.861,
        "downstream_pass": 17,
        "downstream_total": 25,
        "update_correct_both": 16,
        "update_correct_old_only": 1,
        "update_questions": 20,
        "updates": 100,
        "update_tokens": 838945,
        "answer_tokens": 5833,
        "cumulative_tokens": 844778,
        "cost_actual_cny": 0.1965,
        "cost_full_cny": 0.6828,
        "update_p50_ms": 2052,
        "update_p95_ms": 2599,
        "read_tokens_each": 102.8,
    },
    {
        "group": "B",
        "label": "Mem0 Flash 逐轮提取",
        "history_dir": "B_*",
        "memory_model": "qwen-flash",
        "write_precision": 0.615,
        "coverage_recall": 0.978,
        "f1": 0.755,
        "downstream_pass": 13,
        "downstream_total": 25,
        "update_correct_both": 8,
        "update_correct_old_only": 3,
        "update_questions": 20,
        "updates": 100,
        "update_tokens": 872270,
        "answer_tokens": 7340,
        "cumulative_tokens": 879610,
        "cost_actual_cny": 0.0803,
        "cost_full_cny": 0.1574,
        "update_p50_ms": 1870,
        "update_p95_ms": 3777,
        "read_tokens_each": 160.9,
    },
    {
        "group": "C",
        "label": "Mem0 Flash 每 3 轮提取",
        "history_dir": "C_*",
        "memory_model": "qwen-flash",
        "write_precision": 0.686,
        "coverage_recall": 1.0,
        "f1": 0.814,
        "downstream_pass": 12,
        "downstream_total": 25,
        "update_correct_both": 10,
        "update_correct_old_only": 3,
        "update_questions": 20,
        "updates": 40,
        "update_tokens": 351859,
        "answer_tokens": 6948,
        "cumulative_tokens": 358807,
        "cost_actual_cny": 0.0471,
        "cost_full_cny": 0.0718,
        "update_p50_ms": 2788,
        "update_p95_ms": 4433,
        "read_tokens_each": 145.6,
    },
    {
        "group": "D",
        "label": "Mem0 Flash 每 5 轮提取",
        "history_dir": "D_*",
        "memory_model": "qwen-flash",
        "write_precision": 0.667,
        "coverage_recall": 0.967,
        "f1": 0.789,
        "downstream_pass": 12,
        "downstream_total": 25,
        "update_correct_both": 11,
        "update_correct_old_only": 3,
        "update_questions": 20,
        "updates": 20,
        "update_tokens": 178257,
        "answer_tokens": 6778,
        "cumulative_tokens": 185035,
        "cost_actual_cny": 0.0374,
        "cost_full_cny": 0.0431,
        "update_p50_ms": 3913,
        "update_p95_ms": 7520,
        "read_tokens_each": 134.9,
    },
]


def main() -> None:
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    COST_DIR.mkdir(parents=True, exist_ok=True)
    common.write_json(
        MEMORY_DIR / "comparison.json",
        {
            "dataset": "memory-v1",
            "version": "memory-v1",
            "source": "experiments/memory/RESULTS_FILE.md + experiments/memory/RESULTS.md (frozen 2026-12-17)",
            "dataset_users": 5,
            "dataset_turns": 20,
            "dataset_sessions": 2,
            "rows": MEMORY_ROWS,
        },
    )
    freeze(
        MEMORY_DIR,
        name="memory-v1",
        version="memory-v1",
        description="Frozen Phase 02 Memory comparison (A1/E/F core, A0/B/C/D boundary), verified from historical artifacts.",
        records="comparison.json",
        extra={"rows": len(MEMORY_ROWS)},
    )
    smoke = ROOT / ".tmp" / "phase03" / "smoke" / "smoke.json"
    if smoke.is_file():
        raw = json.loads(smoke.read_text(encoding="utf8"))
        runs = []
        for run in raw.get("runs", []):
            runs.append(
                {
                    "name": run.get("name"),
                    "run_id": run.get("run_id"),
                    "session_id": run.get("session_id"),
                    "route": run.get("route"),
                    "agent": run.get("agent"),
                    "answer": run.get("answer"),
                    "usage": run.get("usage"),
                    "events": run.get("events"),
                }
            )
        payload = {
            "dataset": "cost-v1",
            "version": "phase03-14-runs",
            "source": ".tmp/phase03/smoke/smoke.json (Phase 03 acceptance log, 2026-12-17)",
            "documents": raw.get("documents", []),
            "runs": runs,
        }
        common.write_json(COST_DIR / "phase03_runs.json", payload)
    else:
        print("WARNING: .tmp/phase03/smoke/smoke.json missing; cost dataset not written")
    if (COST_DIR / "phase03_runs.json").is_file():
        freeze(
            COST_DIR,
            name="cost-v1",
            version="phase03-14-runs",
            description="Frozen snapshot of the 14 Phase 03 real-model acceptance runs for cost and latency diagnosis.",
            records="phase03_runs.json",
            extra={"runs": 14},
        )
        print("cost_v1 frozen")
    print("memory_v1 frozen")


if __name__ == "__main__":
    main()
