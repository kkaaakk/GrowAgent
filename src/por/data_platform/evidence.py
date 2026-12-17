"""The canonical store for full tool evidence and its pagination helpers."""

from datetime import date
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator
from sqlalchemy import Column, ForeignKey, String, Table, Uuid, select
from sqlalchemy.dialects.postgresql import JSONB, insert

from por.db import metadata, runs, sessions

EvidenceTopic = Literal["all", "timeline", "disclosure", "response", "risk"]
SourceKind = Literal["public_web", "synthetic_internal", "tool_output"]
REFERENCE_PATTERN = r"^(?:WEB|KB|MCP)-(?:[0-9]{2}|[0-9a-f]{24})$"
_PREFIX = {"public_web": "WEB", "synthetic_internal": "KB", "tool_output": "MCP"}

_evidence = Table(
    "growth_evidence",
    metadata,
    Column(
        "run_id",
        Uuid(as_uuid=False),
        ForeignKey(runs.c.run_id, ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("ref", String(32), primary_key=True),
    Column("record", JSONB, nullable=False),
)


class EvidenceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=REFERENCE_PATTERN)
    kind: SourceKind
    title: str = Field(min_length=1)
    text: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    url: HttpUrl | None = None
    published_on: date | None = None
    topics: tuple[EvidenceTopic, ...] = ()
    document_id: str | None = None
    chunk_id: str | None = None

    @model_validator(mode="after")
    def validate_provenance(self) -> "EvidenceRecord":
        if not self.id.startswith(_PREFIX[self.kind] + "-"):
            raise ValueError("Evidence ID must match its source kind.")
        if self.kind == "public_web" and self.url is None:
            raise ValueError("Public evidence requires a source URL.")
        if self.kind == "synthetic_internal" and (
            self.url is not None or self.published_on is not None
        ):
            raise ValueError("Synthetic evidence requires a local locator.")
        return self


def record_result(
    kind: SourceKind,
    title: str,
    text: str,
    locator: str,
    *,
    url: str | None = None,
    document_id: str | None = None,
    chunk_id: str | None = None,
) -> EvidenceRecord:
    tag = sha256(
        f"{locator}\0{url or ''}\0{document_id or ''}\0{chunk_id or ''}\0{text}".encode()
    ).hexdigest()[:24]
    return EvidenceRecord(
        id=f"{_PREFIX[kind]}-{tag}",
        kind=kind,
        title=title,
        text=text,
        locator=locator,
        url=url,
        document_id=document_id,
        chunk_id=chunk_id,
    )


def save_records(db, run_id: str, records: list[EvidenceRecord]) -> None:
    if records:
        db.execute(
            insert(_evidence)
            .values(
                [
                    {
                        "run_id": run_id,
                        "ref": item.id,
                        "record": item.model_dump(mode="json"),
                    }
                    for item in {record.id: record for record in records}.values()
                ]
            )
            .on_conflict_do_nothing()
        )


def read_records(
    db, run_id: str, session_id: str, user_id: str, refs: list[str]
) -> list[EvidenceRecord]:
    if not refs:
        return []

    owned_run = (
        select(runs.c.run_id)
        .join(sessions)
        .where(
            runs.c.session_id == session_id,
            sessions.c.user_id == user_id,
            runs.c.run_id == run_id,
            runs.c.status == "running",
        )
    )
    results = dict(
        db.execute(
            select(_evidence.c.ref, _evidence.c.record).where(
                _evidence.c.run_id.in_(owned_run), _evidence.c.ref.in_(refs)
            )
        ).all()
    )
    if set(refs) - results.keys():
        raise LookupError("A Run evidence reference is missing.")
    return [EvidenceRecord.model_validate(results[ref]) for ref in refs]


def records_for_run(db, run_id: str) -> list[EvidenceRecord]:
    """All evidence records saved for a Run (ownership is verified by the caller)."""
    rows = db.execute(
        select(_evidence.c.record).where(_evidence.c.run_id == run_id)
    ).scalars().all()
    return [EvidenceRecord.model_validate(row) for row in rows]


def page(text: str, offset: int, limit: int) -> dict:
    end = min(offset + limit, len(text))
    return {
        "text": text[offset:end],
        "offset": offset,
        "total_chars": len(text),
        "next_offset": end if end < len(text) else None,
    }


def preview(record: EvidenceRecord, limit: int | None) -> dict:
    return {
        **record.model_dump(mode="json", exclude={"text", "topics"}, exclude_none=True),
        **page(record.text, 0, limit if limit is not None else len(record.text)),
    }
