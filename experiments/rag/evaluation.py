"""Development-set retrieval evaluation, failure attribution and reporting."""

from __future__ import annotations

import json
import re
import statistics
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from experiments.rag.indexing import percentile

QUESTION_TYPE_LABELS = {
    "single_hop": "基础事实",
    "exact_match": "精确检索",
    "semantic_match": "语义检索",
    "multi_hop": "跨文档",
    "version_conflict": "版本与冲突",
    "table_image": "表格及图片",
    "misleading": "误导来源",
    "unanswerable": "无答案",
}
MISS_REASON_LABELS = {
    "parsing_missing_text": "解析丢失/OCR 未识别（证据文本不在解析文本中）",
    "locator_mismatch": "解析定位不匹配（结构定位与金标准不一致）",
    "chunking_boundary": "分块边界（解析文本含证据，但无单个 Chunk 同时包含文本与定位）",
    "not_retrieved_topk": "检索未进入 TopK（匹配 Chunk 存在于索引，但排名靠后）",
}


def fold(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def contains(needle: str, text: str) -> bool:
    """Whitespace/case-insensitive containment with numeric boundary checks."""
    body = fold(text)
    if re.fullmatch(r"[+-]?\d+(?:[.,]\d+)*", needle):
        return bool(
            re.search(r"(?<![\d.,])" + re.escape(needle) + r"(?!\d|[.,]\d)", body)
        )
    return needle in body


def regions_overlap(first: list[float], second: list[float]) -> bool:
    x0 = max(float(first[0]), float(second[0]))
    y0 = max(float(first[1]), float(second[1]))
    x1 = min(float(first[2]), float(second[2]))
    y1 = min(float(first[3]), float(second[3]))
    return x1 > x0 and y1 > y0


def _parse_pointer(path: str) -> tuple[str, ...]:
    if not path:
        return ()
    if not path.startswith("/"):
        return (path,)
    return tuple(
        part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")
    )


def _pointer_matches(gold_pointer: str, span_pointer: str | None) -> bool:
    if span_pointer is None:
        return False
    return _parse_pointer(gold_pointer) == _parse_pointer(span_pointer)


def locator_matches(evidence: dict[str, Any], span: dict[str, Any]) -> bool:
    """Check whether a chunk/segment span is compatible with gold locator fields."""
    if "heading_path" in evidence:
        span_path = span.get("heading_path")
        if span_path is None:
            return False
        gold = [fold(str(item)) for item in evidence["heading_path"]]
        actual = [fold(str(item)) for item in span_path]
        return actual == gold

    if "json_pointer" in evidence:
        return _pointer_matches(evidence["json_pointer"], span.get("json_pointer"))

    if "line_start" in evidence or "line_end" in evidence:
        span_start = span.get("line_start")
        span_end = span.get("line_end")
        if not isinstance(span_start, int) or not isinstance(span_end, int):
            return False
        gold_start = int(evidence.get("line_start", evidence.get("line_end", 1)))
        gold_end = int(evidence.get("line_end", gold_start))
        return span_start <= gold_end and span_end >= gold_start

    if "page" in evidence and evidence.get("page") is not None:
        if span.get("page") != evidence["page"]:
            return False
        if "region" in evidence and span.get("region") is not None:
            if (
                evidence.get("coordinate_system")
                and span.get("coordinate_system") != evidence["coordinate_system"]
            ):
                return False
            return regions_overlap(span["region"], evidence["region"])
        return True

    if "region" in evidence:
        span_region = span.get("region")
        if span_region is None:
            return False
        if (
            evidence.get("coordinate_system")
            and span.get("coordinate_system") != evidence["coordinate_system"]
        ):
            return False
        return regions_overlap(span_region, evidence["region"])

    return True


def chunk_matches_evidence(
    evidence: dict[str, Any],
    chunk: dict[str, Any],
    parsed_text: str,
) -> bool:
    if chunk["doc_id"] != evidence["doc_id"]:
        return False
    pieces: list[str] = []
    for span in chunk["locator"].get("spans", []):
        if not locator_matches(evidence, span):
            continue
        start = max(0, int(span["char_start"]))
        end = min(len(parsed_text), int(span["char_end"]))
        if end > start:
            pieces.append(parsed_text[start:end])
    if not pieces:
        return False
    return contains(fold(evidence["evidence_text"]), "\n".join(pieces))


def evidence_in_parsed_document(
    evidence: dict[str, Any],
    parsed_document: dict[str, Any],
) -> tuple[bool, str | None]:
    compatible = [
        segment
        for segment in parsed_document.get("segments", [])
        if locator_matches(evidence, segment["locator"])
    ]
    if not compatible:
        return False, "locator_mismatch"
    haystack = "\n".join(str(segment["text"]) for segment in compatible)
    if contains(fold(evidence["evidence_text"]), haystack):
        return True, None
    return False, "parsing_missing_text"


def load_dev_questions(config: dict[str, Any]) -> list[dict[str, Any]]:
    path = Path(config["data"]["dev_benchmark_path"])
    if not path.is_absolute():
        from experiments.rag.parsing import resolve_repo_path

        path = resolve_repo_path(path)
    if path.name != "dev.jsonl":
        raise ValueError("Only the 30-question dev.jsonl benchmark may be evaluated")
    questions = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(questions) != 30:
        raise ValueError(
            f"dev.jsonl must contain the 30 frozen dev questions, got {len(questions)}"
        )
    return questions


def _question_metrics_at_k(
    record: dict[str, Any],
    k: int,
) -> dict[str, Any]:
    payload = record["_work"]
    results = payload["results"]
    doc_ranking = payload["doc_ranking"]
    match_by_rank = payload["match_by_rank"]
    answerable = record["answerable"]
    gold_docs = payload["gold_docs"]
    gold_count = payload["gold_count"]
    top_results = results[:k]
    output: dict[str, Any] = {
        "document_hit": None,
        "document_recall": None,
        "document_precision": None,
        "document_mrr": None,
        "evidence_recall": None,
        "evidence_precision": None,
        "all_evidence_hit": None,
        "excluded_source_rate": None,
        "duplicate_document_rate": None,
        "duplicate_evidence_rate": None,
        "returned_text_tokens": sum(int(row["token_count"]) for row in top_results),
    }

    if answerable:
        top_docs = doc_ranking[:k]
        gold_set = set(gold_docs)
        hits = [doc_id for doc_id in top_docs if doc_id in gold_set]
        output["document_hit"] = 1.0 if hits else 0.0
        output["document_recall"] = len(hits) / len(gold_docs) if gold_docs else 0.0
        output["document_precision"] = len(hits) / k
        first_rank = next(
            (index + 1 for index, doc_id in enumerate(top_docs) if doc_id in gold_set),
            None,
        )
        output["document_mrr"] = 1.0 / first_rank if first_rank else 0.0

        matched_gold: set[int] = set()
        supporting_rows: list[list[int]] = []
        for row in top_results:
            matched_indices = match_by_rank.get(row["rank"], [])
            if matched_indices:
                supporting_rows.append(matched_indices)
                matched_gold.update(matched_indices)
        output["evidence_recall"] = len(matched_gold) / gold_count if gold_count else 0.0
        output["evidence_precision"] = len(supporting_rows) / k
        output["all_evidence_hit"] = (
            1.0 if gold_count and len(matched_gold) == gold_count else 0.0
        )

        seen: set[int] = set()
        duplicate_hits = 0
        for indices in supporting_rows:
            matched = set(indices)
            if matched <= seen:
                duplicate_hits += 1
            seen |= matched
        output["duplicate_evidence_rate"] = (
            duplicate_hits / len(supporting_rows) if supporting_rows else 0.0
        )

    excluded = set(record.get("excluded_doc_ids") or [])
    output["excluded_source_rate"] = (
        1.0
        if any(row["doc_id"] in excluded for row in top_results)
        else 0.0
    )
    doc_ids = [row["doc_id"] for row in top_results]
    output["duplicate_document_rate"] = (
        (len(doc_ids) - len(set(doc_ids))) / len(doc_ids) if doc_ids else 0.0
    )
    return output


def evaluate_questions(
    questions: list[dict[str, Any]],
    parsed_documents: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    retriever: Any,
    config: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Retrieve with query text only and score document/evidence retrieval."""
    ks = sorted(int(k) for k in config["evaluation"]["ks"])
    max_k = max(ks)
    parsed_by_id = {document["doc_id"]: document for document in parsed_documents}
    chunks_by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for chunk in chunks:
        chunks_by_doc[chunk["doc_id"]].append(chunk)

    stdout_records: list[dict[str, Any]] = []
    for question in questions:
        query = str(question["question"])
        outcome = retriever.search(
            query,
            k=max_k,
            include_document_ranking=True,
        )
        assert outcome.doc_ranking is not None
        assert outcome.ordered_chunk_ids is not None
        position_by_chunk = {
            chunk_id: index + 1 for index, chunk_id in enumerate(outcome.ordered_chunk_ids)
        }
        answerable = bool(question["answerable"])
        gold_evidence = list(question.get("gold_evidence", []))
        gold_docs = list(dict.fromkeys(g["doc_id"] for g in gold_evidence))

        match_chunk_ids: list[set[str]] = []
        for evidence in gold_evidence:
            doc_chunks = chunks_by_doc.get(evidence["doc_id"], [])
            parsed_doc = parsed_by_id.get(evidence["doc_id"])
            if parsed_doc is None:
                match_chunk_ids.append(set())
                continue
            matched_ids = {
                chunk["chunk_id"]
                for chunk in doc_chunks
                if chunk_matches_evidence(evidence, chunk, parsed_doc["text"])
            }
            match_chunk_ids.append(matched_ids)

        match_by_rank: dict[int, list[int]] = {}
        for row in outcome.results:
            matched = [
                gold_index
                for gold_index, chunk_ids in enumerate(match_chunk_ids)
                if row["chunk_id"] in chunk_ids
            ]
            if matched:
                match_by_rank[row["rank"]] = matched
        for row in outcome.results:
            row["matched_gold_indices"] = match_by_rank.get(row["rank"], [])

        record: dict[str, Any] = {
            "question_id": question["question_id"],
            "question_type": question["question_type"],
            "difficulty": question.get("difficulty"),
            "answerable": answerable,
            "query": query,
            "expected_answer": question.get("expected_answer"),
            "gold_evidence": gold_evidence,
            "excluded_doc_ids": list(question.get("excluded_doc_ids", [])),
            "retrieval": {
                "top_k": max_k,
                "latency_ms": round(outcome.latency_ms, 3),
                "embedding_ms": round(outcome.embedding_ms, 3),
                "search_ms": round(outcome.search_ms, 3),
                "results": outcome.results,
                "document_ranking_top": outcome.doc_ranking[:max_k],
            },
            "evidence_hits": [],
            "excluded_hits": [],
            "metrics_by_k": {},
            "similarity_stats": None,
        }

        if answerable:
            evidence_hits = []
            for gold_index, evidence in enumerate(gold_evidence):
                hit_ranks = [
                    row["rank"]
                    for row in outcome.results
                    if gold_index in row["matched_gold_indices"]
                ]
                first_hit_rank = min(hit_ranks) if hit_ranks else None
                full_best_rank = min(
                    (
                        position_by_chunk[chunk_id]
                        for chunk_id in match_chunk_ids[gold_index]
                        if chunk_id in position_by_chunk
                    ),
                    default=None,
                )
                miss_reason = None
                if first_hit_rank is None:
                    parsed_doc = parsed_by_id.get(evidence["doc_id"])
                    if parsed_doc is None:
                        miss_reason = "parsing_missing_text"
                    else:
                        parsed_ok, parse_reason = evidence_in_parsed_document(
                            evidence,
                            parsed_doc,
                        )
                        if not parsed_ok:
                            miss_reason = parse_reason
                        elif not match_chunk_ids[gold_index]:
                            miss_reason = "chunking_boundary"
                        else:
                            miss_reason = "not_retrieved_topk"
                evidence_hits.append(
                    {
                        "gold_index": gold_index,
                        "doc_id": evidence["doc_id"],
                        "evidence_text": evidence["evidence_text"],
                        "locator": {
                            key: value
                            for key, value in evidence.items()
                            if key not in {"doc_id", "evidence_text"}
                        },
                        "matched_in_topk": first_hit_rank is not None,
                        "first_hit_rank": first_hit_rank,
                        "supporting_chunk_ids": [
                            row["chunk_id"]
                            for row in outcome.results
                            if gold_index in row["matched_gold_indices"]
                        ],
                        "full_index_best_rank": full_best_rank,
                        "miss_reason": miss_reason,
                    }
                )
            record["evidence_hits"] = evidence_hits
        else:
            scores = [float(row["score"]) for row in outcome.results]
            record["similarity_stats"] = {
                "top1": scores[0] if scores else None,
                "top5_mean": statistics.mean(scores[:5]) if scores else None,
                "top10_mean": statistics.mean(scores[:10]) if scores else None,
                "top20_mean": statistics.mean(scores[:20]) if scores else None,
                "top20_min": min(scores) if scores else None,
                "top20_max": max(scores) if scores else None,
            }
            record["similarity_stats"] = {
                key: round(float(value), 6) if value is not None else None
                for key, value in record["similarity_stats"].items()
            }

        excluded = set(question.get("excluded_doc_ids", []))
        excluded_hits: dict[str, dict[str, Any]] = {}
        for row in outcome.results:
            if row["doc_id"] in excluded:
                entry = excluded_hits.setdefault(
                    row["doc_id"],
                    {
                        "doc_id": row["doc_id"],
                        "first_rank": row["rank"],
                        "best_score": row["score"],
                        "chunk_ids": [],
                    },
                )
                entry["chunk_ids"].append(row["chunk_id"])
        record["excluded_hits"] = list(excluded_hits.values())

        record["_work"] = {
            "results": outcome.results,
            "doc_ranking": outcome.doc_ranking,
            "match_by_rank": match_by_rank,
            "gold_docs": gold_docs,
            "gold_count": len(gold_evidence),
        }
        for k in ks:
            record["metrics_by_k"][str(k)] = _question_metrics_at_k(record, k)
        del record["_work"]
        stdout_records.append(record)

    metrics = summarize_evaluation(stdout_records, ks)
    failure_analysis = summarize_failures(stdout_records, max_k)
    metrics["failure_analysis"] = failure_analysis
    return stdout_records, metrics


def _rounded(value: float | None, digits: int = 4) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def _mean_or_none(values: list[float]) -> float | None:
    return _rounded(statistics.mean(values), 4) if values else None


def _aggregate_records(
    records: list[dict[str, Any]],
    ks: list[int],
) -> dict[str, Any]:
    answerable = [record for record in records if record["answerable"]]
    with_exclusions = [
        record for record in records if record.get("excluded_doc_ids")
    ]
    document_metrics: dict[str, float] = {}
    evidence_metrics: dict[str, float] = {}
    other_metrics: dict[str, float | None] = {}

    for k in ks:
        key = str(k)
        if answerable:
            for metric_name, label in (
                ("document_hit", "hit"),
                ("document_recall", "recall"),
                ("document_precision", "precision"),
                ("document_mrr", "mrr"),
            ):
                values = [
                    float(record["metrics_by_k"][key][metric_name])
                    for record in answerable
                ]
                document_metrics[f"{label}@{k}"] = _mean_or_none(values)
            for metric_name, label in (
                ("evidence_recall", "evidence_recall"),
                ("evidence_precision", "evidence_precision"),
                ("all_evidence_hit", "all_evidence_hit"),
            ):
                values = [
                    float(record["metrics_by_k"][key][metric_name])
                    for record in answerable
                ]
                evidence_metrics[f"{label}@{k}"] = _mean_or_none(values)

        other_metrics[f"excluded_source_rate@{k}"] = _mean_or_none(
            [float(record["metrics_by_k"][key]["excluded_source_rate"]) for record in records]
        )
        other_metrics[f"excluded_source_rate_with_exclusions@{k}"] = _mean_or_none(
            [
                float(record["metrics_by_k"][key]["excluded_source_rate"])
                for record in with_exclusions
            ]
        )
        other_metrics[f"duplicate_document_rate@{k}"] = _mean_or_none(
            [
                float(record["metrics_by_k"][key]["duplicate_document_rate"])
                for record in records
            ]
        )
        if answerable:
            other_metrics[f"duplicate_evidence_rate@{k}"] = _mean_or_none(
                [
                    float(record["metrics_by_k"][key]["duplicate_evidence_rate"])
                    for record in answerable
                ]
            )
        tokens = [
            float(record["metrics_by_k"][key]["returned_text_tokens"])
            for record in records
        ]
        other_metrics[f"returned_text_tokens@{k}_mean"] = _mean_or_none(tokens)
        other_metrics[f"returned_text_tokens@{k}_p50"] = _rounded(
            percentile(tokens, 0.5), 2
        )
        other_metrics[f"returned_text_tokens@{k}_p95"] = _rounded(
            percentile(tokens, 0.95), 2
        )

    latencies = [float(record["retrieval"]["latency_ms"]) for record in records]
    embedding_latencies = [
        float(record["retrieval"]["embedding_ms"]) for record in records
    ]
    search_latencies = [float(record["retrieval"]["search_ms"]) for record in records]
    latency_ms = {
        "count": len(latencies),
        "mean": _rounded(statistics.mean(latencies), 3) if latencies else None,
        "p50": _rounded(percentile(latencies, 0.5), 3),
        "p95": _rounded(percentile(latencies, 0.95), 3),
        "min": _rounded(min(latencies), 3) if latencies else None,
        "max": _rounded(max(latencies), 3) if latencies else None,
        "embedding_mean_ms": _rounded(
            statistics.mean(embedding_latencies), 3
        )
        if embedding_latencies
        else None,
        "search_mean_ms": _rounded(statistics.mean(search_latencies), 3)
        if search_latencies
        else None,
        "timer_scope": (
            "per query: query embedding (including L2 normalization) + cosine "
            "dot product over all chunks + descending argsort + Top-K result "
            "assembly; excludes index loading, document-ranking deduplication, "
            "evaluation matching and disk I/O"
        ),
    }

    similarity: dict[str, Any] | None = None
    unanswerable = [record for record in records if not record["answerable"]]
    if unanswerable:
        stats = [record["similarity_stats"] for record in unanswerable]
        similarity = {
            "count": len(unanswerable),
            "top1_mean": _mean_or_none([item["top1"] for item in stats]),
            "top1_max": _rounded(max(item["top1"] for item in stats), 6),
            "top5_mean_mean": _mean_or_none([item["top5_mean"] for item in stats]),
            "top10_mean_mean": _mean_or_none([item["top10_mean"] for item in stats]),
            "top20_mean_mean": _mean_or_none([item["top20_mean"] for item in stats]),
            "top20_mean_min": _rounded(
                min(item["top20_mean"] for item in stats), 6
            ),
            "top20_mean_max": _rounded(
                max(item["top20_mean"] for item in stats), 6
            ),
        }

    return {
        "document_metrics": document_metrics,
        "evidence_metrics": evidence_metrics,
        "other_metrics": other_metrics,
        "latency_ms": latency_ms,
        "unanswerable_similarity": similarity,
    }


def summarize_evaluation(
    records: list[dict[str, Any]],
    ks: list[int],
) -> dict[str, Any]:
    overall = _aggregate_records(records, ks)
    overall.update(
        {
            "counts": {
                "questions_total": len(records),
                "answerable": sum(1 for record in records if record["answerable"]),
                "unanswerable": sum(
                    1 for record in records if not record["answerable"]
                ),
                "questions_with_exclusions": sum(
                    1 for record in records if record.get("excluded_doc_ids")
                ),
                "gold_evidence_total": sum(
                    len(record["gold_evidence"]) for record in records
                ),
            }
        }
    )
    by_question_type: dict[str, Any] = {}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        grouped[str(record["question_type"])].append(record)
    for question_type in sorted(grouped):
        group = grouped[question_type]
        aggregated = _aggregate_records(group, ks)
        aggregated["count"] = len(group)
        aggregated["answerable_count"] = sum(1 for record in group if record["answerable"])
        aggregated["unanswerable_count"] = sum(
            1 for record in group if not record["answerable"]
        )
        by_question_type[question_type] = aggregated

    return {
        "ks": ks,
        "overall": overall,
        "by_question_type": by_question_type,
        "metric_definitions": metric_definitions(ks),
    }


def metric_definitions(ks: list[int]) -> dict[str, str]:
    return {
        "statistical_unit": (
            "Macro-average over questions. Answerable questions only (26 of 30) "
            "for document/evidence metrics; all 30 for excluded-source rate, "
            "duplicate-document rate, returned tokens and latency; answerable "
            "questions for duplicate-evidence rate. No per-question weighting by "
            "evidence count."
        ),
        "document_ranking": (
            "All chunks are sorted by descending cosine similarity, then "
            "deduplicated by doc_id keeping the first (best-ranked) chunk per "
            "document. Document-level metrics use this deduplicated ranking."
        ),
        "evidence_ranking": (
            "Evidence-level metrics use the raw chunk ranking (Top-K chunks). A "
            "gold evidence item is matched by a chunk only when: (1) chunk.doc_id "
            "equals gold.doc_id; (2) at least one chunk source span satisfies the "
            "gold locator (markdown heading_path, PDF page and overlapping OCR "
            "region when gold has region, JSON Pointer, TXT line overlap, PNG "
            "overlapping region and coordinate system); and (3) gold.evidence_text "
            "appears (NFKC/casefold/whitespace-folded, numeric-boundary aware) in "
            "the text sliced from those compatible spans inside the chunk. A single "
            "chunk must contain the complete evidence."
        ),
        "hit_at_k": "Mean of 1[any gold doc in Top-K deduplicated docs], answerable questions.",
        "recall_at_k": "Mean of |gold docs ∩ Top-K dedup docs| / |gold docs|, answerable questions.",
        "precision_at_k": "Mean of |gold docs ∩ Top-K dedup docs| / K, answerable questions.",
        "mrr_at_k": "Mean of 1/rank(first gold doc in Top-K dedup docs), 0 if absent; answerable questions.",
        "evidence_recall_at_k": "Mean of |gold evidence items matched by Top-K chunks| / |gold evidence items|, answerable questions.",
        "evidence_precision_at_k": "Mean of |Top-K chunks matching ≥1 gold evidence| / K, answerable questions.",
        "all_evidence_hit_at_k": "Mean of 1[all gold evidence items matched by Top-K chunks], answerable questions (especially important for multi-doc questions).",
        "excluded_source_rate_at_k": "Mean of 1[any Top-K chunk comes from excluded_doc_ids], all 30 questions (26 questions without exclusions contribute 0); a companion subset rate over the 4 questions with exclusions is also reported.",
        "duplicate_document_rate_at_k": "Mean of (Top-K chunks − unique docs in Top-K chunks)/Top-K chunks, all 30 questions.",
        "duplicate_evidence_rate_at_k": "Among Top-K chunks matching ≥1 gold evidence, fraction that add no new gold evidence item beyond earlier-ranked chunks; mean over answerable questions (0 if no evidence-matching chunk).",
        "returned_text_tokens_at_k": "Per question sum of stored token_count of Top-K chunks; reported mean/P50/P95 over all 30 questions.",
        "latency": "Retrieval-only wall-clock latency per query (ms); P50/P95 computed by linear interpolation over the 30 queries.",
        "unanswerable": "4 unanswerable questions are excluded from Recall/Hit denominators; only retrieval results and cosine similarity distributions are recorded (no refusal threshold).",
        "ks_evaluated": ks,
    }


def summarize_failures(
    records: list[dict[str, Any]],
    max_k: int,
) -> dict[str, Any]:
    missed: list[dict[str, Any]] = []
    reason_counts: Counter[str] = Counter()
    incomplete_questions: list[dict[str, Any]] = []
    for record in records:
        if not record["answerable"]:
            continue
        total = len(record["evidence_hits"])
        missed_hits = [
            hit for hit in record["evidence_hits"] if hit["first_hit_rank"] is None
        ]
        if missed_hits:
            incomplete_questions.append(
                {
                    "question_id": record["question_id"],
                    "question_type": record["question_type"],
                    "gold_evidence_count": total,
                    "missed_evidence_count": len(missed_hits),
                }
            )
        for hit in missed_hits:
            reason = hit["miss_reason"] or "unknown"
            reason_counts[reason] += 1
            missed.append(
                {
                    "question_id": record["question_id"],
                    "question_type": record["question_type"],
                    "doc_id": hit["doc_id"],
                    "evidence_text": hit["evidence_text"],
                    "locator": hit["locator"],
                    "miss_reason": reason,
                    "full_index_best_rank": hit["full_index_best_rank"],
                }
            )
    excluded_hits: list[dict[str, Any]] = []
    for record in records:
        for hit in record.get("excluded_hits", []):
            excluded_hits.append(
                {
                    "question_id": record["question_id"],
                    "question_type": record["question_type"],
                    "excluded_doc_id": hit["doc_id"],
                    "first_rank": hit["first_rank"],
                    "best_score": round(float(hit["best_score"]), 6),
                    "chunk_count": len(hit["chunk_ids"]),
                }
            )
    return {
        "top_k": max_k,
        "missed_evidence_total": len(missed),
        "missed_evidence_by_reason": dict(sorted(reason_counts.items())),
        "incomplete_questions": incomplete_questions,
        "missed_evidence": missed,
        "excluded_source_hits": excluded_hits,
    }


def score_cosine_reference(query: list[float], matrix: list[list[float]]) -> list[float]:
    """Small pure-Python dot-product helper used by tests."""
    return [
        sum(q * v for q, v in zip(query, row, strict=True))
        for row in matrix
    ]


def _fmt(value: float | None, digits: int = 4) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def _markdown_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _locator_summary(locator: dict[str, Any]) -> str:
    if "heading_path" in locator:
        return "heading: " + " > ".join(map(str, locator["heading_path"]))
    if "json_pointer" in locator:
        return "json: " + str(locator["json_pointer"])
    if "page" in locator and locator.get("page") is not None:
        region = locator.get("region")
        suffix = f", region={region}" if region else ""
        return f"pdf p.{locator['page']}{suffix}"
    if "region" in locator:
        return (
            f"png region={locator['region']} "
            f"({locator.get('coordinate_system')})"
        )
    if "line_start" in locator:
        return f"lines {locator.get('line_start')}-{locator.get('line_end')}"
    return json.dumps(locator, ensure_ascii=False)


def _render_overall_tables(metrics: dict[str, Any], ks: list[int]) -> list[str]:
    overall = metrics["overall"]
    k_headers = [f"K={k}" for k in ks]
    lines: list[str] = []

    doc_rows = []
    for label, name in (
        ("Hit@K", "hit"),
        ("Recall@K", "recall"),
        ("Precision@K", "precision"),
        ("MRR@K", "mrr"),
    ):
        doc_rows.append(
            [label]
            + [_fmt(overall["document_metrics"].get(f"{name}@{k}")) for k in ks]
        )
    lines.append("**文档级指标（去重文档排名，26 道有答案题宏平均）**\n")
    lines.append(_markdown_table(["指标"] + k_headers, doc_rows))

    ev_rows = []
    for label, name in (
        ("Evidence Recall@K", "evidence_recall"),
        ("Evidence Precision@K", "evidence_precision"),
        ("All Evidence Hit@K", "all_evidence_hit"),
    ):
        ev_rows.append(
            [label]
            + [_fmt(overall["evidence_metrics"].get(f"{name}@{k}")) for k in ks]
        )
    lines.append("\n**证据级指标（原始 Chunk 排名，26 道有答案题宏平均）**\n")
    lines.append(_markdown_table(["指标"] + k_headers, ev_rows))

    other = overall["other_metrics"]
    other_rows = [
        ["Excluded Source Rate@K（全部 30 题）"]
        + [_fmt(other.get(f"excluded_source_rate@{k}")) for k in ks],
        ["Excluded Source Rate@K（4 道有排除来源题）"]
        + [_fmt(other.get(f"excluded_source_rate_with_exclusions@{k}")) for k in ks],
        ["重复文档比例@K（全部 30 题）"]
        + [_fmt(other.get(f"duplicate_document_rate@{k}")) for k in ks],
        ["重复证据比例@K（26 道有答案题）"]
        + [_fmt(other.get(f"duplicate_evidence_rate@{k}")) for k in ks],
        ["返回文本 Token 数@K（均值）"]
        + [_fmt(other.get(f"returned_text_tokens@{k}_mean"), 2) for k in ks],
        ["返回文本 Token 数@K（P50）"]
        + [_fmt(other.get(f"returned_text_tokens@{k}_p50"), 2) for k in ks],
        ["返回文本 Token 数@K（P95）"]
        + [_fmt(other.get(f"returned_text_tokens@{k}_p95"), 2) for k in ks],
    ]
    lines.append("\n**其他指标**\n")
    lines.append(_markdown_table(["指标"] + k_headers, other_rows))

    latency = overall["latency_ms"]
    lines.append("\n**检索延迟（30 题，单题检索调用，单位 ms）**\n")
    lines.append(
        _markdown_table(
            ["count", "mean", "P50", "P95", "min", "max", "embedding mean", "search mean"],
            [
                [
                    str(latency["count"]),
                    _fmt(latency["mean"], 3),
                    _fmt(latency["p50"], 3),
                    _fmt(latency["p95"], 3),
                    _fmt(latency["min"], 3),
                    _fmt(latency["max"], 3),
                    _fmt(latency["embedding_mean_ms"], 3),
                    _fmt(latency["search_mean_ms"], 3),
                ]
            ],
        )
    )
    lines.append(f"\n计时范围：{latency['timer_scope']}。")
    return lines


def _render_per_type_tables(metrics: dict[str, Any], ks: list[int]) -> list[str]:
    by_type = metrics["by_question_type"]
    lines: list[str] = []

    summary_rows: list[list[str]] = []
    for question_type, data in by_type.items():
        label = QUESTION_TYPE_LABELS.get(question_type, question_type)
        doc = data["document_metrics"]
        ev = data["evidence_metrics"]
        if data["answerable_count"]:
            summary_rows.append(
                [
                    f"{label} (`{question_type}`)",
                    str(data["count"]),
                    _fmt(doc.get("hit@5")),
                    _fmt(doc.get("recall@5")),
                    _fmt(doc.get("mrr@10")),
                    _fmt(ev.get("evidence_recall@5")),
                    _fmt(ev.get("all_evidence_hit@5")),
                    _fmt(ev.get("evidence_recall@20")),
                    _fmt(ev.get("all_evidence_hit@20")),
                ]
            )
        else:
            summary_rows.append(
                [
                    f"{label} (`{question_type}`)",
                    str(data["count"]),
                    "—",
                    "—",
                    "—",
                    "—",
                    "—",
                    "—",
                    "不参与 Recall",
                ]
            )
    lines.append(
        _markdown_table(
            [
                "问题类型",
                "题数",
                "Hit@5",
                "Recall@5",
                "MRR@10",
                "Ev Recall@5",
                "All Ev Hit@5",
                "Ev Recall@20",
                "All Ev Hit@20",
            ],
            summary_rows,
        )
    )

    detail_rows: list[list[str]] = []
    for question_type, data in by_type.items():
        label = QUESTION_TYPE_LABELS.get(question_type, question_type)
        if not data["answerable_count"]:
            detail_rows.append(
                [
                    f"{label} (`{question_type}`)",
                    "无答案",
                    "—",
                    "—",
                    "—",
                    "—",
                    "—",
                    "—",
                    "—",
                ]
            )
            continue
        doc = data["document_metrics"]
        ev = data["evidence_metrics"]
        for k in ks:
            detail_rows.append(
                [
                    f"{label} (`{question_type}`)",
                    f"K={k}",
                    _fmt(doc.get(f"hit@{k}")),
                    _fmt(doc.get(f"recall@{k}")),
                    _fmt(doc.get(f"precision@{k}")),
                    _fmt(doc.get(f"mrr@{k}")),
                    _fmt(ev.get(f"evidence_recall@{k}")),
                    _fmt(ev.get(f"evidence_precision@{k}")),
                    _fmt(ev.get(f"all_evidence_hit@{k}")),
                ]
            )
    lines.append(
        _markdown_table(
            [
                "问题类型",
                "K",
                "Doc Hit",
                "Doc Recall",
                "Doc Precision",
                "Doc MRR",
                "Ev Recall",
                "Ev Precision",
                "All Ev Hit",
            ],
            detail_rows,
        )
    )
    return lines


def render_report(manifest: dict[str, Any], metrics: dict[str, Any]) -> str:
    ks = list(metrics["ks"])
    config = manifest["config"]
    model = manifest.get("model", {})
    stages = manifest.get("stages", {})
    parsing_stats = stages.get("parsing", {}).get("stats", {})
    chunk_stats = stages.get("chunking", {}).get("stats", {})
    embedding_stats = stages.get("embedding", {}).get("stats", {})
    env = manifest.get("environment", {})
    git_info = manifest.get("git", {})
    data_info = manifest.get("data", {})
    overall = metrics["overall"]
    counts = overall["counts"]
    failure = metrics.get("failure_analysis", {})

    lines: list[str] = []
    lines.append("# RAG 最小基线实验报告（Phase 04.2.1）\n")
    lines.append(
        "本报告由 `experiments/rag/run.py` 基于真实运行产物自动生成；所有指标只来自 "
        "`data/benchmark/dev.jsonl` 的 30 道开发题，未运行 120 道测试题。\n"
    )
    lines.append(
        f"- 生成时间：{manifest.get('generated_at')}\n"
        f"- 代码提交：`{git_info.get('commit')}`（branch `{git_info.get('branch')}`，"
        f"dirty={git_info.get('dirty')}）\n"
        f"- 数据指纹：`{data_info.get('dataset_fingerprint')}`\n"
        f"- 文档数：{data_info.get('documents')}（SHA-256 核对不一致 "
        f"{data_info.get('sha256_mismatches')} 份）\n"
    )

    lines.append("## 1. 基线与配置\n")
    config_rows = [
        ["数据来源", f"{config['data']['knowledge_dir']} + {config['data']['metadata_path']}"],
        ["解析配置", json.dumps(config["parsing"], ensure_ascii=False)],
        ["分块参数", f"chunk_size={config['chunking']['chunk_size']}, "
         f"chunk_overlap={config['chunking']['chunk_overlap']}, "
         f"stride={config['chunking']['chunk_size'] - config['chunking']['chunk_overlap']}"],
        ["Embedding 模型", f"`{model.get('model_name')}` (revision `{model.get('revision')}`, "
         f"source={model.get('snapshot_source')})"],
        ["模型输入限制", f"max_seq_length={model.get('max_seq_length')}, "
         f"tokenizer_model_max_length={model.get('tokenizer_model_max_length')}, "
         f"max_position_embeddings={model.get('max_position_embeddings')}, "
         f"effective={model.get('effective_max_input_tokens')}, "
         f"special_tokens={model.get('special_tokens_count')}"],
        ["向量维度 / 设备", f"{model.get('dimension')} 维 / `{model.get('device')}`"],
        ["向量存储 / 检索", "NumPy float32 本地文件；L2 归一化向量点积（余弦相似度）精确检索"],
        ["开发集", f"{config['data']['dev_benchmark_path']}（30 题）"],
        ["评测 K 值", ", ".join(map(str, ks))],
        ["Tesseract", f"{env.get('tesseract', {}).get('version')} / "
         f"langs={env.get('tesseract', {}).get('languages')} / "
         f"tessdata={env.get('tesseract', {}).get('tessdata_prefix')}"],
        ["运行环境", f"Python {env.get('python')}, {env.get('platform')}"],
    ]
    lines.append(_markdown_table(["项目", "实际配置"], config_rows))
    lines.append("")

    lines.append("## 2. 文档解析统计\n")
    lines.append(
        f"解析方案版本：schema_version={config['parsing'].get('schema_version')}；"
        "每条资料的完整解析状态、耗时、文本长度、失败原因和分段定位保存在 `parsed.jsonl`。\n"
    )
    parse_rows = []
    for file_type, stat in parsing_stats.get("by_file_type", {}).items():
        parse_rows.append(
            [
                file_type,
                str(stat["total"]),
                str(stat["ok"]),
                str(stat["empty"]),
                str(stat["failed"]),
                _fmt(stat["elapsed_ms_mean"], 3),
                _fmt(stat["elapsed_ms_max"], 3),
                str(stat["text_chars_total"]),
                json.dumps(stat.get("methods", {}), ensure_ascii=False),
            ]
        )
    overall_parse = parsing_stats.get("overall", {})
    if overall_parse:
        parse_rows.append(
            [
                "**合计**",
                str(overall_parse["total"]),
                str(overall_parse["ok"]),
                str(overall_parse["empty"]),
                str(overall_parse["failed"]),
                _fmt(overall_parse["elapsed_ms_mean"], 3),
                _fmt(overall_parse["elapsed_ms_max"], 3),
                str(overall_parse["text_chars_total"]),
                json.dumps(overall_parse.get("methods", {}), ensure_ascii=False),
            ]
        )
    lines.append(
        _markdown_table(
            [
                "格式",
                "总数",
                "成功",
                "空文本",
                "失败",
                "平均耗时 ms",
                "最大耗时 ms",
                "文本字符数",
                "解析方法分布",
            ],
            parse_rows,
        )
    )
    failures = parsing_stats.get("failures", [])
    empty_docs = parsing_stats.get("empty_documents", [])
    lines.append(
        f"\n失败资料：{len(failures)} 份；空文本文档：{len(empty_docs)} 份。\n"
    )
    if failures:
        lines.append(
            _markdown_table(
                ["doc_id", "格式", "失败原因"],
                [[f["doc_id"], f["file_type"], str(f["error"])] for f in failures],
            )
        )
    if empty_docs:
        lines.append(
            _markdown_table(
                ["doc_id", "格式"],
                [[d["doc_id"], d["file_type"]] for d in empty_docs],
            )
        )
    lines.append("")

    lines.append("## 3. 文本分块统计\n")
    chunk_rows = [
        ["Chunk 总量", str(chunk_stats.get("chunk_count", 0))],
        ["覆盖文档数", str(chunk_stats.get("documents_with_chunks", 0))],
        ["未产出 Chunk 的文档", json.dumps(chunk_stats.get("documents_without_chunks", []), ensure_ascii=False)],
        ["按格式 Chunk 数", json.dumps(chunk_stats.get("by_file_type", {}), ensure_ascii=False)],
        ["Token 长度 min / mean / P50 / P95 / max",
         f"{chunk_stats.get('token_count_min')} / {_fmt(chunk_stats.get('token_count_mean'), 3)} / "
         f"{_fmt(chunk_stats.get('token_count_p50'), 3)} / {_fmt(chunk_stats.get('token_count_p95'), 3)} / "
         f"{chunk_stats.get('token_count_max')}"],
        ["加入特殊 Token 后最大输入 Token", str(chunk_stats.get("input_token_count_max"))],
        ["Chunk 文本字符总量", str(chunk_stats.get("chunk_text_chars_total"))],
        ["重叠额外字符数", f"{chunk_stats.get('overlap_extra_chars')} "
         f"({_fmt(chunk_stats.get('overlap_extra_char_ratio'), 4)})"],
        ["重叠额外 Token 数（估算）", f"{chunk_stats.get('overlap_extra_tokens')} "
         f"({_fmt(chunk_stats.get('overlap_extra_token_ratio'), 4)})"],
    ]
    lines.append(_markdown_table(["统计项", "数值"], chunk_rows))
    lines.append(
        "\n分块使用与 Embedding 相同模型的 Tokenizer，固定窗口 96 Token，stride=80，"
        "Chunk 保存原始文本切片与来源定位；Token 截断检查在索引阶段强制执行，"
        "若加入特殊 Token 后超过模型限制会抛出异常而非静默截断。重叠额外 Token 以相邻 "
        "Chunk 字符交叠区间重新分词统计。\n"
    )

    lines.append("## 4. Embedding 与向量索引\n")
    embed_rows = [
        ["模型", f"`{model.get('model_name')}`"],
        ["模型 revision", f"`{model.get('revision')}`（{model.get('snapshot_source')}）"],
        ["输出维度", str(embedding_stats.get("dimension", model.get("dimension")))],
        ["向量数量", str(embedding_stats.get("vector_count"))],
        ["Chunk 与向量行对应", f"chunks={chunk_stats.get('chunk_count')} / vectors={embedding_stats.get('vector_count')}"],
        ["向量文件大小", f"{manifest.get('outputs', {}).get('embeddings.npy', {}).get('bytes', '—')} bytes"],
        ["归一化范数 min / mean / max",
         f"{_fmt(embedding_stats.get('norms_min'), 6)} / {_fmt(embedding_stats.get('norms_mean'), 6)} / "
         f"{_fmt(embedding_stats.get('norms_max'), 6)}"],
        ["最大范数偏差", str(embedding_stats.get("max_abs_norm_deviation"))],
        ["非有限值 / 零向量 / 范数异常", f"{embedding_stats.get('nonfinite_count')} / "
         f"{embedding_stats.get('zero_vector_count')} / {embedding_stats.get('norm_outlier_count')}"],
        ["向量化耗时 ms", _fmt(embedding_stats.get("elapsed_ms"), 1)],
        ["batch_size / device", f"{embedding_stats.get('batch_size')} / {embedding_stats.get('device')}"],
    ]
    lines.append(_markdown_table(["统计项", "数值"], embed_rows))
    lines.append("")

    lines.append("## 5. 开发集评测结果\n")
    lines.append(
        f"评测题数：{counts['questions_total']}（有答案 {counts['answerable']}，"
        f"无答案 {counts['unanswerable']}）；有答案题金标准证据共 "
        f"{counts['gold_evidence_total']} 条。有排除来源的题目 "
        f"{counts['questions_with_exclusions']} 道。\n"
    )
    lines.extend(_render_overall_tables(metrics, ks))
    lines.append("\n### 5.1 各问题类型检索表现\n")
    lines.append(
        "下表先给出 K=5/10/20 的代表性摘要；完整 K=1/3/5/10/20 分类指标紧随其后。\n"
    )
    lines.extend(_render_per_type_tables(metrics, ks))
    unanswerable = overall.get("unanswerable_similarity")
    lines.append("\n### 5.2 无答案问题\n")
    if unanswerable:
        lines.append(
            "无答案问题不纳入 Recall/Hit 分母，不设拒答阈值，仅记录检索结果与相似度分布"
            "（逐题结果见 `results.jsonl`）。\n"
        )
        lines.append(
            _markdown_table(
                ["count", "Top1 均值", "Top1 最大", "Top5 均值(均题)", "Top10 均值(均题)",
                 "Top20 均值(均题)", "Top20 均值范围"],
                [
                    [
                        str(unanswerable["count"]),
                        _fmt(unanswerable["top1_mean"], 4),
                        _fmt(unanswerable["top1_max"], 4),
                        _fmt(unanswerable["top5_mean_mean"], 4),
                        _fmt(unanswerable["top10_mean_mean"], 4),
                        _fmt(unanswerable["top20_mean_mean"], 4),
                        f"{_fmt(unanswerable['top20_mean_min'], 4)} – {_fmt(unanswerable['top20_mean_max'], 4)}",
                    ]
                ],
            )
        )
    lines.append("")

    lines.append("## 6. 失败分析\n")
    missed_total = failure.get("missed_evidence_total", 0)
    reason_counts = failure.get("missed_evidence_by_reason", {})
    lines.append(
        f"在 Top-{failure.get('top_k', max(ks))} 下，共 {counts['gold_evidence_total']} 条"
        f"金标准证据中有 {missed_total} 条未被任何进入 Top-K 的单个 Chunk 完整匹配；"
        f"涉及 {len(failure.get('incomplete_questions', []))} 道有答案题。\n"
    )
    if reason_counts:
        lines.append(
            _markdown_table(
                ["归因类别", "证据条数"],
                [
                    [
                        MISS_REASON_LABELS.get(reason, reason) + f" (`{reason}`)",
                        str(count),
                    ]
                    for reason, count in reason_counts.items()
                ],
            )
        )
        lines.append(
            "\n归因规则：若解析文本中没有与金标准定位兼容的分段，记为定位不匹配；"
            "若定位兼容但解析文本不含证据文本（含 OCR 情形），记为解析丢失/OCR 未识别；"
            "若解析文本含证据但索引中没有任何单个 Chunk 同时包含完整证据文本与兼容定位，"
            "记为分块边界；若匹配 Chunk 存在但最佳排名在 Top-K 之外，记为检索未进入 TopK。"
            "最后一项无法仅凭本基线区分 Embedding 表达不足与排序问题，未做消融前不作进一步断言。\n"
        )
    if failure.get("missed_evidence"):
        top_k = failure.get("top_k", max(ks))
        lines.append(f"**未匹配证据明细（Top-{top_k}）**\n")
        rows = []
        for item in failure["missed_evidence"]:
            text = str(item["evidence_text"]).replace("|", "\\|").replace("\n", " ")
            if len(text) > 70:
                text = text[:67] + "..."
            rows.append(
                [
                    item["question_id"],
                    QUESTION_TYPE_LABELS.get(item["question_type"], item["question_type"]),
                    item["doc_id"],
                    f"`{text}`",
                    _locator_summary(item["locator"]),
                    str(item["miss_reason"]),
                    str(item["full_index_best_rank"]) if item["full_index_best_rank"] else "未匹配任何 Chunk",
                ]
            )
        lines.append(
            _markdown_table(
                ["题目", "类型", "文档", "证据文本（截断）", "定位", "归因", "索引中最佳 Chunk 排名"],
                rows,
            )
        )
        lines.append("")
    excluded_hits = failure.get("excluded_source_hits", [])
    lines.append(f"**错误/排除来源召回（Top-20）**：{len(excluded_hits)} 次\n")
    if excluded_hits:
        lines.append(
            _markdown_table(
                ["题目", "类型", "排除文档", "首次出现排名", "最高相似度", "Top-20 中 Chunk 数"],
                [
                    [
                        item["question_id"],
                        QUESTION_TYPE_LABELS.get(item["question_type"], item["question_type"]),
                        item["excluded_doc_id"],
                        str(item["first_rank"]),
                        _fmt(item["best_score"], 4),
                        str(item["chunk_count"]),
                    ]
                    for item in excluded_hits
                ],
            )
        )
        lines.append(
            "\n本基线按要求不做元数据过滤、权威性或版本排序、文档聚合，因此旧版/误导来源"
            "进入 Top-K 属于纯向量检索的已知基线现象，归因为检索侧（未使用来源状态约束）。\n"
        )
    else:
        lines.append("本基线 Top-20 未召回到任何 `excluded_doc_ids` 中的文档。\n")

    lines.append("## 7. 限制、未完成事项与复现\n")
    lines.append(
        "- 仅实现固定 Token 窗口分块与纯向量余弦检索；未引入 BM25、RRF、混合检索、"
        "Reranker、Query Rewrite、HyDE、元数据过滤、权威性/版本排序、文档聚合、"
        "向量数据库、检索 API、Agent 接入、DBOS 索引任务或 LLM 答案生成。\n"
        "- 未运行 120 道测试题检索评测，未根据测试集调参；本阶段不设最低召回率目标。\n"
        "- 扫描 PDF 与 PNG 仅使用 Tesseract OCR；图表中的图形/柱长关系与 OCR 未识别文字"
        "不在本阶段解析能力内；OCR 结果会保留可获取的行级区域坐标。\n"
        "- 解析/分块失败会在 `parsed.jsonl` 与报告中显式记录，不静默跳过；本报告数据全部"
        "来自本地真实运行。\n"
    )
    lines.append("复现命令（仓库根目录）：\n")
    lines.append(
        "```powershell\n"
        "uv venv .venv-rag --python 3.11\n"
        "uv pip install --python .venv-rag/Scripts/python.exe -r experiments/rag/requirements.txt\n"
        ".venv-rag/Scripts/python.exe -m experiments.rag.run all\n"
        "```\n"
    )
    lines.append(
        "产物：`parsed.jsonl`、`chunks.jsonl`、`embeddings.npy`、`results.jsonl`、"
        "`metrics.json`、`manifest.json`、`report.md`（位于 Git 忽略的输出目录）。\n"
    )
    return "\n".join(lines)
