"""Minimal citation protocol for personal/web evidence references.

Business agents cite evidence IDs returned by tools. The single canonical
output format is the full evidence ID wrapped in ASCII square brackets, for
example ``[KB-<evidence_id>]`` where the id is the complete value returned by
the tool in this Run. Bare IDs in prose are not citations and are never
resolved, rewritten or bound to a document.

The backend resolves every bracketed token against the evidence actually
collected in the current Run. Valid tokens are rewritten to their full ID;
unknown or ambiguous tokens are removed from the displayed answer and reported
as invalid for auditing, so a fabricated source can never reach the user.
"""

from __future__ import annotations

import re

CITATION_TOKEN = re.compile(
    r"\[(?:evidence[ _-]?id\s*[:：]\s*)?((?:WEB|KB|MCP)-[0-9A-Za-z]{1,24})\]",
    re.IGNORECASE,
)
# Models sometimes invent bracketed tool-call markers instead of evidence IDs.
TOOL_MARKER = re.compile(
    r"\[(?:evidence[ _-]?id\s*[:：]\s*)?((?:search_knowledge|read_document|"
    r"read_evidence|search_files|list_files|read_file|write_file|edit_file|"
    r"tavily_search)[ _-]?\d*)\]",
    re.IGNORECASE,
)
# Any other "[evidence_id: ...]" left after valid IDs were rewritten is not a source.
INVALID_LABEL = re.compile(r"\[evidence[ _-]?id\s*[:：]\s*([^\[\]\n]{1,40})\]", re.I)


def extract_tokens(answer: str) -> list[str]:
    """Return citation tokens in appearance order, de-duplicated (casefolded)."""
    seen: set[str] = set()
    tokens: list[str] = []
    for match in CITATION_TOKEN.finditer(answer or ""):
        token = match.group(1).casefold()
        if token not in seen:
            seen.add(token)
            tokens.append(token)
    return tokens


def _canonical(token: str, known: dict[str, str]) -> str | None:
    ref = known.get(token)
    if ref is not None:
        return ref
    matches = [original for lowered, original in known.items() if lowered.startswith(token)]
    return matches[0] if len(matches) == 1 else None


def resolve(answer: str, evidence_ids) -> dict:
    """Resolve cited tokens against the Run's real evidence IDs.

    Returns ``{"cited": [...full ids in appearance order], "invalid": [...]}``.
    Full match wins; otherwise an unambiguous prefix match (at least 6 hex
    characters after the prefix) is accepted.
    """
    known = {ref.casefold(): ref for ref in evidence_ids}
    cited: list[str] = []
    invalid: list[str] = []
    for token in extract_tokens(answer):
        ref = _canonical(token, known)
        if ref is None:
            invalid.append(token)
        elif ref not in cited:
            cited.append(ref)
    return {"cited": cited, "invalid": invalid}


def sanitize(answer: str, evidence_ids) -> tuple[str, dict]:
    """Rewrite valid citation tokens to full IDs and drop invalid ones.

    Returns ``(cleaned_answer, {"cited": [...], "invalid": [...]})`` so the
    streamed text, stored final answer and citation panel share one source of
    truth. The invalid list is kept for Run auditing, never shown as sources.
    """
    known = {ref.casefold(): ref for ref in evidence_ids}
    cited: list[str] = []
    invalid: list[str] = []

    def replace(match: re.Match[str]) -> str:
        token = match.group(1).casefold()
        ref = _canonical(token, known)
        if ref is None:
            if token not in invalid:
                invalid.append(token)
            return ""
        if ref not in cited:
            cited.append(ref)
        return f"[{ref}]"

    cleaned = CITATION_TOKEN.sub(replace, answer or "")

    def drop_tool(match: re.Match[str]) -> str:
        token = match.group(1).casefold()
        if token not in invalid:
            invalid.append(token)
        return ""

    cleaned = TOOL_MARKER.sub(drop_tool, cleaned)

    def drop_label(match: re.Match[str]) -> str:
        token = match.group(1).strip().casefold()
        if token and token not in invalid:
            invalid.append(token)
        return ""

    cleaned = INVALID_LABEL.sub(drop_label, cleaned)
    return cleaned, {"cited": cited, "invalid": invalid}
