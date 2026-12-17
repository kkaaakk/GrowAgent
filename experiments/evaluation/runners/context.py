"""Context engineering evaluation: history compression and L1 externalization."""

from __future__ import annotations

import asyncio
from pathlib import Path

from experiments.evaluation import common
from experiments.evaluation.metrics.text import fact_score, forbidden_hits
from experiments.evaluation.runners import app as harness

STRATEGIES = {
    "full_history": "A",
    "recent_turns": "B",
    "rolling_summary": "C",
    "l1_inline": "D",
    "l1_externalized": "E",
}
HISTORY_STRATEGIES = {"full_history", "recent_turns", "rolling_summary"}
L1_STRATEGIES = {"l1_inline", "l1_externalized"}
INITIAL_MEMORY = {"profile": "", "progress": ""}


def _prepare_force_learning():
    import por.chat as chat

    async def forced_learning(*_args, **_kwargs):
        return "learning"

    chat.classify = forced_learning


async def _rolling_state(settings, turns: list[dict]) -> dict:
    """Replay the frozen history through production ``compress`` turn by turn."""
    from por import models
    from por.agents import compress
    from por.harness import RunMemory
    from por.sessions import Turn

    run = RunMemory("phase04-summary", settings, "context", "phase04-summary")
    turn = Turn(
        conn=None,
        memory=run,
        session=None,
        summary="",
        boundary=0,
        last_route=None,
    )
    triggers = []
    async with models.model_client(settings) as client:
        for index in range(1, len(turns) // 2 + 1):
            prefix = turns[: 2 * index]
            before_boundary = turn.boundary
            before_receipts = len(run.budget.receipts)
            await compress(client, turn, prefix)
            if turn.boundary != before_boundary:
                new_receipts = run.budget.receipts[before_receipts:]
                triggers.append(
                    {
                        "turn": index,
                        "boundary_before": before_boundary,
                        "boundary_after": turn.boundary,
                        "summary_chars": len(turn.summary),
                        "tokens": sum(int(r.get("total_tokens") or 0) for r in new_receipts),
                        "ms": sum(int(r.get("ms") or 0) for r in new_receipts),
                    }
                )
    summary_receipts = [
        receipt for receipt in run.budget.receipts if receipt.get("component") == "summary"
    ]
    return {
        "summary": turn.summary,
        "boundary": turn.boundary,
        "triggers": triggers,
        "trigger_count": len(triggers),
        "summary_tokens": sum(int(r.get("total_tokens") or 0) for r in summary_receipts),
        "summary_input_tokens": sum(int(r.get("input_tokens") or 0) for r in summary_receipts),
        "summary_output_tokens": sum(int(r.get("output_tokens") or 0) for r in summary_receipts),
        "summary_ms": sum(int(r.get("ms") or 0) for r in summary_receipts),
        "summary_calls": len(summary_receipts),
    }


def _model_inputs(usage: dict) -> list[int]:
    return [
        int(receipt.get("input_tokens") or 0)
        for receipt in usage.get("receipts", [])
        if receipt.get("kind") == "model" and receipt.get("status") == "returned"
    ]


def _summarize_history(records: list[dict]) -> dict:
    rows = [row for row in records if row["status"] == "completed"]
    # Summary calls are incurred once per frozen session, not once per question.
    session_extra = {}
    for row in rows:
        if row["summary_extra"].get("session_id"):
            session_extra[row["summary_extra"]["session_id"]] = row["summary_extra"]
    summary_tokens = sum(int(item.get("summary_tokens") or 0) for item in session_extra.values())
    summary_ms = sum(int(item.get("summary_ms") or 0) for item in session_extra.values())
    business_total = sum(row["tokens"]["total"]["total_tokens"] for row in rows)
    by_category: dict[str, dict] = {}
    for row in rows:
        category = row["config"]["question_category"]
        bucket = by_category.setdefault(category, {"count": 0, "correct": 0, "retention": []})
        bucket["count"] += 1
        bucket["correct"] += int(bool(row["metrics"].get("final_qa_correct")))
        bucket["retention"].append(row["metrics"].get("history_retention_rate") or 0)
    for bucket in by_category.values():
        bucket["accuracy"] = round(bucket["correct"] / bucket["count"], 4) if bucket["count"] else None
        bucket["retention_mean"] = common.mean(bucket["retention"])
        bucket.pop("retention")
    return {
        "runs": len(records),
        "completed": len(rows),
        "history_retention_rate": common.mean(
            [row["metrics"].get("history_retention_rate") for row in rows]
        ),
        "final_qa_accuracy": common.mean(
            [row["metrics"].get("final_qa_correct") for row in rows]
        ),
        "forbidden_old_value_rate": common.mean(
            [bool(row["metrics"].get("forbidden_hits")) for row in rows]
        ),
        "by_category": by_category,
        "single_model_input_tokens_mean": round(
            common.mean([row["metrics"].get("single_model_input_tokens") for row in rows]) or 0, 2
        ),
        "peak_context_tokens_mean": round(
            common.mean([row["metrics"].get("peak_context_tokens") for row in rows]) or 0, 2
        ),
        "peak_context_tokens_max": max(
            [row["metrics"].get("peak_context_tokens", 0) for row in rows] or [0]
        ),
        "cumulative_input_tokens": sum(row["tokens"]["total"]["input_tokens"] for row in rows),
        "cumulative_output_tokens": sum(row["tokens"]["total"]["output_tokens"] for row in rows),
        "cumulative_business_tokens": business_total,
        "summary_extra_tokens": summary_tokens,
        "summary_extra_ms": summary_ms,
        "cumulative_total_tokens_including_summary": business_total + summary_tokens,
        "summary_triggers": [
            {
                "session_id": sample,
                "trigger_count": item.get("trigger_count"),
                "triggers": item.get("triggers"),
                "summary_tokens": item.get("summary_tokens"),
                "summary_ms": item.get("summary_ms"),
            }
            for sample, item in session_extra.items()
        ],
        "model_calls_mean": round(
            common.mean([row["tokens"]["total"]["model_calls"] for row in rows]) or 0, 3
        ),
        "tool_calls_mean": round(
            common.mean([row["metrics"].get("tool_call_count", 0) for row in rows]) or 0, 3
        ),
        "latency_response_ms": common.latency_stats(
            [row["latency"].get("response_ms", 0) for row in rows]
        ),
        "latency_full_ms": common.latency_stats([row["latency"].get("full_ms", 0) for row in rows]),
        "cost_cny": round(
            sum(row["cost"]["cnfyuan"] for row in rows)
            + summary_tokens * 0.15 / 1_000_000,
            6,
        ),
    }


def _run_history(args, dataset: dict, output: Path, strategy: str) -> int:
    sessions = common.json.loads(
        (Path(dataset["_directory"]) / dataset["session_file"]).read_text(encoding="utf8")
    )["sessions"]
    model_id = args.model
    database_url = (
        args.database_url
        or "postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase04_context"
    )
    workspace = common.ROOT / ".tmp" / "phase04" / "context" / strategy / "workspace"
    user = getattr(args, "user", None) or f"ctx_{strategy}"
    threshold = 2000 if strategy == "rolling_summary" else 100000000
    env = {
        **harness.DEFAULT_ENV,
        "POR_ENABLE_MEMORY": "false",
        "POR_ENABLE_RAG": "false",
        "POR_ENABLE_TAVILY": "false",
        "POR_WIKI_AUTO_SAVE": "false",
        "POR_MODEL": model_id,
        "POR_ROUTER_MODEL": args.router_model,
        "POR_SUMMARY_MODEL": args.summary_model,
        "POR_RECENT_TURNS": "4",
        "POR_SUMMARY_THRESHOLD_CHARS": str(threshold),
    }
    experiment = common.experiment_id("context", strategy)
    commit = common.git_commit()
    started_at = common.now()
    records = []
    rolling_cache: dict[str, dict] = {}
    with harness.experiment_app(
        user=user,
        env=env,
        database_url=database_url,
        workspace_dir=workspace,
        prepare=_prepare_force_learning,
    ) as handle:
        if strategy == "rolling_summary":
            for session in sessions:
                rolling_cache[session["id"]] = asyncio.run(
                    _rolling_state(handle.settings, session["turns"])
                )
                state = rolling_cache[session["id"]]
                print(
                    f"[{strategy}] {session['id']} triggers={state['trigger_count']} "
                    f"summary_tokens={state['summary_tokens']} boundary={state['boundary']}",
                    flush=True,
                )
        for session in sessions:
            turns = session["turns"]
            user_indices = [i for i, item in enumerate(turns) if item.get("role") == "user"]
            recent_boundary = user_indices[-4] if len(user_indices) > 4 else 0
            for question in session["questions"]:
                harness.reset_workspace(handle, initial_memory=INITIAL_MEMORY, wiki_auto_save=False)
                session_id = handle.create_session()
                if strategy == "full_history":
                    summary, boundary = "", 0
                elif strategy == "recent_turns":
                    summary, boundary = "", recent_boundary
                else:
                    state = rolling_cache[session["id"]]
                    summary, boundary = state["summary"], state["boundary"]
                handle.seed_session(session_id, turns, summary=summary, boundary=boundary)
                response = None
                attempts = 0
                for attempt in range(2):
                    attempts = attempt + 1
                    response = handle.chat(session_id, question["question"])
                    if response["ok"] or response["status"] not in ("error", 429, 502, 503):
                        break
                    if attempt == 0:
                        import time as _time

                        _time.sleep(2)
                record = common.new_record(
                    experiment_id=experiment,
                    module="context",
                    strategy=strategy,
                    dataset_version=dataset["version"],
                    dataset_fingerprint_value=dataset.get("_actual_fingerprint", ""),
                    sample_id=question["id"],
                    model_id=model_id,
                    config={
                        "sub_experiment": "history_compression",
                        "history_strategy": STRATEGIES[strategy],
                        "session": session["id"],
                        "question_category": question["category"],
                        "source_turn": question.get("source_turn"),
                        "frozen_rounds": len(turns) // 2,
                        "recent_turns": 4,
                        "summary_threshold_chars": threshold,
                        "memory_enabled": False,
                        "rag_enabled": False,
                        "router_model": args.router_model,
                        "summary_model": args.summary_model,
                        "summary_state_boundary": boundary,
                    },
                    commit=commit,
                )
                record["session_id"] = session_id
                record["attempts"] = attempts
                record["summary_extra"] = {
                    "session_id": session["id"] if strategy == "rolling_summary" else None,
                    "summary_tokens": rolling_cache.get(session["id"], {}).get("summary_tokens", 0)
                    if strategy == "rolling_summary"
                    else 0,
                    "summary_ms": rolling_cache.get(session["id"], {}).get("summary_ms", 0)
                    if strategy == "rolling_summary"
                    else 0,
                    "trigger_count": rolling_cache.get(session["id"], {}).get("trigger_count", 0)
                    if strategy == "rolling_summary"
                    else 0,
                    "triggers": rolling_cache.get(session["id"], {}).get("triggers", [])
                    if strategy == "rolling_summary"
                    else [],
                }
                if not response["ok"]:
                    record.update(
                        status="failed",
                        error=response.get("error"),
                        failure_reason="execution_error",
                        latency={"wall_ms": response.get("wall_ms", 0)},
                    )
                    records.append(record)
                    print(f"[{strategy}] {question['id']} FAILED {str(response.get('error'))[:200]}", flush=True)
                    continue
                result = response["result"]
                answer = result.get("answer") or ""
                tokens, cost, latency = harness.usage_and_latency(result, response["wall_ms"], model_id)
                inputs = _model_inputs(result.get("usage") or {})
                score = fact_score(answer, question.get("gold_facts") or [])
                forbidden = forbidden_hits(answer, question.get("forbidden") or [])
                correct = bool(score["all_hit"]) and not forbidden
                tool_calls = response["tool_calls"]
                metrics = {
                    "fact_score": score,
                    "forbidden_hits": forbidden,
                    "history_retention_rate": score["rate"],
                    "final_qa_correct": correct,
                    "single_model_input_tokens": max(inputs) if inputs else 0,
                    "peak_context_tokens": max(inputs) if inputs else 0,
                    "input_tokens_per_call": inputs,
                    "model_calls": len(inputs),
                    "tool_call_count": len(tool_calls),
                    "tool_names": [item.get("name") for item in tool_calls],
                }
                record.update(
                    status="completed",
                    answer=answer,
                    tool_calls=[
                        {"agent": item.get("agent"), "name": item.get("name"), "status": item.get("status")}
                        for item in tool_calls
                    ],
                    usage=result.get("usage", {}),
                    tokens=tokens,
                    cost=cost,
                    latency=latency,
                    metrics=metrics,
                    failure_reason=(
                        None
                        if correct
                        else "forbidden_old_value"
                        if forbidden
                        else "history_info_missing"
                    ),
                )
                records.append(record)
                print(
                    f"[{strategy}] {question['id']} correct={correct} "
                    f"input={metrics['single_model_input_tokens']} "
                    f"tokens={tokens['total']['total_tokens']} missing={score['missing']}",
                    flush=True,
                )
    manifest = {
        "experiment_id": experiment,
        "module": "context",
        "sub_experiment": "history_compression",
        "strategy": strategy,
        "strategy_definition": STRATEGIES[strategy],
        "dataset_name": dataset["name"],
        "dataset_version": dataset["version"],
        "dataset_fingerprint": dataset.get("_actual_fingerprint"),
        "model_id": model_id,
        "router_model": args.router_model,
        "summary_model": args.summary_model,
        "git_commit": commit,
        "started_at": started_at,
        "finished_at": common.now(),
        "price_table": common.PRICES,
        "price_note": common.PRICE_NOTE,
        "config": {
            "database_url": database_url,
            "workspace": str(workspace),
            "user": user,
            "recent_turns": 4,
            "summary_threshold_chars": threshold,
            "memory_enabled": False,
            "rag_enabled": False,
            "forced_route": "learning",
            "limit": args.limit,
        },
        "runs": len(records),
        "summary": _summarize_history(records),
    }
    common.write_experiment(output, manifest, records)
    print(f"context strategy {strategy}: {len(records)} runs -> {output}")
    return 0


def _summarize_l1(records: list[dict]) -> dict:
    rows = [row for row in records if row["status"] == "completed"]
    return {
        "runs": len(records),
        "completed": len(rows),
        "single_model_input_tokens_mean": round(
            common.mean([row["metrics"].get("single_model_input_tokens") for row in rows]) or 0, 2
        ),
        "peak_context_tokens_mean": round(
            common.mean([row["metrics"].get("peak_context_tokens") for row in rows]) or 0, 2
        ),
        "peak_context_tokens_max": max(
            [row["metrics"].get("peak_context_tokens", 0) for row in rows] or [0]
        ),
        "cumulative_input_tokens": sum(row["tokens"]["total"]["input_tokens"] for row in rows),
        "cumulative_output_tokens": sum(row["tokens"]["total"]["output_tokens"] for row in rows),
        "cumulative_total_tokens": sum(row["tokens"]["total"]["total_tokens"] for row in rows),
        "summary_extra_tokens": sum(
            row["tokens"]["buckets"]["summary"]["total_tokens"] for row in rows
        ),
        "final_qa_accuracy": common.mean(
            [row["metrics"].get("final_qa_correct") for row in rows]
        ),
        "evidence_reread_attempt_rate": common.mean(
            [row["metrics"].get("reread_attempted") for row in rows]
        ),
        "evidence_reread_success_rate": common.mean(
            [row["metrics"].get("reread_success") for row in rows if row["metrics"].get("reread_attempted")]
        ),
        "extra_tool_calls_mean": round(
            common.mean([row["metrics"].get("reread_calls", 0) for row in rows]) or 0, 3
        ),
        "tool_calls_mean": round(
            common.mean([row["metrics"].get("tool_call_count", 0) for row in rows]) or 0, 3
        ),
        "latency_response_ms": common.latency_stats(
            [row["latency"].get("response_ms", 0) for row in rows]
        ),
        "latency_full_ms": common.latency_stats([row["latency"].get("full_ms", 0) for row in rows]),
        "cost_cny": round(sum(row["cost"]["cnfyuan"] for row in rows), 6),
        "document_retrieval_gold_hit_rate": common.mean(
            [row["metrics"].get("diagnostic_gold_hit") for row in rows]
        ),
    }


def _run_l1(args, dataset: dict, output: Path, strategy: str) -> int:
    tasks = common.read_jsonl(Path(dataset["_directory"]) / "l1_tasks.jsonl")
    if args.limit:
        tasks = tasks[: args.limit]
    model_id = args.model
    database_url = (
        args.database_url
        or "postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase04_context"
    )
    workspace = common.ROOT / ".tmp" / "phase04" / "context" / strategy / "workspace"
    user = getattr(args, "user", None) or f"ctx_{strategy}"
    env = {
        **harness.DEFAULT_ENV,
        "POR_ENABLE_MEMORY": "false",
        "POR_ENABLE_RAG": "true",
        "POR_ENABLE_TAVILY": "false",
        "POR_WIKI_AUTO_SAVE": "false",
        "POR_L1_ENABLED": "true" if strategy == "l1_externalized" else "false",
        "POR_EVIDENCE_PREVIEW_CHARS": "360",
        "POR_MODEL": model_id,
        "POR_ROUTER_MODEL": args.router_model,
        "POR_SUMMARY_MODEL": args.summary_model,
        "POR_RAG_COLLECTION": "grow_knowledge_phase04_context",
    }
    experiment = common.experiment_id("context", strategy)
    commit = common.git_commit()
    started_at = common.now()
    records = []
    with harness.experiment_app(
        user=user,
        env=env,
        database_url=database_url,
        workspace_dir=workspace,
        prepare=_prepare_force_learning,
    ) as handle:
        from por.rag.service import search_documents

        fixtures = [
            {
                "path": relative,
                "title": Path(relative).stem,
            }
            for relative in sorted({doc for task in tasks for doc in task["documents"]})
        ]
        uploaded = harness.upload_fixtures(
            handle,
            Path(dataset["_directory"]),
            fixtures,
            root=Path(dataset["_directory"]) / "l1_documents",
        )
        for task in tasks:
            harness.reset_workspace(handle, initial_memory=INITIAL_MEMORY, wiki_auto_save=False)
            diagnostic = search_documents(handle.settings, user, task["message"], top_k=5)
            gold_ids = {
                row["document_id"] for row in uploaded if row["path"] in task["documents"]
            }
            diagnostic_docs = [row["document_id"] for row in diagnostic["results"]]
            chunks_info = [
                {
                    "document_id": row["document_id"],
                    "chunk_id": row["chunk_id"],
                    "total_chars": len(row["text"]),
                }
                for row in diagnostic["results"]
            ]
            session_id = handle.create_session()
            response = None
            attempts = 0
            for attempt in range(2):
                attempts = attempt + 1
                response = handle.chat(session_id, task["message"])
                if response["ok"] or response["status"] not in ("error", 429, 502, 503):
                    break
                if attempt == 0:
                    import time as _time

                    _time.sleep(2)
            record = common.new_record(
                experiment_id=experiment,
                module="context",
                strategy=strategy,
                dataset_version=dataset["version"],
                dataset_fingerprint_value=dataset.get("_actual_fingerprint", ""),
                sample_id=task["id"],
                model_id=model_id,
                config={
                    "sub_experiment": "l1_externalization",
                    "l1_strategy": STRATEGIES[strategy],
                    "l1_enabled": strategy == "l1_externalized",
                    "evidence_preview_chars": 360,
                    "memory_enabled": False,
                    "rag_enabled": True,
                    "documents": task["documents"],
                    "requires_reread": task.get("requires_reread"),
                    "router_model": args.router_model,
                },
                commit=commit,
            )
            record["session_id"] = session_id
            record["attempts"] = attempts
            record["diagnostic_retrieval"] = {
                "returned": diagnostic["returned"],
                "latency_ms": diagnostic["latency_ms"],
                "documents": diagnostic_docs,
                "gold_hit": bool(gold_ids & set(diagnostic_docs)),
                "max_chunk_chars": max([c["total_chars"] for c in chunks_info] or [0]),
                "chunks": chunks_info,
            }
            if not response["ok"]:
                record.update(
                    status="failed",
                    error=response.get("error"),
                    failure_reason="execution_error",
                    latency={"wall_ms": response.get("wall_ms", 0)},
                )
                records.append(record)
                print(f"[{strategy}] {task['id']} FAILED {str(response.get('error'))[:200]}", flush=True)
                continue
            result = response["result"]
            answer = result.get("answer") or ""
            tokens, cost, latency = harness.usage_and_latency(result, response["wall_ms"], model_id)
            inputs = _model_inputs(result.get("usage") or {})
            score = fact_score(answer, task.get("completion_criteria") or [])
            forbidden = forbidden_hits(answer, [])
            tool_calls = response["tool_calls"]
            tool_names = [item.get("name") for item in tool_calls]
            reread_calls = [
                item for item in tool_calls if item.get("name") in ("read_evidence", "read_document")
            ]
            reread_attempted = bool(reread_calls)
            reread_success = any(item.get("status") == "returned" for item in reread_calls)
            metrics = {
                "fact_score": score,
                "forbidden_hits": forbidden,
                "final_qa_correct": bool(score["all_hit"]) and not forbidden,
                "single_model_input_tokens": max(inputs) if inputs else 0,
                "peak_context_tokens": max(inputs) if inputs else 0,
                "input_tokens_per_call": inputs,
                "model_calls": len(inputs),
                "tool_call_count": len(tool_calls),
                "tool_names": tool_names,
                "search_calls": sum(1 for name in tool_names if name == "search_knowledge"),
                "reread_calls": len(reread_calls),
                "reread_attempted": reread_attempted,
                "reread_success": reread_success if reread_attempted else None,
                "diagnostic_gold_hit": record["diagnostic_retrieval"]["gold_hit"],
            }
            record.update(
                status="completed",
                answer=answer,
                tool_calls=[
                    {"agent": item.get("agent"), "name": item.get("name"), "status": item.get("status")}
                    for item in tool_calls
                ],
                usage=result.get("usage", {}),
                tokens=tokens,
                cost=cost,
                latency=latency,
                metrics=metrics,
                failure_reason=(
                    None
                    if metrics["final_qa_correct"]
                    else "retrieval_miss"
                    if not record["diagnostic_retrieval"]["gold_hit"]
                    else "evidence_not_reread"
                    if strategy == "l1_externalized" and not reread_attempted
                    else "task_incomplete"
                ),
            )
            records.append(record)
            print(
                f"[{strategy}] {task['id']} correct={metrics['final_qa_correct']} "
                f"input={metrics['single_model_input_tokens']} tokens={tokens['total']['total_tokens']} "
                f"tools={tool_names} missing={score['missing']}",
                flush=True,
            )
    manifest = {
        "experiment_id": experiment,
        "module": "context",
        "sub_experiment": "l1_externalization",
        "strategy": strategy,
        "strategy_definition": STRATEGIES[strategy],
        "dataset_name": dataset["name"],
        "dataset_version": dataset["version"],
        "dataset_fingerprint": dataset.get("_actual_fingerprint"),
        "model_id": model_id,
        "router_model": args.router_model,
        "git_commit": commit,
        "started_at": started_at,
        "finished_at": common.now(),
        "price_table": common.PRICES,
        "price_note": common.PRICE_NOTE,
        "config": {
            "database_url": database_url,
            "workspace": str(workspace),
            "user": user,
            "l1_enabled": strategy == "l1_externalized",
            "evidence_preview_chars": 360,
            "memory_enabled": False,
            "rag_enabled": True,
            "forced_route": "learning",
            "limit": args.limit,
        },
        "documents": uploaded,
        "runs": len(records),
        "summary": _summarize_l1(records),
    }
    common.write_experiment(output, manifest, records)
    print(f"context strategy {strategy}: {len(records)} runs -> {output}")
    return 0


def run(args) -> int:
    strategy = args.strategy.lower()
    if strategy not in STRATEGIES:
        raise SystemExit(f"Unknown context strategy {args.strategy}.")
    dataset, _tasks = common.load_dataset(common.dataset_dir("context", args.dataset))
    output = Path(args.output) if args.output else common.RESULTS / "context" / strategy
    output.mkdir(parents=True, exist_ok=True)
    if strategy in HISTORY_STRATEGIES:
        return _run_history(args, dataset, output, strategy)
    return _run_l1(args, dataset, output, strategy)
