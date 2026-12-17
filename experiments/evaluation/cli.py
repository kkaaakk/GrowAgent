"""Unified GrowAgent Phase 04 evaluation entry point.

Examples:
    python -m experiments.evaluation.cli list
    python -m experiments.evaluation.cli run --module routing --strategy A --dataset routing_v1
    python -m experiments.evaluation.cli run --module rag --strategy C --dataset rag_v2 --reset-collection --reindex
    python -m experiments.evaluation.cli report
"""

from __future__ import annotations

import argparse
import json
import sys

from experiments.evaluation import common

MODULES = {
    "memory": ("runners.memory", ["reuse_phase02"]),
    "routing": ("runners.routing", ["A", "B", "C"]),
    "context": (
        "runners.context",
        ["full_history", "recent_turns", "rolling_summary", "l1_inline", "l1_externalized"],
    ),
    "rag": ("runners.rag", ["A", "B", "C", "D"]),
    "wiki": ("runners.wiki", ["A", "B", "A_frozen", "B_frozen"]),
    "trust": ("runners.trust", ["before_fix", "after_fix"]),
    "cost": ("runners.cost", ["phase03_reuse"]),
}


def _load_runner(module: str):
    import importlib

    path, _ = MODULES[module]
    return importlib.import_module(f"experiments.evaluation.{path}")


def list_all() -> int:
    payload = {}
    for module, (_, strategies) in MODULES.items():
        datasets = []
        for manifest_path in sorted(common.DATASETS.glob(f"{module}*/manifest.json")):
            manifest = json.loads(manifest_path.read_text(encoding="utf8"))
            datasets.append(
                {
                    "name": manifest.get("name"),
                    "version": manifest.get("version"),
                    "fingerprint": manifest.get("fingerprint"),
                    "directory": manifest_path.parent.name,
                    "frozen": manifest.get("frozen"),
                    "records": manifest.get("records"),
                }
            )
        payload[module] = {"strategies": strategies, "datasets": datasets}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List evaluation modules, strategies and frozen datasets.")
    run_parser = sub.add_parser("run", help="Run one module strategy on one frozen dataset.")
    run_parser.add_argument("--module", required=True, choices=sorted(MODULES))
    run_parser.add_argument("--strategy", required=True)
    run_parser.add_argument("--dataset", default=None)
    run_parser.add_argument("--model", default="qwen-plus")
    run_parser.add_argument("--router-model", default="qwen-flash")
    run_parser.add_argument("--summary-model", default="qwen-flash")
    run_parser.add_argument("--memory-model", default="qwen-flash")
    run_parser.add_argument("--output", default=None)
    run_parser.add_argument("--database-url", default=None)
    run_parser.add_argument("--user", default=None)
    run_parser.add_argument("--samples", default=None, help="Comma-separated sample IDs to run.")
    run_parser.add_argument("--limit", type=int, default=None)
    run_parser.add_argument("--reset-collection", action="store_true")
    run_parser.add_argument("--reindex", action="store_true")
    report_parser = sub.add_parser("report", help="Aggregate saved results into the unified report.")
    report_parser.add_argument("--output", default=None)
    report_parser.add_argument("--json", default=None)
    args = parser.parse_args(argv)
    if args.command == "list":
        return list_all()
    if args.command == "report":
        from experiments.evaluation import report

        return report.main(args.output, args.json)
    if args.module == "memory":
        pass
    elif args.module == "cost":
        pass
    else:
        _, strategies = MODULES[args.module]
        if args.strategy not in strategies:
            run_parser_like = ", ".join(strategies)
            print(f"Unknown strategy for {args.module}: {args.strategy}. Choose: {run_parser_like}", file=sys.stderr)
            return 2
    runner = _load_runner(args.module)
    return runner.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
