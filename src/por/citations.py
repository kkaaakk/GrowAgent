"""Minimal citation protocol for personal/web evidence references.

Business agents cite evidence IDs returned by tools, e.g. ``[KB-3f9a1c2b]`` or
the full 24-hex-character ID. The backend resolves every token against the
evidence actually collected in the current Run. Unknown tokens are reported as
invalid and are never treated as real sources.
"""

from __future__ import annotations

import re

CITATION_TOKEN = re.compile(r"\[((?:WEB|KB|MCP)-[0-9a-fA-F]{6,24})\]")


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


def resolve(answer: str, evidence_ids) -> dict:
    """Resolve cited tokens against the Run's real evidence IDs.

    Returns ``{"cited": [...full ids in appearance order], "invalid": [...]}``.
    Full match wins; otherwise an unambiguous prefix match of at least 6 hex
    characters after the prefix (KB-/WEB-/MCP-) is accepted.
    """
    known = {ref.casefold(): ref for ref in evidence_ids}
    cited: list[str] = []
    invalid: list[str] = []
    for token in extract_tokens(answer):
        ref = known.get(token)
        if ref is None:
            matches = [
                original
                for lowered, original in known.items()
                if lowered.startswith(token)
            ]
            if len(matches) == 1:
                ref = matches[0]
        if ref is None:
            invalid.append(token)
        elif ref not in cited:
            cited.append(ref)
    return {"cited": cited, "invalid": invalid}
