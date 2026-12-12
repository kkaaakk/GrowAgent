"""Load the replay corpus and retain the structured evidence consulted by a Run."""

from datetime import date
from functools import lru_cache
from importlib.resources import files
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

CaseId = Literal["xibei-2025-09"]
EvidenceTopic = Literal["all", "timeline", "disclosure", "response", "risk"]
SourceKind = Literal["public_web", "synthetic_internal"]


class EvidenceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^(WEB|KB)-[0-9]{2}$")
    kind: SourceKind
    title: str = Field(min_length=1)
    text: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    url: HttpUrl | None = None
    published_on: date | None = None
    topics: tuple[EvidenceTopic, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_provenance(self) -> "EvidenceRecord":
        if self.kind == "public_web":
            if (
                not self.id.startswith("WEB-")
                or self.url is None
                or self.published_on is None
            ):
                raise ValueError(
                    "Public evidence requires a WEB ID, URL and publication date."
                )
        elif (
            not self.id.startswith("KB-")
            or self.url is not None
            or self.published_on is not None
        ):
            raise ValueError("Synthetic evidence requires a KB ID and a local locator.")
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


class EvidenceStore:
    """Keep one copy of each consulted record in the Run's evidence snapshot."""

    def __init__(self, case: ResearchCase) -> None:
        self.case = case
        self._records: dict[str, EvidenceRecord] = {}

    def remember(self, record: EvidenceRecord) -> None:
        self._records.setdefault(record.id, record)

    @property
    def consulted_sources(self) -> set[SourceKind]:
        return {record.kind for record in self._records.values()}

    def snapshot(self) -> list[EvidenceRecord]:
        return [self._records[key] for key in sorted(self._records)]
