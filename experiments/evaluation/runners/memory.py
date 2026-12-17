"""Aggregate frozen Phase 02 Memory experiment results (A1 / E / F)."""

from __future__ import annotations

import json
from pathlib import Path

from experiments.evaluation import common


def run(args) -> int:
    directory = common.dataset_dir("memory", args.dataset or "memory_v1")
    dataset, _ = common.load_dataset(directory)
    payload = json.loads((directory / "comparison.json").read_text(encoding="utf8"))
    rows = {row["group"]: row for row in payload["rows"]}
    for group in ("A1", "E", "F"):
        if group not in rows:
            raise SystemExit(f"Missing Memory group {group}")
    # Cross-check F against committed raw Phase 02 artifacts.
    artifact_dir = common.ROOT / "experiments" / "memory" / "results" / "file-4654116489"
    summary = json.loads((artifact_dir / "summary.json").read_text(encoding="utf8"))
    score = json.loads((artifact_dir / "score_file.json").read_text(encoding="utf8"))
    f_row = rows["F"]
    checks = {
        "cumulative_tokens": (f_row["cumulative_tokens"], summary["cumulative_tokens"]),
        "update_tokens": (f_row["update_tokens"], summary["update_llm"]["total"]),
        "answer_tokens": (f_row["answer_tokens"], summary["answer"]["total"]),
        "write_precision": (round(f_row["write_precision"], 4), round(score["precision"], 4)),
        "downstream_pass": (f_row["downstream_pass"], score["answers"]["background"] + score["answers"]["career"] + score["answers"]["recent"] + score["answers"]["project"] + score["answers"]["unknown"]),
        "old_only": (f_row["update_correct_old_only"], score["old_only"]),
        "both": (f_row["update_correct_both"], score["both"]),
    }
    mismatches = {key: pair for key, pair in checks.items() if pair[0] != pair[1]}
    if mismatches:
        raise SystemExit(f"F row does not match frozen artifacts: {mismatches}")
    a1, e = rows["A1"], rows["E"]

    def update_correct_rate(row: dict) -> float:
        return round(
            1 - (row["update_correct_both"] + row["update_correct_old_only"]) / row["update_questions"],
            4,
        )

    derived = {
        "f_vs_a1_token_reduction_rate": round(
            1 - f_row["cumulative_tokens"] / a1["cumulative_tokens"], 4
        ),
        "f_vs_a1_update_token_reduction_rate": round(
            1 - f_row["update_tokens"] / a1["update_tokens"], 4
        ),
        "f_vs_a1_cost_reduction_rate": round(
            1 - f_row["cost_actual_cny"] / a1["cost_actual_cny"], 4
        ),
        "f_vs_e_token_multiple": round(f_row["cumulative_tokens"] / e["cumulative_tokens"], 2),
        "f_vs_e_cost_multiple": round(f_row["cost_actual_cny"] / e["cost_actual_cny"], 2),
        "f_vs_e_precision_delta": round(f_row["write_precision"] - e["write_precision"], 4),
        "f_vs_a1_downstream_delta": f_row["downstream_pass"] - a1["downstream_pass"],
        "f_vs_e_downstream_delta": f_row["downstream_pass"] - e["downstream_pass"],
        "update_correct_rate": {
            "A1": update_correct_rate(a1),
            "E": update_correct_rate(e),
            "F": update_correct_rate(f_row),
        },
        "artifact_checks": checks,
    }
    output = Path(args.output) if args.output else common.RESULTS / "memory"
    output.mkdir(parents=True, exist_ok=True)
    manifest = {
        "experiment_id": common.experiment_id("memory", "reuse"),
        "module": "memory",
        "strategy": "reuse_phase02",
        "dataset_name": dataset["name"],
        "dataset_version": dataset["version"],
        "dataset_fingerprint": dataset.get("_actual_fingerprint"),
        "git_commit": common.git_commit(),
        "finished_at": common.now(),
        "source": payload["source"],
        "artifact_checks": checks,
        "rows": payload["rows"],
        "derived": derived,
        "runs": 0,
        "summary": {
            "core_groups": ["A1", "E", "F"],
            "precision": {k: rows[k]["write_precision"] for k in ("A1", "E", "F")},
            "downstream_pass": {k: rows[k]["downstream_pass"] for k in ("A1", "E", "F")},
            "cumulative_tokens": {k: rows[k]["cumulative_tokens"] for k in ("A1", "E", "F")},
            "cost_actual_cny": {k: rows[k]["cost_actual_cny"] for k in ("A1", "E", "F")},
            "derived": derived,
        },
    }
    common.write_json(output / "manifest.json", manifest)
    common.write_json(output / "summary.json", manifest["summary"])
    print(json.dumps(manifest["summary"], ensure_ascii=False, indent=2))
    print(f"memory summary -> {output}")
    return 0
