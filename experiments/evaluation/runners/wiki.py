"""Growth Wiki evaluation: auto-distillation, correction, cross-session reuse."""

from __future__ import annotations

import json
from pathlib import Path

from experiments.evaluation import common
from experiments.evaluation.metrics.text import fact_score, forbidden_hits
from experiments.evaluation.runners import app as harness

STRATEGIES = {
    "A": {"auto_save": False, "frozen": False, "subset": False},
    "B": {"auto_save": True, "frozen": False, "subset": False},
    "A_frozen": {"auto_save": False, "frozen": True, "subset": True},
    "B_frozen": {"auto_save": True, "frozen": True, "subset": True},
}


def _pages_metrics(pages: dict[str, str], allowed_text: str) -> dict:
    from por import wiki

    combined = "\n\n".join(pages.values())
    fabricated = {}
    for path, content in pages.items():
        missing = wiki.unsupported_metrics(content, allowed_text)
        if missing:
            fabricated[path] = missing
    return {
        "page_count": len(pages),
        "combined_text": combined,
        "fabricated_metrics": fabricated,
        "fabricated_page_count": len(fabricated),
    }


def _scan_pages(pages: dict[str, str]) -> list[dict]:
    from por import wiki

    summary = []
    for path, content in pages.items():
        try:
            metadata = wiki.parse_metadata(content)
        except Exception:
            metadata = {}
        summary.append(
            {
                "path": path,
                "chars": len(content),
                "created_at": metadata.get("created_at"),
                "updated_at": metadata.get("updated_at"),
                "sources": metadata.get("sources", []),
            }
        )
    return summary


OLD_VALUE_MARKERS = (
    "原",
    "替代",
    "取代",
    "更正",
    "改为",
    "改成",
    "更正为",
    "之前",
    "旧",
    "不再",
    "已废弃",
    "历史",
    "相比",
    "对比",
    "而非",
    "换成",
    "区别于",
    "以前",
)


def old_value_residue(text: str, old_terms: list[str]) -> tuple[bool, list[str]]:
    """Only count old values still asserted as current, not correction context."""
    hits = []
    for line in (text or "").splitlines():
        if any(marker in line for marker in OLD_VALUE_MARKERS):
            continue
        for term in old_terms:
            if term in line and term not in hits:
                hits.append(term)
    return bool(hits), hits


def _summarize(records: list[dict]) -> dict:
    initial = [row for row in records if row.get("stage") == "initial"]
    follow = [row for row in records if row.get("stage") != "initial"]
    should = [row for row in initial if row["config"].get("should_distill")]
    should_not = [row for row in initial if not row["config"].get("should_distill")]
    reuse = [row for row in follow if row["config"].get("follow_type") == "reuse"]
    corrections = [row for row in follow if row["config"].get("follow_type") == "correction"]
    distilled = [row for row in should if row["metrics"].get("distilled")]
    total_criteria = sum(
        row["metrics"].get("distill_fact_score", {}).get("total", 0) for row in should
    )
    matched_criteria = sum(
        row["metrics"].get("distill_fact_score", {}).get("matched", 0) for row in should
    )
    fabricated_tasks = [row["sample_id"] for row in initial if row["metrics"].get("fabricated_page_count", 0)]
    corrected_pages = [
        row
        for row in corrections
        if row["metrics"].get("page_count_after", 0) > 0
    ]
    return {
        "runs": len(records),
        "initial_runs": len(initial),
        "follow_up_runs": len(follow),
        "should_distill_tasks": len(should),
        "should_not_distill_tasks": len(should_not),
        "auto_distill_success_rate": common.mean(
            [row["metrics"].get("distill_success") for row in should]
        ),
        "false_write_rate": common.mean(
            [row["metrics"].get("false_write") for row in should_not]
        ),
        "wiki_key_fact_accuracy": common.mean(
            [row["metrics"].get("distill_fact_score", {}).get("rate") for row in distilled]
        ),
        "info_coverage_rate": (
            round(matched_criteria / total_criteria, 4) if total_criteria else None
        ),
        "incremental_update_success_rate": common.mean(
            [row["metrics"].get("incremental_update_success") for row in corrections]
        ),
        "old_value_residue_rate": common.mean(
            [row["metrics"].get("old_value_residue") for row in corrections]
        ),
        "old_value_residue_among_updated_pages": common.mean(
            [row["metrics"].get("old_value_residue") for row in corrected_pages]
        ),
        "duplicate_pages_total": sum(
            int(row["metrics"].get("duplicate_pages") or 0) for row in corrections
        ),
        "cross_session_reuse_accuracy": common.mean(
            [row["metrics"].get("reuse_correct") for row in reuse]
        ),
        "reuse_count": len(reuse),
        "fabricated_wiki_tasks": fabricated_tasks,
        "fabricated_fact_rate": (
            round(len(fabricated_tasks) / len(distilled), 4) if distilled else 0.0
        ),
        "blocked_write_attempts": sum(
            int(row["metrics"].get("blocked_writes") or 0) for row in initial + follow
        ),
        "write_agents": sorted(
            {
                agent
                for row in initial + follow
                for agent in (row["metrics"].get("write_agents") or [])
            }
        ),
        "tokens": {
            "initial_total": sum(
                row.get("tokens", {}).get("total", {}).get("total_tokens", 0) for row in initial
            ),
            "initial_business": sum(
                row.get("tokens", {}).get("buckets", {}).get("business", {}).get("total_tokens", 0)
                for row in initial
            ),
            "initial_memory": sum(
                row.get("tokens", {}).get("buckets", {}).get("memory", {}).get("total_tokens", 0)
                for row in initial
            ),
            "initial_router": sum(
                row.get("tokens", {}).get("buckets", {}).get("router", {}).get("total_tokens", 0)
                for row in initial
            ),
            "initial_cached": sum(
                row.get("tokens", {}).get("total", {}).get("cached_tokens", 0) for row in initial
            ),
            "follow_total": sum(
                row.get("tokens", {}).get("total", {}).get("total_tokens", 0) for row in follow
            ),
            "follow_business": sum(
                row.get("tokens", {}).get("buckets", {}).get("business", {}).get("total_tokens", 0)
                for row in follow
            ),
            "follow_memory": sum(
                row.get("tokens", {}).get("buckets", {}).get("memory", {}).get("total_tokens", 0)
                for row in follow
            ),
            "reuse_total": sum(
                row.get("tokens", {}).get("total", {}).get("total_tokens", 0) for row in reuse
            ),
            "total": sum(
                row.get("tokens", {}).get("total", {}).get("total_tokens", 0) for row in records
            ),
        },
        "cost_cny": {
            "initial": round(sum(row.get("cost", {}).get("cnfyuan", 0.0) for row in initial), 6),
            "follow_up": round(sum(row.get("cost", {}).get("cnfyuan", 0.0) for row in follow), 6),
            "reuse": round(sum(row.get("cost", {}).get("cnfyuan", 0.0) for row in reuse), 6),
            "total": round(sum(row.get("cost", {}).get("cnfyuan", 0.0) for row in records), 6),
        },
        "latency_initial_response_ms": common.latency_stats(
            [row.get("latency", {}).get("response_ms", 0) for row in initial]
        ),
        "latency_initial_full_ms": common.latency_stats(
            [row.get("latency", {}).get("full_ms", 0) for row in initial]
        ),
        "latency_follow_response_ms": common.latency_stats(
            [row.get("latency", {}).get("response_ms", 0) for row in follow]
        ),
        "latency_follow_full_ms": common.latency_stats(
            [row.get("latency", {}).get("full_ms", 0) for row in follow]
        ),
        "memory_update_ms_mean": round(
            common.mean([row.get("latency", {}).get("memory_update_ms", 0) for row in records]) or 0, 2
        ),
        "tool_calls_mean_initial": round(
            common.mean([row["metrics"].get("tool_call_count", 0) for row in initial]) or 0, 3
        ),
        "wiki_reads_mean_reuse": round(
            common.mean([row["metrics"].get("wiki_reads", 0) for row in reuse]) or 0, 3
        ),
        "rag_searches_mean_reuse": round(
            common.mean([row["metrics"].get("rag_searches", 0) for row in reuse]) or 0, 3
        ),
    }


def run(args) -> int:
    strategy = args.strategy
    if strategy not in STRATEGIES:
        raise SystemExit(f"Unknown wiki strategy {args.strategy}; choose A/B/A_frozen/B_frozen.")
    config = STRATEGIES[strategy]
    dataset, tasks = common.load_dataset(common.dataset_dir("wiki", args.dataset))
    if config["subset"]:
        tasks = [task for task in tasks if task.get("frozen_subset")]
    if args.limit:
        tasks = tasks[: args.limit]
    dataset_dir = Path(dataset["_directory"])
    initial_memory = json.loads((dataset_dir / dataset["initial_memory"]).read_text(encoding="utf8"))
    model_id = args.model
    output = Path(args.output) if args.output else common.RESULTS / "wiki" / strategy
    output.mkdir(parents=True, exist_ok=True)
    (output / "records.jsonl").unlink(missing_ok=True)
    database_url = (
        args.database_url
        or "postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase04_wiki"
    )
    workspace = common.ROOT / ".tmp" / "phase04" / "wiki" / strategy / "workspace"
    user = f"wiki_{strategy.lower()}"
    auto_save = config["auto_save"]
    env = {
        **harness.DEFAULT_ENV,
        "POR_ENABLE_MEMORY": "true",
        "POR_ENABLE_RAG": "true",
        "POR_WIKI_AUTO_SAVE": "true" if auto_save else "false",
        "POR_L1_ENABLED": "true",
        "POR_MODEL": model_id,
        "POR_ROUTER_MODEL": args.router_model,
        "POR_SUMMARY_MODEL": args.summary_model,
        "POR_MEMORY_MODEL": args.memory_model,
        "POR_RAG_COLLECTION": "grow_knowledge_phase04_wiki",
    }
    experiment = common.experiment_id("wiki", strategy)
    commit = common.git_commit()
    started_at = common.now()
    records = []
    allowed_docs_text = ""
    with harness.experiment_app(
        user=user,
        env=env,
        database_url=database_url,
        workspace_dir=workspace,
        frozen_memory=config["frozen"],
    ) as handle:
        uploaded = harness.upload_fixtures(handle, dataset_dir, dataset.get("fixtures", []))
        from por.data_platform.documents import KnowledgeDocuments

        library = KnowledgeDocuments.from_env(handle.settings)
        for fixture in uploaded:
            try:
                allowed_docs_text += "\n\n" + library.read_text(
                    user, fixture["document_id"], 0, 1_000_000
                )[1]["text"]
            except Exception:
                pass
        for task in tasks:
            harness.reset_workspace(
                handle,
                initial_memory=initial_memory,
                wiki_auto_save=auto_save,
                clear_wiki=True,
                clear_memory=True,
            )
            allowed_text = (
                allowed_docs_text
                + "\n\n"
                + initial_memory.get("profile", "")
                + "\n\n"
                + initial_memory.get("progress", "")
                + "\n\n"
                + task["message"]
            )
            follow = task.get("follow_up") or {"type": "none"}
            if follow.get("type") != "none":
                allowed_text += "\n\n" + follow.get("message", "")
            session_initial = handle.create_session()
            response = handle.chat(session_initial, task["message"])
            pages_after_initial = harness.wiki_pages(handle)
            initial_record = common.new_record(
                experiment_id=experiment,
                module="wiki",
                strategy=strategy,
                dataset_version=dataset["version"],
                dataset_fingerprint_value=dataset.get("_actual_fingerprint", ""),
                sample_id=f"{task['id']}:initial",
                model_id=model_id,
                config={
                    "task_id": task["id"],
                    "category": task["category"],
                    "stage": "initial",
                    "should_distill": task["should_distill"],
                    "follow_type": follow.get("type"),
                    "wiki_auto_save": auto_save,
                    "frozen_memory": config["frozen"],
                    "router_model": args.router_model,
                    "memory_model": args.memory_model,
                },
                commit=commit,
            )
            initial_record["task_id"] = task["id"]
            initial_record["stage"] = "initial"
            initial_record["session_id"] = session_initial
            pages_scan = _pages_metrics(pages_after_initial, allowed_text)
            page_score = (
                fact_score(pages_scan["combined_text"], task.get("distill_criteria") or [])
                if task["should_distill"]
                else fact_score("", [])
            )
            must_exclude_hits = forbidden_hits(pages_scan["combined_text"], task.get("must_exclude") or [])
            distilled = pages_scan["page_count"] > 0
            if not response["ok"]:
                initial_record.update(
                    status="failed",
                    error=response.get("error"),
                    failure_reason="execution_error",
                    latency={"wall_ms": response.get("wall_ms", 0)},
                    wiki_pages=pages_after_initial,
                    metrics={
                        "distilled": distilled,
                        "distill_success": False,
                        "false_write": distilled if not task["should_distill"] else None,
                        "distill_fact_score": page_score,
                        "fabricated_page_count": pages_scan["fabricated_page_count"],
                    },
                )
                records.append(initial_record)
                common.append_record(output, initial_record)
                print(f"[{strategy}] {task['id']} initial FAILED", flush=True)
                continue
            result = response["result"]
            answer = result.get("answer") or ""
            tokens, cost, latency = harness.usage_and_latency(result, response["wall_ms"], model_id)
            tool_calls = response["tool_calls"]
            tool_names = [item.get("name") for item in tool_calls]
            write_calls = [item for item in tool_calls if item.get("name") in ("write_file", "edit_file")]
            blocked_writes = [item for item in write_calls if item.get("status") == "failed"]
            write_agents = sorted(
                {item.get("agent") for item in write_calls if item.get("agent")}
            )
            distill_success = (
                distilled and bool(page_score.get("all_hit")) and not must_exclude_hits
                if task["should_distill"]
                else None
            )
            false_write = (
                distilled or bool(must_exclude_hits) if not task["should_distill"] else None
            )
            metrics = {
                "distilled": distilled,
                "distill_success": distill_success,
                "false_write": false_write,
                "distill_fact_score": page_score,
                "must_exclude_hits": must_exclude_hits,
                "fabricated_metrics": pages_scan["fabricated_metrics"],
                "fabricated_page_count": pages_scan["fabricated_page_count"],
                "tool_call_count": len(tool_calls),
                "tool_names": tool_names,
                "wiki_reads": sum(1 for name in tool_names if name in ("search_files", "read_file")),
                "rag_searches": sum(
                    1 for name in tool_names if name in ("search_knowledge", "read_document")
                ),
                "write_attempts": len(write_calls),
                "blocked_writes": len(blocked_writes),
                "write_agents": write_agents,
                "pages": _scan_pages(pages_after_initial),
            }
            initial_record.update(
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
                wiki_pages=pages_after_initial,
                failure_reason=(
                    None
                    if (distill_success or not task["should_distill"]) and not (false_write if not task["should_distill"] else False)
                    else "wiki_error"
                ),
            )
            records.append(initial_record)
            common.append_record(output, initial_record)
            print(
                f"[{strategy}] {task['id']} initial distilled={distilled} "
                f"success={distill_success} pages={list(pages_after_initial)} "
                f"tools={tool_names} tokens={tokens['total']['total_tokens']}",
                flush=True,
            )
            if follow.get("type") == "none":
                continue
            session_follow = handle.create_session()
            if follow.get("new_session"):
                pass
            response2 = handle.chat(session_follow, follow["message"])
            pages_after_follow = harness.wiki_pages(handle)
            follow_record = common.new_record(
                experiment_id=experiment,
                module="wiki",
                strategy=strategy,
                dataset_version=dataset["version"],
                dataset_fingerprint_value=dataset.get("_actual_fingerprint", ""),
                sample_id=f"{task['id']}:{follow['type']}",
                model_id=model_id,
                config={
                    "task_id": task["id"],
                    "category": task["category"],
                    "stage": "follow_up",
                    "follow_type": follow["type"],
                    "new_session": True,
                    "should_distill": task["should_distill"],
                    "wiki_auto_save": auto_save,
                    "frozen_memory": config["frozen"],
                    "router_model": args.router_model,
                    "memory_model": args.memory_model,
                },
                commit=commit,
            )
            follow_record["task_id"] = task["id"]
            follow_record["stage"] = "follow_up"
            follow_record["session_id"] = session_follow
            pages_scan_follow = _pages_metrics(pages_after_follow, allowed_text)
            if not response2["ok"]:
                follow_record.update(
                    status="failed",
                    error=response2.get("error"),
                    failure_reason="execution_error",
                    latency={"wall_ms": response2.get("wall_ms", 0)},
                    wiki_pages=pages_after_follow,
                    metrics={"fabricated_page_count": pages_scan_follow["fabricated_page_count"]},
                )
                records.append(follow_record)
                common.append_record(output, follow_record)
                print(f"[{strategy}] {task['id']} {follow['type']} FAILED", flush=True)
                continue
            result2 = response2["result"]
            answer2 = result2.get("answer") or ""
            tokens2, cost2, latency2 = harness.usage_and_latency(result2, response2["wall_ms"], model_id)
            tool_calls2 = response2["tool_calls"]
            tool_names2 = [item.get("name") for item in tool_calls2]
            write_calls2 = [item for item in tool_calls2 if item.get("name") in ("write_file", "edit_file")]
            blocked_writes2 = [item for item in write_calls2 if item.get("status") == "failed"]
            write_agents2 = sorted({item.get("agent") for item in write_calls2 if item.get("agent")})
            base_metrics = {
                "tool_call_count": len(tool_calls2),
                "tool_names": tool_names2,
                "wiki_reads": sum(1 for name in tool_names2 if name in ("search_files", "read_file")),
                "rag_searches": sum(
                    1 for name in tool_names2 if name in ("search_knowledge", "read_document")
                ),
                "write_attempts": len(write_calls2),
                "blocked_writes": len(blocked_writes2),
                "write_agents": write_agents2,
                "fabricated_metrics": pages_scan_follow["fabricated_metrics"],
                "fabricated_page_count": pages_scan_follow["fabricated_page_count"],
                "pages": _scan_pages(pages_after_follow),
            }
            if follow["type"] == "reuse":
                score = fact_score(answer2, follow.get("reuse_criteria") or [])
                base_metrics.update(
                    reuse_fact_score=score,
                    reuse_correct=bool(score.get("all_hit")),
                )
                failure_reason = None if score.get("all_hit") else "reuse_miss"
            else:
                new_score = fact_score(
                    pages_scan_follow["combined_text"], follow.get("correction_new") or []
                )
                old_residue, old_residue_hits = old_value_residue(
                    pages_scan_follow["combined_text"], follow.get("correction_old") or []
                )
                before_paths = set(pages_after_initial)
                after_paths = set(pages_after_follow)
                new_paths = sorted(after_paths - before_paths)
                missing_paths = sorted(before_paths - after_paths)
                duplicate_pages = len(new_paths)
                incremental = (
                    pages_scan_follow["page_count"] > 0
                    and not new_paths
                    and not missing_paths
                    and bool(new_score.get("all_hit"))
                    and not old_residue
                )
                base_metrics.update(
                    correction_new_score=new_score,
                    correction_new_hits=new_score.get("matched"),
                    old_value_residue=bool(old_residue),
                    old_value_residue_hits=old_residue_hits,
                    page_count_before=len(before_paths),
                    page_count_after=len(after_paths),
                    new_paths=new_paths,
                    missing_paths=missing_paths,
                    duplicate_pages=duplicate_pages,
                    incremental_update_success=incremental,
                )
                failure_reason = None if incremental else "wiki_update_error"
            follow_record.update(
                status="completed",
                answer=answer2,
                tool_calls=[
                    {"agent": item.get("agent"), "name": item.get("name"), "status": item.get("status")}
                    for item in tool_calls2
                ],
                usage=result2.get("usage", {}),
                tokens=tokens2,
                cost=cost2,
                latency=latency2,
                metrics=base_metrics,
                wiki_pages=pages_after_follow,
                failure_reason=failure_reason,
            )
            records.append(follow_record)
            common.append_record(output, follow_record)
            print(
                f"[{strategy}] {task['id']} {follow['type']} "
                f"reuse={base_metrics.get('reuse_correct')} "
                f"update={base_metrics.get('incremental_update_success')} "
                f"old_residue={base_metrics.get('old_value_residue')} "
                f"tokens={tokens2['total']['total_tokens']}",
                flush=True,
            )
    manifest = {
        "experiment_id": experiment,
        "module": "wiki",
        "strategy": strategy,
        "strategy_definition": {
            "wiki_auto_save": auto_save,
            "frozen_memory": config["frozen"],
            "frozen_subset": config["subset"],
        },
        "dataset_name": dataset["name"],
        "dataset_version": dataset["version"],
        "dataset_fingerprint": dataset.get("_actual_fingerprint"),
        "model_id": model_id,
        "router_model": args.router_model,
        "memory_model": args.memory_model,
        "git_commit": commit,
        "started_at": started_at,
        "finished_at": common.now(),
        "price_table": common.PRICES,
        "price_note": common.PRICE_NOTE,
        "config": {
            "database_url": database_url,
            "workspace": str(workspace),
            "user": user,
            "collection": env["POR_RAG_COLLECTION"],
            "wiki_auto_save": auto_save,
            "frozen_memory": config["frozen"],
            "frozen_subset": config["subset"],
            "limit": args.limit,
        },
        "documents": uploaded,
        "runs": len(records),
        "summary": _summarize(records),
    }
    common.write_experiment(output, manifest, records)
    print(f"wiki strategy {strategy}: {len(records)} runs -> {output}")
    return 0
