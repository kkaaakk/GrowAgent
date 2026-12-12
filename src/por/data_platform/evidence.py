"""The frozen corpus and the canonical store for full tool evidence."""

from datetime import date
from functools import lru_cache
from hashlib import sha256
from importlib.resources import files
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator
from sqlalchemy import Column, MetaData, String, Table, Uuid, select
from sqlalchemy.dialects.postgresql import JSONB, insert

CaseId = Literal["xibei-2025-09"]
EvidenceTopic = Literal["all", "timeline", "disclosure", "response", "risk"]
SourceKind = Literal["public_web", "synthetic_internal", "tool_output"]
REFERENCE_PATTERN = r"^(?:WEB|KB|MCP)-(?:[0-9]{2}|[0-9a-f]{24})$"
_PREFIX = {"public_web": "WEB", "synthetic_internal": "KB", "tool_output": "MCP"}
_metadata = MetaData(schema="por_app")
_evidence = Table(
    "evidence",
    _metadata,
    Column("run_id", Uuid(as_uuid=False), primary_key=True),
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


class ResearchCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: CaseId
    version: str
    title: str
    start: date
    end: date
    question: str
    evidence: tuple[EvidenceRecord, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_case(self) -> "ResearchCase":
        if len({item.id for item in self.evidence}) != len(self.evidence):
            raise ValueError("Evidence IDs must be unique within the corpus.")
        if {item.kind for item in self.evidence} != {
            "public_web",
            "synthetic_internal",
        }:
            raise ValueError(
                "The replay case requires public and synthetic internal material."
            )
        if self.start > self.end:
            raise ValueError("The case start date must be at or before the end date.")
        return self


@lru_cache(maxsize=1)
def load_case(case_id: CaseId) -> ResearchCase:
    case = ResearchCase.model_validate_json(
        files(__package__).joinpath("xibei-2025-09.json").read_text(encoding="utf-8")
    )
    if case.id != case_id:
        raise ValueError("The requested case does not match the replay corpus.")
    return case


def prepare(db) -> None:
    _metadata.create_all(db)


def record_result(
    kind: SourceKind, title: str, text: str, locator: str, *, url: str | None = None
) -> EvidenceRecord:
    tag = sha256(f"{locator}\0{url or ''}\0{text}".encode()).hexdigest()[:24]
    return EvidenceRecord(
        id=f"{_PREFIX[kind]}-{tag}",
        kind=kind,
        title=title,
        text=text,
        locator=locator,
        url=url,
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


def read_records(db, run_id: str, refs: list[str]) -> list[EvidenceRecord]:
    if not refs:
        return []
    results = dict(
        db.execute(
            select(_evidence.c.ref, _evidence.c.record).where(
                _evidence.c.run_id == run_id, _evidence.c.ref.in_(refs)
            )
        ).all()
    )
    if set(refs) - results.keys():
        raise LookupError("A Run evidence reference is missing.")
    return [EvidenceRecord.model_validate(results[ref]) for ref in refs]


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
