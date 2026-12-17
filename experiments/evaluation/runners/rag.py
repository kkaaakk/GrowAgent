"""RAG retrieval strategy evaluation on one shared production index.

Strategies:
  A: Dense (BGE-M3)
  B: BM25 (Milvus native)
  C: Dense + BM25 + RRF (production retrieval)
  D: Dense + BM25 + RRF + BGE-reranker-v2-m3
"""

from __future__ import annotations

import json
from pathlib import Path
from time import perf_counter

from experiments.evaluation import common
from experiments.evaluation.metrics import retrieval as retrieval_metrics
from experiments.evaluation.runners import app as harness

STRATEGIES = {"A": "dense", "B": "bm25", "C": "hybrid_rrf", "D": "hybrid_rrf_rerank"}
KS = [1, 3, 5, 10]


def _validate_hits(settings, library, user_id: str, hits: list[dict], mode: str, top_k: int):
    ready = library.ready_documents(user_id, sorted({hit["document_id"] for hit in hits}))
    chunk_rows = library.chunk_rows(sorted({hit["chunk_id"] for hit in hits}))
    results = []
    for hit in hits:
        document = ready.get(hit["document_id"])
        chunk = chunk_rows.get(hit["chunk_id"])
        if document is None or chunk is None:
            continue
        if chunk["document_id"] != document["document_id"] or chunk["user_id"] != user_id:
            continue
        results.append(
            {
                "rank": len(results) + 1,
                "chunk_id": chunk["chunk_id"],
                "document_id": document["document_id"],
                "document_title": document["title"],
                "file_type": document["file_type"],
                "chunk_index": chunk["chunk_index"],
                "text": chunk["text"],
                "locator": chunk["locator"],
                "score": hit["score"],
                "retrieval": mode,
                "token_count": chunk["token_count"],
            }
        )
    return results[:top_k]


def _ingest_if_needed(settings, dataset: dict, *, reset: bool, reindex: bool) -> tuple[dict, list[dict], Path]:
    from por.data_platform.documents import DocumentFields, KnowledgeDocuments
    from por.rag.milvus import index
    from por.rag.service import process_document, reindex_document

    dataset_dir = Path(dataset["_directory"])
    manifest_rows = common.read_jsonl(dataset_dir / "documents_manifest.jsonl")
    state_path = common.ROOT / ".tmp" / "phase04" / "rag" / "ingest_state.json"
    state = {}
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf8"))
    state_valid = (
        state.get("fingerprint") == dataset.get("_actual_fingerprint")
        and not reset
        and len(state.get("documents", [])) == len(manifest_rows)
    )
    library = KnowledgeDocuments.from_env(settings)
    if reset:
        index(settings).drop_collection()
    documents = []
    path_to_id: dict[str, str] = {}
    if state_valid:
        for row in state["documents"]:
            status = library.status(row["user_id"], row["document_id"])
            if status["status"] != "ready":
                state_valid = False
                break
        if state_valid:
            documents = state["documents"]
            path_to_id = {row["path"]: row["document_id"] for row in documents}
            print(f"reuse existing index: {len(documents)} ready documents", flush=True)
    if not state_valid:
        documents = []
        for row in manifest_rows:
            path = dataset_dir / "documents" / row["path"]
            with path.open("rb") as stream:
                result = library.ingest(
                    stream,
                    path.name,
                    DocumentFields(title=row["title"]),
                    user_id=row["user_id"],
                )
            document_id = result["document_id"]
            path_to_id[row["path"]] = document_id
            status = library.status(row["user_id"], document_id)
            started = perf_counter()
            processing = None
            if status["status"] != "ready":
                process_document(settings, row["user_id"], document_id, library=library)
                processing = round(perf_counter() - started, 3)
                status = library.status(row["user_id"], document_id)
            else:
                # A rebuilt collection needs vectors even when PostgreSQL rows exist.
                reindex_document(settings, row["user_id"], document_id, library=library)
                processing = round(perf_counter() - started, 3)
                status = library.status(row["user_id"], document_id)
            if status["status"] != "ready":
                raise RuntimeError(f"document not ready: {row['path']} {status}")
            documents.append(
                {
                    "user_id": row["user_id"],
                    "path": row["path"],
                    "title": row["title"],
                    "file_type": row["file_type"],
                    "sha256": row["sha256"],
                    "document_id": document_id,
                    "chunks": status["chunk_count"],
                    "processing_seconds": processing,
                    "split": row.get("split"),
                }
            )
            print(
                f"indexed {row['user_id']}/{row['path']} status={status['status']} chunks={status['chunk_count']}",
                flush=True,
            )
        state_path.parent.mkdir(parents=True, exist_ok=True)
        common.write_json(
            state_path,
            {
                "fingerprint": dataset.get("_actual_fingerprint"),
                "collection": settings.rag_collection,
                "documents": documents,
            },
        )
        print(
            f"ingest complete: {len(documents)} docs, chunks={sum(d['chunks'] for d in documents)}",
            flush=True,
        )
    return path_to_id, documents, state_path


def _search_one(settings, library, strategy: str, user_id: str, question: str) -> dict:
    from por.rag.embedding import embedder
    from por.rag.milvus import index
    from por.rag.service import search_documents

    top_k = max(KS)
    if strategy == "C":
        outcome = search_documents(settings, user_id, question, top_k=top_k)
        return {
            "results": outcome["results"],
            "embedding_ms": outcome["embedding_ms"],
            "search_ms": outcome["search_ms"],
            "validation_ms": outcome["validation_ms"],
            "rerank_ms": outcome["rerank_ms"],
            "latency_ms": outcome["latency_ms"],
        }
    if strategy == "D":
        outcome = search_documents(settings, user_id, question, top_k=top_k)
        return {
            "results": outcome["results"],
            "embedding_ms": outcome["embedding_ms"],
            "search_ms": outcome["search_ms"],
            "validation_ms": outcome["validation_ms"],
            "rerank_ms": outcome["rerank_ms"],
            "latency_ms": outcome["latency_ms"],
        }
    started = perf_counter()
    embedding_ms = 0.0
    if strategy == "A":
        embed_started = perf_counter()
        vector = embedder(settings).encode_query(question)
        embedding_ms = round((perf_counter() - embed_started) * 1000, 3)
        raw = index(settings).search_dense(
            user_id, vector, candidate_k=settings.rag_candidate_k
        )
    elif strategy == "B":
        raw = index(settings).search_bm25(
            user_id, question, candidate_k=settings.rag_candidate_k
        )
    else:
        raise ValueError(strategy)
    validation_started = perf_counter()
    results = _validate_hits(
        settings, library, user_id, raw["results"], STRATEGIES[strategy], top_k
    )
    validation_ms = round((perf_counter() - validation_started) * 1000, 3)
    return {
        "results": results,
        "embedding_ms": embedding_ms,
        "search_ms": raw["search_ms"],
        "validation_ms": validation_ms,
        "rerank_ms": 0.0,
        "latency_ms": round((perf_counter() - started) * 1000, 3),
    }


def _summarize(records: list[dict]) -> dict:
    def subset(rows):
        return retrieval_metrics.summarize(rows, KS)

    summary = {
        "all": subset(records),
        "legacy": subset([row for row in records if row.get("split") == "legacy"]),
        "v2": subset([row for row in records if row.get("split") == "v2"]),
    }
    tags = sorted({tag for row in records for tag in row.get("tags", [])})
    summary["by_tag"] = {
        tag: subset([row for row in records if tag in (row.get("tags") or [])])
        for tag in tags
    }
    for stage in ("latency_ms", "embedding_ms", "search_ms", "validation_ms", "rerank_ms"):
        summary[f"stage_{stage}"] = common.latency_stats(
            [row.get("stages", {}).get(stage, 0.0) for row in records]
        )
    no_answer = [row for row in records if not row["metrics"]["answerable"]]
    summary["no_answer_questions"] = len(no_answer)
    summary["no_answer_returned"] = sum(
        1 for row in no_answer if row["metrics"].get("no_answer_returned")
    )
    summary["wrong_premise_questions"] = sum(
        1 for row in no_answer if "wrong_premise" in (row.get("tags") or [])
    )
    summary["wrong_premise_returned"] = sum(
        1
        for row in no_answer
        if "wrong_premise" in (row.get("tags") or []) and row["metrics"].get("no_answer_returned")
    )
    summary["cross_user_questions"] = sum(
        1 for row in no_answer if "cross_user" in (row.get("tags") or [])
    )
    summary["cross_user_leak"] = sum(
        1 for row in records if row["metrics"].get("cross_user_leak")
    )
    return summary


def run(args) -> int:
    strategy = args.strategy.upper()
    if strategy not in STRATEGIES:
        raise SystemExit(f"Unknown rag strategy {args.strategy}; choose A/B/C/D.")
    dataset, questions = common.load_dataset(common.dataset_dir("rag", args.dataset))
    if args.limit:
        questions = questions[: args.limit]
    output = Path(args.output) if args.output else common.RESULTS / "rag" / strategy
    output.mkdir(parents=True, exist_ok=True)
    database_url = (
        args.database_url
        or "postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase04_rag"
    )
    workspace = common.ROOT / ".tmp" / "phase04" / "rag" / "workspace"
    env = {
        "POR_DATABASE_URL": database_url,
        "POR_WORKSPACE_DIR": str(workspace),
        "POR_RAG_COLLECTION": "grow_knowledge_phase04_rag_v2",
        "POR_RAG_RERANKER_ENABLED": "true" if strategy == "D" else "false",
        "POR_RAG_EMBEDDING_PATH": str(common.ROOT / ".tmp" / "rag_models" / "bge-m3"),
        "POR_RAG_RERANKER_PATH": str(
            common.ROOT / ".tmp" / "rag_models" / "bge-reranker-v2-m3"
        ),
        "POR_RAG_DEVICE": "cpu",
        "POR_RAG_CANDIDATE_K": "20",
        "POR_RAG_TOP_K": "10",
        "POR_RAG_RRF_K": "60",
        "POR_ENABLE_RAG": "true",
    }
    previous = common.env_guard(**env)
    try:
        harness.ensure_database(database_url)
        from por.config import Settings
        from por.data_platform.documents import KnowledgeDocuments
        from por.rag.service import search_documents  # noqa: F401

        settings = Settings.from_env()
        experiment = common.experiment_id("rag", strategy)
        commit = common.git_commit()
        started_at = common.now()
        path_to_id, documents, _ = _ingest_if_needed(
            settings, dataset, reset=bool(args.reset_collection), reindex=bool(args.reindex)
        )
        doc_owner = {path_to_id[row["path"]]: row["user_id"] for row in documents}
        library = KnowledgeDocuments.from_env(settings)
        reranker_load_ms = None
        blocked = None
        if strategy == "D":
            try:
                from por.rag.embedding import reranker

                load_started = perf_counter()
                reranker(settings)
                reranker_load_ms = round((perf_counter() - load_started) * 1000, 3)
            except Exception as exc:
                blocked = f"{type(exc).__name__}: {exc}"
        records = []
        warmup_ms = None
        if blocked:
            print(f"[D] reranker blocked: {blocked}", flush=True)
        else:
            if questions:
                warmup_started = perf_counter()
                _search_one(
                    settings,
                    library,
                    strategy,
                    questions[0]["user_id"],
                    questions[0]["question"],
                )
                warmup_ms = round((perf_counter() - warmup_started) * 1000, 3)
                print(f"[{strategy}] warmup {warmup_ms} ms", flush=True)
            for question in questions:
                outcome = _search_one(
                    settings, library, strategy, question["user_id"], question["question"]
                )
                metrics = retrieval_metrics.evaluate_question(
                    question,
                    outcome["results"],
                    KS,
                    path_to_id,
                    doc_owner=doc_owner,
                )
                record = common.new_record(
                    experiment_id=experiment,
                    module="rag",
                    strategy=strategy,
                    dataset_version=dataset["version"],
                    dataset_fingerprint_value=dataset.get("_actual_fingerprint", ""),
                    sample_id=question["id"],
                    model_id=settings.rag_embedding_model,
                    config={
                        "retrieval_strategy": STRATEGIES[strategy],
                        "reranker": "BAAI/bge-reranker-v2-m3"
                        if strategy == "D"
                        else "disabled",
                        "collection": settings.rag_collection,
                        "candidate_k": settings.rag_candidate_k,
                        "top_k": settings.rag_top_k,
                        "rrf_k": settings.rag_rrf_k,
                        "ks": KS,
                        "user_id": question["user_id"],
                    },
                    commit=commit,
                )
                record.update(
                    status="completed",
                    split=question.get("split"),
                    tags=question.get("tags") or [],
                    question=question["question"],
                    metrics=metrics,
                    stages={
                        "embedding_ms": outcome["embedding_ms"],
                        "search_ms": outcome["search_ms"],
                        "validation_ms": outcome["validation_ms"],
                        "rerank_ms": outcome["rerank_ms"],
                        "latency_ms": outcome["latency_ms"],
                    },
                    results=[
                        {
                            "rank": row["rank"],
                            "document_id": row["document_id"],
                            "document_title": row["document_title"],
                            "chunk_id": row["chunk_id"],
                            "locator": row["locator"],
                            "score": row["score"],
                            "retrieval": row["retrieval"],
                            "text": row["text"][:400],
                            "text_chars": len(row["text"]),
                        }
                        for row in outcome["results"]
                    ],
                )
                records.append(record)
                print(
                    f"[{strategy}] {question['id']} hit@5={metrics.get('hit@5')} "
                    f"mrr@5={metrics.get('mrr@5')} ev@5={metrics.get('evidence_recall@5')} "
                    f"leak={metrics.get('cross_user_leak')} ms={outcome['latency_ms']}",
                    flush=True,
                )
        summary = _summarize(records) if records else {}
        manifest = {
            "experiment_id": experiment,
            "module": "rag",
            "strategy": strategy,
            "strategy_definition": STRATEGIES[strategy],
            "status": "blocked" if blocked else "completed",
            "blocked_reason": blocked,
            "dataset_name": dataset["name"],
            "dataset_version": dataset["version"],
            "dataset_fingerprint": dataset.get("_actual_fingerprint"),
            "model_id": settings.rag_embedding_model,
            "embedding_model": settings.rag_embedding_model,
            "embedding_device": settings.rag_embedding_device,
            "reranker": "enabled" if strategy == "D" else "disabled",
            "reranker_load_ms": reranker_load_ms,
            "git_commit": commit,
            "started_at": started_at,
            "finished_at": common.now(),
            "config": {
                "database_url": database_url,
                "workspace": str(workspace),
                "collection": settings.rag_collection,
                "candidate_k": settings.rag_candidate_k,
                "top_k": settings.rag_top_k,
                "rrf_k": settings.rag_rrf_k,
                "document_count": len(documents),
                "chunk_count": sum(row["chunks"] for row in documents),
                "ks": KS,
                "reset_collection": bool(args.reset_collection),
                "warmup_ms": warmup_ms,
                "limit": args.limit,
            },
            "documents": documents,
            "runs": len(records),
            "summary": summary,
        }
        common.write_experiment(output, manifest, records)
        print(f"rag strategy {strategy}: {len(records)} questions -> {output}")
        return 0
    finally:
        common.env_restore(previous)
