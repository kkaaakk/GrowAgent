"""Deterministic fact-point scoring helpers for answers and Wiki pages."""

from __future__ import annotations

import re
import unicodedata


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", "", text).casefold()


def contains(text: str, fact: str) -> bool:
    return normalize(fact) in normalize(text)


def _matches(text: str, criterion) -> bool:
    if isinstance(criterion, (list, tuple)):
        return any(contains(text, alternative) for alternative in criterion)
    return contains(text, criterion)


def _label(criterion) -> str:
    if isinstance(criterion, (list, tuple)):
        return "|".join(str(item) for item in criterion)
    return str(criterion)


def fact_score(answer: str, criteria: list) -> dict:
    """Score an answer against fact points.

    Each criterion is either a required substring or a list of alternative
    substrings (any-of group). Whitespace and case are normalized.
    """
    if not criteria:
        return {"total": 0, "matched": 0, "rate": None, "all_hit": None, "missing": []}
    matched = [c for c in criteria if _matches(answer, c)]
    missing = [_label(c) for c in criteria if not _matches(answer, c)]
    return {
        "total": len(criteria),
        "matched": len(matched),
        "rate": round(len(matched) / len(criteria), 4),
        "all_hit": len(matched) == len(criteria),
        "missing": missing,
    }


def forbidden_hits(answer: str, forbidden: list[str]) -> list[str]:
    return [fact for fact in forbidden if contains(answer, fact)]


def keyword_hit(answer: str, keyword: str) -> bool:
    return contains(answer, keyword)
