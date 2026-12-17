"""Document-level and evidence-level retrieval metrics.

Document metrics use the deduplicated document ranking. Evidence metrics check
whether frozen gold evidence text appears in the Top-K chunk text. No-answer
questions are excluded from Hit/Recall/MRR denominators and reported separately.
"""

from __future__ import annotations

import re

from experiments.evaluation.common import mean


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def dedup_docs(results: list[dict]) -> list[str]:
    seen = set()
    ranking = []
    for row in results:
        if row["document_id"] not in seen:
            seen.add(row["document_id"])
            ranking.append(row["document_id"])
    return ranking


def evaluate_question(
    question: dict,
    results: list[dict],
    ks: list[int],
    path_to_id: dict[str, str],
    doc_owner: dict[str, str] | None = None,
) -> dict:
    gold_docs = set(question.get("gold_doc_ids") or [])
    gold_doc_ids = {path_to_id[path] for path in gold_docs if path in path_to_id}
    ranking = dedup_docs(results)
    output: dict = {
        "answerable": bool(question.get("answerable")),
        "tags": question.get("tags") or [],
        "ranked_docs": ranking[: max(ks)],
        "returned_docs": len(ranking),
    }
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
    matched_anywhere = [any(item in text for text in texts) for item in evidence]
    output["evidence_matched"] = sum(matched_anywhere)
    output["evidence_total"] = len(evidence)
    for k in ks:
        subset = texts[:k]
        hits = [any(item in text for text in subset) for item in evidence]
        output[f"evidence_recall@{k}"] = sum(hits) / len(hits) if hits else None
        output[f"all_evidence_hit@{k}"] = all(hits) if hits else None

    expected_pages = set(question.get("expected_pages") or [])
    if expected_pages:
        found = set()
        for row in top_results:
            locator = row.get("locator") or {}
            found.update(int(page) for page in locator.get("pages") or [])
            if locator.get("page"):
                found.add(int(locator["page"]))
        output["page_hit@k"] = expected_pages <= found
        output["pages_found"] = sorted(found)
    else:
        output["page_hit@k"] = None

    isolation_ids = {
        path_to_id[path]
        for path in (question.get("isolation_doc_ids") or [])
        if path in path_to_id
    }
    leaked = []
    for row in top_results:
        document_id = row["document_id"]
        owner = (doc_owner or {}).get(document_id)
        if document_id in isolation_ids or (owner and owner != question.get("user_id")):
            leaked.append(document_id)
    output["cross_user_leak"] = bool(leaked)
    output["leaked_docs"] = leaked
    output["no_answer_returned"] = (
        len(top_results) > 0 if not question.get("answerable") else None
    )
    return output


def summarize(rows: list[dict], ks: list[int]) -> dict:
    ks = sorted(ks)
    answerable = [row for row in rows if row["metrics"]["answerable"]]
    summary: dict = {
        "questions": len(rows),
        "answerable": len(answerable),
        "no_answer": len(rows) - len(answerable),
    }
    for k in ks:
        for metric in ("hit", "recall", "mrr", "evidence_recall", "all_evidence_hit"):
            summary[f"{metric}@{k}"] = mean(
                [row["metrics"].get(f"{metric}@{k}") for row in answerable]
            )
    page_rows = [
        row["metrics"]["page_hit@k"]
        for row in rows
        if row["metrics"].get("page_hit@k") is not None
    ]
    summary["page_hit@k"] = mean(page_rows)
    summary["page_questions"] = len(page_rows)
    summary["cross_user_leak"] = sum(
        1 for row in rows if row["metrics"].get("cross_user_leak")
    )
    no_answer = [row for row in rows if not row["metrics"]["answerable"]]
    summary["no_answer_returned"] = sum(
        1 for row in no_answer if row["metrics"].get("no_answer_returned")
    )
    summary["no_answer_return_rate"] = (
        round(summary["no_answer_returned"] / len(no_answer), 4) if no_answer else None
    )
    return summary
