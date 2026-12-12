"""One research entry point and a local, atomic Run record."""

from datetime import UTC, datetime
from importlib.metadata import version
from time import perf_counter
from typing import Annotated, Literal
from uuid import UUID, uuid4

from agents import Runner
from agents.exceptions import UserError
from openai import APIStatusError
from pydantic import BaseModel, ConfigDict, StringConstraints

from por.agents import RUN_CONFIG, build_manager
from por.config import Settings
from por.data_platform.evidence import CaseId, EvidenceRecord, EvidenceStore, load_case
from por.models import UsageLog, UsageSummary, model_client
from por.report import InvalidReport, ReportArtifact, generate_report


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: CaseId = "xibei-2025-09"
    focus: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
        ]
        | None
    ) = None


class RunFailure(BaseModel):
    stage: Literal["research", "report"]
    kind: str
    provider_status: int | None = None
    detail: str | None = None


class RunRecord(BaseModel):
    id: UUID
    status: Literal["completed", "failed"]
    started_at: datetime
    duration_ms: int
    request: ResearchRequest
    question: str
    case_version: str
    configuration: dict[str, str | int | float | None]
    evidence: list[EvidenceRecord]
    conclusion: str | None
    report: ReportArtifact | None
    usage: UsageSummary
    error: RunFailure | None = None


class ResearchFailed(RuntimeError):
    def __init__(self, record: RunRecord) -> None:
        super().__init__(f"Research Run {record.id} failed.")
        self.record = record


async def run_research(request: ResearchRequest, settings: Settings) -> RunRecord:
    case = load_case(request.case_id)
    question = (
        f"事件：{case.title}\n时间窗：{case.start} 至 {case.end}\n{case.question}"
    )
    if request.focus:
        question += f"\n在此案例范围内优先关注：{request.focus}"

    settings.run_dir.mkdir(parents=True, exist_ok=True)
    client = model_client(settings)
    run_id = uuid4()
    started_at = datetime.now(UTC)
    start = perf_counter()
    store = EvidenceStore(case)
    usage = UsageLog(settings.settled_token_limit)
    stage: Literal["research", "report"] = "research"
    conclusion = None
    report = None
    error = None

    try:
        async with client:
            result = await Runner.run(
                build_manager(client, settings, usage),
                question,
                context=store,
                run_config=RUN_CONFIG,
                hooks=usage,
                max_turns=settings.manager_max_turns,
            )
            if (
                result.interruptions
                or not isinstance(result.final_output, str)
                or not result.final_output.strip()
            ):
                raise ValueError("The Manager did not complete a research conclusion.")
            conclusion = result.final_output.strip()
            evidence = store.snapshot()
            if store.consulted_sources != {
                "public_web",
                "synthetic_internal",
            }:
                raise ValueError(
                    "Research requires evidence from both source-specific Agents."
                )
            stage = "report"
            report = await generate_report(
                client, settings, question, conclusion, evidence, usage
            )
    except Exception as exc:
        # A provider error from a specialist may cross the native SDK tool wrapper.
        error = (
            exc.__cause__
            if isinstance(exc, UserError) and isinstance(exc.__cause__, APIStatusError)
            else exc
        )

    record = RunRecord(
        id=run_id,
        status="completed" if error is None else "failed",
        started_at=started_at,
        duration_ms=round((perf_counter() - start) * 1000),
        request=request,
        question=question,
        case_version=case.version,
        configuration={
            "agents_sdk": version("openai-agents"),
            "thinking": "disabled",
            **settings.model_dump(mode="json", exclude={"run_dir"}),
        },
        evidence=store.snapshot(),
        conclusion=conclusion,
        report=report,
        usage=usage.summary(),
        error=RunFailure(
            stage=stage,
            kind=type(error).__name__,
            provider_status=error.status_code
            if isinstance(error, APIStatusError)
            else None,
            detail=str(error) if isinstance(error, InvalidReport) else None,
        )
        if error is not None
        else None,
    )
    path = settings.run_dir / f"{run_id}.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(record.model_dump_json(indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    if error is not None:
        raise ResearchFailed(record) from error
    return record


def load_run(run_id: UUID, settings: Settings) -> RunRecord:
    return RunRecord.model_validate_json(
        (settings.run_dir / f"{run_id}.json").read_text(encoding="utf-8")
    )
