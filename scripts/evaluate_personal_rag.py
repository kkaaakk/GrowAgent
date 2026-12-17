"""Evaluate the production personal-document hybrid retrieval chain.

The script ingests ``data/growagent`` with the real Docling/BGE-M3/Milvus
pipeline, runs the frozen personal QA set per user, and writes document-level
and evidence-level metrics to a raw artifact directory.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * ratio)))
    return ordered[index]


def _dedup_docs(results: list[dict]) -> list[str]:
    seen = set()
    ranking = []
    for row in results:
        if row["document_id"] not in seen:
            seen.add(row["document_id"])
            ranking.append(row["document_id"])
    return ranking


def _metrics(question: dict, results: list[dict], ks: list[int], paths: dict) -> dict:
    gold_docs = set(question.get("gold_doc_ids") or [])
    gold_doc_ids = {paths[path] for path in gold_docs if path in paths}
    ranking = _dedup_docs(results)
    output: dict = {"answerable": bool(question.get("answerable"))}
    for k in ks:
        top = ranking[:k]
        hit = bool(gold_doc_ids & set(top))
        recall = (
            len(gold_doc_ids & set(top)) / len(gold_doc_ids) if gold_doc_ids else None
        )
        first = next(
            (index + 1 for index, doc in enumerate(top) if doc in gold_doc_ids), None
        )
        output[f"hit@{k}"] = hit if gold_doc_ids else None
        output[f"recall@{k}"] = recall
        output[f"mrr@{k}"] = (1.0 / first if first else 0.0) if gold_doc_ids else None

    top_results = results[: max(ks)]
    texts = [_normalize(row["text"]) for row in top_results]
    evidence = [_normalize(item) for item in question.get("gold_evidence") or []]
    matched = [
        any(item in text for text in texts)
        for item in evidence
    ]
    output["evidence_matched"] = sum(matched)
    output["evidence_total"] = len(evidence)
    for k in ks:
        subset = texts[:k]
        hits = [any(item in text for text in subset) for item in evidence]
        output[f"evidence_recall@{k}"] = (
            sum(hits) / len(hits) if hits else None
        )
        output[f"all_evidence_hit@{k}"] = all(hits) if hits else None

    expected_pages = set(question.get("expected_pages") or [])
    if expected_pages:
        pages = set()
        for row in top_results:
            locator = row.get("locator") or {}
            pages.update(int(page) for page in locator.get("pages") or [])
        output["page_hit@k"] = bool(expected_pages & pages)
    else:
        output["page_hit@k"] = None

    isolation = question.get("isolation_doc_ids") or []
    isolation_ids = {paths[path] for path in isolation if path in paths}
    output["cross_user_leak"] = bool(
        isolation_ids & {row["document_id"] for row in top_results}
    )
    output["no_answer_returned"] = (
        len(top_results) > 0 if not question.get("answerable") else None
    )
    return output


def _mean(values):
    values = [value for value in values if value is not None]
    return round(statistics.fmean(values), 4) if values else None


def _summarize(rows: list[dict], ks: list[int]) -> dict:
    answerable = [row for row in rows if row["metrics"]["answerable"]]
    summary: dict = {"questions": len(rows), "answerable": len(answerable)}
    for k in ks:
        summary[f"hit@{k}"] = _mean([row["metrics"].get(f"hit@{k}") for row in answerable])
        summary[f"recall@{k}"] = _mean(
            [row["metrics"].get(f"recall@{k}") for row in answerable]
        )
        summary[f"mrr@{k}"] = _mean(
            [row["metrics"].get(f"mrr@{k}") for row in answerable]
        )
        summary[f"evidence_recall@{k}"] = _mean(
            [row["metrics"].get(f"evidence_recall@{k}") for row in answerable]
        )
        summary[f"all_evidence_hit@{k}"] = _mean(
            [row["metrics"].get(f"all_evidence_hit@{k}") for row in answerable]
        )
    with_pages = [
        row["metrics"]["page_hit@k"]
        for row in rows
        if row["metrics"].get("page_hit@k") is not None
    ]
    summary["page_hit@k"] = _mean(with_pages)
    summary["cross_user_leak"] = sum(
        1 for row in rows if row["metrics"].get("cross_user_leak")
    )
    no_answer = [row for row in rows if not row["metrics"]["answerable"]]
    summary["no_answer_questions"] = len(no_answer)
    summary["no_answer_returned"] = sum(
        1 for row in no_answer if row["metrics"].get("no_answer_returned")
    )
    return summary


def render_report(manifest: dict, summary: dict, rows: list[dict], ks: list[int]) -> str:
    lines = [
        "# GrowAgent 个人资料 RAG 评测结果",
        "",
        f"- 数据集：`{manifest['dataset_version']}`",
        f"- 运行时间：{manifest['started_at']}",
        f"- 文档：{manifest['documents_total']} 份，用户：{', '.join(manifest['users'])}",
        f"- 集合：`{manifest['collection']}`；候选 {manifest['candidate_k']}，返回 Top-{manifest['top_k']}，RRF k={manifest['rrf_k']}",
        f"- 模型：`{manifest['embedding_model']}`（{manifest['embedding_device']}），Reranker：{manifest['reranker']}",
        "",
        "## 汇总",
        "",
        "| 指标 | " + " | ".join(f"K={k}" for k in ks) + " |",
        "| --- | " + " | ".join("---" for _ in ks) + " |",
        "| 文档 Hit | "
        + " | ".join(f"{summary[f'hit@{k}']:.4f}" for k in ks)
        + " |",
        "| 文档 Recall | "
        + " | ".join(f"{summary[f'recall@{k}']:.4f}" for k in ks)
        + " |",
        "| MRR | "
        + " | ".join(f"{summary[f'mrr@{k}']:.4f}" for k in ks)
        + " |",
        "| 证据 Recall | "
        + " | ".join(f"{summary[f'evidence_recall@{k}']:.4f}" for k in ks)
        + " |",
        "| 全部证据命中 | "
        + " | ".join(f"{summary[f'all_evidence_hit@{k}']:.4f}" for k in ks)
        + " |",
        "",
        f"- 页码命中：{summary['page_hit@k']}",
        f"- 跨用户泄漏次数：{summary['cross_user_leak']}",
        f"- 无资料问题：{summary['no_answer_questions']}，Top-K 仍返回资料次数：{summary['no_answer_returned']}（Agent 需明确说明未检索到）",
        f"- 检索延迟 mean / P50 / P95：{manifest['latency']['mean']} / {manifest['latency']['p50']} / {manifest['latency']['p95']} ms",
        "",
        "## 逐题结果",
        "",
        "| ID | 用户 | 可答 | Hit@K | MRR@K | 证据命中 | 页码 | 失败原因 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    k = max(ks)
    for row in rows:
        metrics = row["metrics"]
        failed = []
        if metrics["answerable"] and metrics.get(f"hit@{k}") is False:
            failed.append("doc_miss")
        if metrics["answerable"] and metrics.get(f"all_evidence_hit@{k}") is False:
            failed.append("evidence_miss")
        if metrics.get("cross_user_leak"):
            failed.append("cross_user_leak")
        lines.append(
            "| {} | {} | {} | {} | {} | {}/{} | {} | {} |".format(
                row["id"],
                row["user_id"],
                "是" if metrics["answerable"] else "否",
                metrics.get(f"hit@{k}"),
                round(metrics.get(f"mrr@{k}") or 0.0, 4),
                metrics.get("evidence_matched"),
                metrics.get("evidence_total"),
                metrics.get("page_hit@k"),
                ", ".join(failed) or "—",
            )
        )
    lines.extend(
        [
            "",
            "## 失败案例与限制",
            "",
            "- 文档级指标按去重后的文档排序；证据级指标按 Chunk 文本包含金标准原文计算。",
            "- 无资料问题不适用 Hit/Recall；检索仍会返回最近的 Chunk，必须由 Agent 明确说明未检索到。",
            "- PDF/图片的页码来自 Docling provenance；Markdown/TXT 没有页码，以章节和字符区间定位。",
            "- 本轮只验证工程链路与新业务可用性，未做 Dense/BM25/Hybrid/Reranker 对照。",
        ]
    )
    for row in rows:
        failures = [
            result
            for result in row["results"]
            if result["document_id"] in {
                pair["document_id"] for pair in row["results"]
            }
        ]
        if row["metrics"].get("cross_user_leak"):
            lines.append(f"- {row['id']}：出现跨用户资料泄漏。")
        if row["metrics"]["answerable"] and not row["metrics"].get(f"hit@{k}"):
            titles = [pair["document_title"] for pair in failures[:3]]
            lines.append(f"- {row['id']}：Top-{k} 未命中金标准，返回 {titles}。")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default="")
    parser.add_argument("--workspace", default=".tmp/phase03/eval_workspace")
    parser.add_argument("--output", default=".tmp/phase03/eval")
    parser.add_argument("--data", default=str(ROOT / "data" / "growagent"))
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--ks", default="1,3,5")
    parser.add_argument("--collection", default="")
    parser.add_argument("--reindex", action="store_true")
    parser.add_argument("--reset-collection", action="store_true")
    args = parser.parse_args()
    if args.database_url:
        os.environ["POR_DATABASE_URL"] = args.database_url
    if args.collection:
        os.environ["POR_RAG_COLLECTION"] = args.collection
    if not os.environ.get("POR_DATABASE_URL"):
        parser.error("Set POR_DATABASE_URL or pass --database-url.")
    os.environ["POR_WORKSPACE_DIR"] = args.workspace

    from por.config import Settings
    from por.data_platform.documents import DocumentFields, KnowledgeDocuments
    from por.rag.milvus import index
    from por.rag.service import process_document, reindex_document, search_documents

    data = Path(args.data)
    manifest_rows = [
        json.loads(line)
        for line in (data / "manifest.jsonl").read_text(encoding="utf8").splitlines()
        if line.strip()
    ]
    questions = [
        json.loads(line)
        for line in (data / "qa.jsonl").read_text(encoding="utf8").splitlines()
        if line.strip()
    ]
    ks = sorted({int(value) for value in args.ks.split(",") if value.strip()})
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    settings = Settings.from_env()
    if args.reset_collection:
        index(settings).drop_collection()
    library = KnowledgeDocuments.from_env(settings)
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    documents = []
    path_to_id = {}
    for row in manifest_rows:
        path = data / "documents" / row["path"]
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
        processing = None
        if status["status"] != "ready":
            began = time.perf_counter()
            process_document(settings, row["user_id"], document_id, library=library)
            processing = round(time.perf_counter() - began, 3)
            status = library.status(row["user_id"], document_id)
        elif args.reindex:
            began = time.perf_counter()
            reindex_document(settings, row["user_id"], document_id, library=library)
            processing = round(time.perf_counter() - began, 3)
            status = library.status(row["user_id"], document_id)
        documents.append(
            {
                **row,
                "document_id": document_id,
                "duplicate": result["duplicate"],
                "status": status["status"],
                "chunks": status["chunk_count"],
                "processing_seconds": processing,
            }
        )
        print(
            f"indexed {row['user_id']}/{row['path']} status={status['status']} "
            f"chunks={status['chunk_count']}",
            flush=True,
        )

    results_rows = []
    latencies = []
    for question in questions:
        outcome = search_documents(
            settings,
            question["user_id"],
            question["question"],
            top_k=max(max(ks), args.top_k),
            library=library,
        )
        latencies.append(outcome["latency_ms"])
        metrics = _metrics(question, outcome["results"], ks, path_to_id)
        results_rows.append(
            {
                **question,
                "metrics": metrics,
                "latency_ms": outcome["latency_ms"],
                "results": [
                    {
                        "rank": row["rank"],
                        "document_id": row["document_id"],
                        "document_title": row["document_title"],
                        "chunk_id": row["chunk_id"],
                        "text": row["text"][:400],
                        "locator": row["locator"],
                        "score": row["score"],
                    }
                    for row in outcome["results"]
                ],
            }
        )
        print(f"evaluated {question['id']} hit={metrics.get('hit@5')}", flush=True)

    summary = _summarize(results_rows, ks)
    manifest = {
        "dataset_version": questions[0]["version"] if questions else "unknown",
        "started_at": started_at,
        "documents_total": len(documents),
        "users": sorted({row["user_id"] for row in documents}),
        "collection": settings.rag_collection,
        "candidate_k": settings.rag_candidate_k,
        "top_k": args.top_k,
        "rrf_k": settings.rag_rrf_k,
        "embedding_model": settings.rag_embedding_model,
        "embedding_device": settings.rag_embedding_device,
        "chunk_max_tokens": settings.rag_chunk_max_tokens,
        "reranker": "enabled" if settings.rag_reranker_enabled else "disabled",
        "latency": {
            "mean": round(statistics.fmean(latencies), 2) if latencies else 0,
            "p50": round(_percentile(latencies, 0.50), 2),
            "p95": round(_percentile(latencies, 0.95), 2),
        },
        "documents": documents,
        "summary": summary,
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, default=str),
        encoding="utf8",
    )
    (output / "results.json").write_text(
        json.dumps(
            {"summary": summary, "questions": results_rows},
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf8",
    )
    (output / "retrieved.jsonl").write_text(
        "".join(
            json.dumps(row, ensure_ascii=False, default=str) + "\n"
            for row in results_rows
        ),
        encoding="utf8",
    )
    (output / "report.md").write_text(
        render_report(manifest, summary, results_rows, ks), encoding="utf8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"artifacts: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
