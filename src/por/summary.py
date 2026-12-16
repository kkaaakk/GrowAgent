"""Structured research summary and its durable compaction boundary."""

import json
from hashlib import sha256
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class Finding(BaseModel):
    """One research finding bound to the evidence that supports it."""

    model_config = ConfigDict(extra="forbid")

    statement: str = Field(min_length=1)
    evidence_ids: tuple[str, ...] = ()
    research_ids: tuple[str, ...] = ()
    conditions: str | None = None


class CompletedTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=1)
    outcome: str | None = None
    evidence_ids: tuple[str, ...] = ()


class EvidenceGap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gap: str = Field(min_length=1)
    needed: str | None = None


class Conflict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1)
    positions: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()


class PendingTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=1)


class ResearchSummary(BaseModel):
    """Facts, references, progress and open questions kept across compaction."""

    model_config = ConfigDict(extra="forbid")

    findings: tuple[Finding, ...] = ()
    completed_tasks: tuple[CompletedTask, ...] = ()
    evidence_gaps: tuple[EvidenceGap, ...] = ()
    conflicts: tuple[Conflict, ...] = ()
    pending_tasks: tuple[PendingTask, ...] = ()

    def references(self) -> tuple[set[str], set[str]]:
        evidence_ids = {
            ref
            for item in (*self.findings, *self.completed_tasks, *self.conflicts)
            for ref in item.evidence_ids
        }
        research_ids = {ref for item in self.findings for ref in item.research_ids}
        return evidence_ids, research_ids

    def is_empty(self) -> bool:
        return not (
            self.findings
            or self.completed_tasks
            or self.evidence_gaps
            or self.conflicts
            or self.pending_tasks
        )


class CompactionBoundary(BaseModel):
    """The immutable prefix of SDK history replaced by a summary.

    ``items`` counts history items and ``anchor`` fingerprints the last covered item,
    so a boundary can be revalidated against replayed SDK history instead of trusting
    a bare array index.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: int = Field(ge=1)
    anchor: str = Field(min_length=1)

    def covers(self, items: list[Any]) -> bool:
        return self.items <= len(items) and fingerprint(items[self.items - 1]) == self.anchor


def fingerprint(item: Any) -> str:
    """A stable identity for one SDK history item."""
    try:
        text = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        text = repr(item)
    return sha256(text.encode("utf-8")).hexdigest()[:32]
