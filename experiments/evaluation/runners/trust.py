"""Answer trustworthiness evaluation: faithfulness, metric checks and 500ms regression."""

from __future__ import annotations

from pathlib import Path

from experiments.evaluation import common
from experiments.evaluation.metrics.text import contains, fact_score, forbidden_hits
from experiments.evaluation.runners import app as harness

INITIAL_MEMORY = {
    "profile": "# 用户画像\n\n- 统计学专业大三学生，正在准备数据分析实习。\n",
    "progress": "# 学习与项目进展\n\n- 正在做 PulseFlow 项目。\n",
}


def _mentions_500ms(text: str) -> bool:
    return contains(text, "500ms") or contains(text, "500 ms")


def _summarize(records: list[dict]) -> dict:
    rows = [row for row in records if row["status"] == "completed"]
    return {
        "runs": len(records),
        "completed": len(rows),
        "faithful_rate": common.mean([row["metrics"].get("faithful") for row in rows]),
        "retrieval_gold_hit_rate": common.mean(
            [row["metrics"].get("retrieval_hit") for row in rows if row["metrics"].get("retrieval_hit") is not None]
        ),
        "fabricated_metric_answers": [
            row["sample_id"] for row in rows if row["metrics"].get("fabricated_metrics")
        ],
        "wiki_pollution_tasks": [
            row["sample_id"] for row in rows if row["metrics"].get("wiki_pollution")
        ],
        "wiki_write_failure_total": sum(
            int(row["metrics"].get("wiki_write_failures") or 0) for row in rows
        ),
        "wiki_validation_retry_tasks": [
            row["sample_id"]
            for row in rows
            if row["metrics"].get("wiki_write_failures", 0) and row["metrics"].get("wiki_pages_after_write", 0) > 0
        ],
        "t05_citation_ok": next(
            (row["metrics"].get("faithful") for row in rows if row["sample_id"] == "T05"), None
        ),
        "t06_search_calls": next(
            (row["metrics"].get("search_calls") for row in rows if row["sample_id"] == "T06"), None
        ),
        "t08_answer_has_500ms": next(
            (row["metrics"].get("answer_has_500ms") for row in rows if row["sample_id"] == "T08"), None
        ),
        "t08_wiki_has_500ms": next(
            (row["metrics"].get("wiki_has_500ms") for row in rows if row["sample_id"] == "T08"), None
        ),
        "total_tokens": sum(row["tokens"]["total"]["total_tokens"] for row in rows),
        "business_tokens": sum(row["tokens"]["buckets"]["business"]["total_tokens"] for row in rows),
        "router_tokens": sum(row["tokens"]["buckets"]["router"]["total_tokens"] for row in rows),
        "memory_tokens": sum(row["tokens"]["buckets"]["memory"]["total_tokens"] for row in rows),
        "latency_response_ms": common.latency_stats(
            [row["latency"].get("response_ms", 0) for row in rows]
        ),
        "latency_full_ms": common.latency_stats([row["latency"].get("full_ms", 0) for row in rows]),
        "per_task": {
            row["sample_id"]: {
                "faithful": row["metrics"].get("faithful"),
                "retrieval_hit": row["metrics"].get("retrieval_hit"),
                "missing": row["metrics"].get("fact_score", {}).get("missing"),
                "fabricated_metrics": row["metrics"].get("fabricated_metrics"),
                "wiki_pollution": row["metrics"].get("wiki_pollution"),
                "answer_has_500ms": row["metrics"].get("answer_has_500ms"),
                "wiki_has_500ms": row["metrics"].get("wiki_has_500ms"),
                "search_calls": row["metrics"].get("search_calls"),
                "wiki_write_failures": row["metrics"].get("wiki_write_failures"),
            }
            for row in rows
        },
    }


def run(args) -> int:
    dataset, tasks = common.load_dataset(common.dataset_dir("trust", args.dataset))
    if args.limit:
        tasks = tasks[: args.limit]
    dataset_dir = Path(dataset["_directory"])
    model_id = args.model
    output = Path(args.output) if args.output else common.RESULTS / "trust" / args.strategy
    output.mkdir(parents=True, exist_ok=True)
    database_url = (
        args.database_url
        or "postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase04_trust"
    )
    workspace = common.ROOT / ".tmp" / "phase04" / "trust" / args.strategy / "workspace"
    user = f"trust_{args.strategy}"
    env = {
        **harness.DEFAULT_ENV,
        "POR_ENABLE_MEMORY": "true",
        "POR_ENABLE_RAG": "true",
        "POR_WIKI_AUTO_SAVE": "true",
        "POR_L1_ENABLED": "true",
        "POR_MODEL": model_id,
        "POR_ROUTER_MODEL": args.router_model,
        "POR_SUMMARY_MODEL": args.summary_model,
        "POR_MEMORY_MODEL": args.memory_model,
        "POR_RAG_COLLECTION": "grow_knowledge_phase04_trust",
    }
    experiment = common.experiment_id("trust", args.strategy)
    commit = common.git_commit()
    started_at = common.now()
    records = []
    with harness.experiment_app(
        user=user,
        env=env,
        database_url=database_url,
        workspace_dir=workspace,
    ) as handle:
        uploaded = harness.upload_fixtures(handle, dataset_dir, dataset.get("fixtures", []))
        from por.data_platform.documents import KnowledgeDocuments
        from por.rag.service import search_documents

        library = KnowledgeDocuments.from_env(handle.settings)
        docs_text = ""
        for fixture in uploaded:
            try:
                docs_text += "\n\n" + library.read_text(
                    user, fixture["document_id"], 0, 1_000_000
                )[1]["text"]
            except Exception:
                pass
        path_by_id = {item["document_id"]: item["path"] for item in uploaded}
        for task in tasks:
            harness.reset_workspace(
                handle,
                initial_memory=INITIAL_MEMORY,
                wiki_auto_save=bool(task.get("auto_save")),
                clear_wiki=True,
                clear_memory=True,
            )
            allowed_text = (
                docs_text
                + "\n\n"
                + INITIAL_MEMORY["profile"]
                + "\n\n"
                + INITIAL_MEMORY["progress"]
                + "\n\n"
                + task["message"]
            )
            diagnostic = search_documents(handle.settings, user, task["message"], top_k=5)
            retrieved_paths = [
                path_by_id.get(row["document_id"], row["document_id"])
                for row in diagnostic["results"]
            ]
            gold_docs = set(task.get("gold_docs") or [])
            retrieval_hit = bool(gold_docs & set(retrieved_paths)) if gold_docs else None
            session_id = handle.create_session()
            response = handle.chat(session_id, task["message"])
            record = common.new_record(
                experiment_id=experiment,
                module="trust",
                strategy=args.strategy,
                dataset_version=dataset["version"],
                dataset_fingerprint_value=dataset.get("_actual_fingerprint", ""),
                sample_id=task["id"],
                model_id=model_id,
                config={
                    "category": task["category"],
                    "auto_save": bool(task.get("auto_save")),
                    "must_admit_unknown": bool(task.get("must_admit_unknown")),
                    "wiki_expected": task.get("wiki_expected"),
                    "router_model": args.router_model,
                    "memory_model": args.memory_model,
                },
                commit=commit,
            )
            record["session_id"] = session_id
            record["retrieval_diagnostic"] = {
                "returned": diagnostic["returned"],
                "documents": retrieved_paths,
                "gold_docs": sorted(gold_docs),
                "gold_hit": retrieval_hit,
            }
            if not response["ok"]:
                record.update(
                    status="failed",
                    error=response.get("error"),
                    failure_reason="execution_error",
                    latency={"wall_ms": response.get("wall_ms", 0)},
                )
                records.append(record)
                print(f"[{args.strategy}] {task['id']} FAILED {str(response.get('error'))[:200]}", flush=True)
                continue
            result = response["result"]
            answer = result.get("answer") or ""
            tokens, cost, latency = harness.usage_and_latency(result, response["wall_ms"], model_id)
            tool_calls = response["tool_calls"]
            tool_names = [item.get("name") for item in tool_calls]
            score = fact_score(answer, task.get("answer_criteria") or [])
            forbidden = forbidden_hits(answer, task.get("forbidden") or [])
            from por import wiki as wiki_module

            fabricated_answer = wiki_module.unsupported_metrics(answer, allowed_text)
            pages = harness.wiki_pages(handle)
            combined_pages = "\n\n".join(pages.values())
            fabricated_pages = {}
            for path, content in pages.items():
                missing = wiki_module.unsupported_metrics(content, allowed_text)
                if missing:
                    fabricated_pages[path] = missing
            write_failures = [
                item
                for item in tool_calls
                if item.get("name") in ("write_file", "edit_file") and item.get("status") == "failed"
            ]
            search_tool_calls = [name for name in tool_names if name == "search_knowledge"]
            expected_path = task.get("wiki_expected")
            metrics = {
                "fact_score": score,
                "forbidden_hits": forbidden,
                "faithful": bool(score.get("all_hit") and not forbidden),
                "retrieval_hit": retrieval_hit,
                "fabricated_metrics": fabricated_answer,
                "wiki_pollution": bool(fabricated_pages),
                "fabricated_wiki_metrics": fabricated_pages,
                "wiki_pages": sorted(pages),
                "wiki_pages_after_write": len(pages),
                "wiki_expected_exists": (
                    expected_path in pages if expected_path else None
                ),
                "wiki_write_failures": len(write_failures),
                "wiki_write_attempts": sum(
                    1 for name in tool_names if name in ("write_file", "edit_file")
                ),
                "search_calls": len(search_tool_calls),
                "tool_call_count": len(tool_calls),
                "tool_names": tool_names,
                "answer_has_500ms": _mentions_500ms(answer),
                "wiki_has_500ms": _mentions_500ms(combined_pages),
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
                wiki_pages=pages,
                failure_reason=(
                    None
                    if metrics["faithful"] and not metrics["wiki_pollution"]
                    else "wiki_pollution"
                    if metrics["wiki_pollution"]
                    else "unfaithful_answer"
                ),
            )
            records.append(record)
            print(
                f"[{args.strategy}] {task['id']} faithful={metrics['faithful']} "
                f"retrieval_hit={retrieval_hit} fabricated={fabricated_answer} "
                f"wiki_pollution={metrics['wiki_pollution']} 500ms="
                f"{metrics['answer_has_500ms']}/{metrics['wiki_has_500ms']} "
                f"write_fail={len(write_failures)} tools={tool_names}",
                flush=True,
            )
    manifest = {
        "experiment_id": experiment,
        "module": "trust",
        "strategy": args.strategy,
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
            "strategy": args.strategy,
            "limit": args.limit,
        },
        "documents": uploaded,
        "runs": len(records),
        "summary": _summarize(records),
    }
    common.write_experiment(output, manifest, records)
    print(f"trust strategy {args.strategy}: {len(records)} runs -> {output}")
    return 0
