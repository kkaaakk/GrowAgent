"""PostgreSQL Run facts and the DBOS client's transactional commands."""

from datetime import datetime
from functools import lru_cache
from uuid import uuid4

from agents.exceptions import AgentsException
from dbos import DBOSClient, SQLAlchemyDatasource
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    Uuid,
    create_engine,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert

from por.brief import Approval, Clarification, ResearchRequest
from por.config import Settings, database_url
from por.data_platform.evidence import load_case

APP = "public-opinion-research-v2"
VERSION = "phase02-v1"
SYSTEM = "por_dbos"
QUEUE = "por-research"
WORKFLOW = "por.run"
HUMAN_TOPIC = "por.human"
TERMINAL = {"completed", "failed", "cancelled", "rejected", "expired", "interrupted"}

_metadata = MetaData(schema="por_app")
_runs = Table(
    "runs",
    _metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("owner", String(64), nullable=False),
    Column("request_key", String(128), nullable=False),
    Column("request", JSONB, nullable=False),
    Column("configuration", JSONB, nullable=False),
    Column("case_version", String, nullable=False),
    Column("question", String, nullable=False),
    Column("phase", String, nullable=False),
    Column("pending", JSONB(none_as_null=True)),
    Column("brief", JSONB(none_as_null=True)),
    Column("research", JSONB(none_as_null=True)),
    Column("report", JSONB(none_as_null=True)),
    Column("error", JSONB(none_as_null=True)),
    Column("cancel_requested", Boolean, nullable=False, server_default=text("false")),
    Column(
        "submitted_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    UniqueConstraint("owner", "request_key"),
)
_calls = Table(
    "model_calls",
    _metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column(
        "run_id",
        Uuid(as_uuid=False),
        ForeignKey(_runs.c.id),
        nullable=False,
        index=True,
    ),
    Column("component", String, nullable=False),
    Column("status", String, nullable=False),
    Column("usage", JSONB(none_as_null=True)),
    Column(
        "started_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    Column("finished_at", DateTime(timezone=True)),
)


class RunNotFound(LookupError):
    pass


class RunConflict(ValueError):
    pass


class RunCancelled(AgentsException):
    """The Run has a durable cancellation request."""


class TokenLimitReached(AgentsException):
    """Settled Usage reached this Run's configured threshold."""


@lru_cache(maxsize=4)
def _engine(url: str):
    return create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})


def engine():
    return _engine(database_url())


@lru_cache(maxsize=4)
def _client(url: str) -> DBOSClient:
    return DBOSClient(
        system_database_engine=_engine(url),
        dbos_system_schema=SYSTEM,
        application_name=APP,
        retry_connection_errors=False,
    )


def client() -> DBOSClient:
    return _client(database_url())


@lru_cache(maxsize=4)
def datasource(url: str) -> SQLAlchemyDatasource:
    return SQLAlchemyDatasource.create(url, engine=_engine(url), schema=SYSTEM)


def prepare_database() -> None:
    with engine().begin() as db:
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('por-v2-schema-init'))"))
        db.execute(text("CREATE SCHEMA IF NOT EXISTS por_app"))
        _metadata.create_all(db)
    datasource(database_url())


def transaction(name, operation, *args):
    source = datasource(database_url())
    return source.run_tx_step(
        {"name": name, "isolation_level": "READ COMMITTED"},
        lambda: operation(source.sql_session(), *args),
    )


def _row(db, run_id: str, *, owner: str | None = None, lock: bool = False):
    statement = select(_runs).where(_runs.c.id == run_id)
    if owner is not None:
        statement = statement.where(_runs.c.owner == owner)
    if lock:
        statement = statement.with_for_update()
    row = db.execute(statement).mappings().one_or_none()
    if row is None:
        raise RunNotFound("Run not found.")
    return row


def _write(db, run_id: str, **values) -> None:
    db.execute(update(_runs).where(_runs.c.id == run_id).values(**values))


def _active(db, run_id: str):
    row = _row(db, run_id, lock=True)
    if row["cancel_requested"] or row["phase"] in TERMINAL:
        raise RunCancelled("Run no longer admits work.")
    return row


def submit(owner: str, key: str, request: ResearchRequest, settings: Settings) -> str:
    request_data = request.model_dump(mode="json")
    case = load_case(request.case_id)
    run_id = str(uuid4())
    with engine().begin() as db:
        inserted = db.scalar(
            pg_insert(_runs)
            .values(
                id=run_id,
                owner=owner,
                request_key=key,
                request=request_data,
                configuration=settings.model_dump(mode="json"),
                case_version=case.version,
                question=request.question(case),
                phase="queued",
            )
            .on_conflict_do_nothing(index_elements=[_runs.c.owner, _runs.c.request_key])
            .returning(_runs.c.id)
        )
        if inserted is None:
            previous = db.execute(
                select(_runs.c.id, _runs.c.request).where(
                    _runs.c.owner == owner, _runs.c.request_key == key
                )
            ).one()
            if previous.request != request_data:
                raise RunConflict(
                    "Idempotency-Key already belongs to a different request."
                )
            return previous.id
        client().enqueue_in_transaction(
            db,
            {
                "queue_name": QUEUE,
                "workflow_name": WORKFLOW,
                "workflow_id": run_id,
                "app_version": VERSION,
                "authenticated_user": owner,
            },
            run_id,
        )
    return run_id


def interact(
    run_id: str, owner: str, kind: str, command: Approval | Clarification
) -> None:
    with engine().begin() as db:
        row = _row(db, run_id, owner=owner, lock=True)
        pending = row["pending"]
        if (
            not pending
            or row["cancel_requested"]
            or pending["kind"] != kind
            or pending["version"] != command.version
            or pending["accepted"]
            or db.scalar(select(func.clock_timestamp())).timestamp()
            >= pending["expires_at"]
        ):
            raise RunConflict("The supplied interaction version is no longer pending.")
        if isinstance(command, Clarification):
            if command.answers.keys() - {
                question["id"] for question in pending["questions"]
            }:
                raise RunConflict("Answers must reference the pending questions.")
        elif command.decision == "edit" and pending["edits_remaining"] == 0:
            raise RunConflict("Brief edit limit reached.")
        _write(db, run_id, pending={**pending, "accepted": True})
        client().send_in_transaction(
            db,
            run_id,
            {"kind": kind, **command.model_dump(mode="json")},
            topic=HUMAN_TOPIC,
            idempotency_key=f"human:{command.version}",
        )


def cancel(run_id: str, owner: str) -> None:
    with engine().begin() as db:
        row = _row(db, run_id, owner=owner, lock=True)
        if row["phase"] in TERMINAL or row["cancel_requested"]:
            return
        _write(db, run_id, cancel_requested=True)
        client().send_in_transaction(
            db, run_id, {"kind": "cancel"}, topic=HUMAN_TOPIC, idempotency_key="cancel"
        )


def begin_run(db, run_id: str) -> dict:
    row = _active(db, run_id)
    _write(db, run_id, phase="planning", started_at=func.clock_timestamp())
    return {
        key: row[key]
        for key in ("configuration", "request", "case_version", "question")
    }


def set_phase(db, run_id: str, phase: str, **values) -> None:
    _active(db, run_id)
    _write(db, run_id, phase=phase, pending=None, **values)


def store_brief(db, run_id: str, brief: dict) -> None:
    set_phase(db, run_id, "research", brief=brief)


def store_research(db, run_id: str, research: dict) -> None:
    set_phase(db, run_id, "report", research=research)


def open_interaction(
    db,
    run_id: str,
    kind: str,
    version: int,
    values: dict,
    seconds: int,
    deadline: float | None,
) -> float:
    _active(db, run_id)
    if deadline is None:
        deadline = db.scalar(select(func.clock_timestamp())).timestamp() + seconds
    pending = {
        "kind": kind,
        "version": version,
        "expires_at": deadline,
        "accepted": False,
        **values,
    }
    _write(db, run_id, phase=f"awaiting_{kind}", pending=pending)
    return deadline


def finish(
    db, run_id: str, phase: str, report: dict | None = None, error: dict | None = None
) -> str:
    row = _row(db, run_id, lock=True)
    if row["phase"] in TERMINAL:
        return row["phase"]
    if row["cancel_requested"]:
        phase, report, error = "cancelled", None, None
    _write(
        db,
        run_id,
        phase=phase,
        pending=None,
        report=report,
        error=error,
        finished_at=func.clock_timestamp(),
    )
    return phase


def check_active(run_id: str) -> None:
    with engine().begin() as db:
        _active(db, run_id)


def admit_model(run_id: str, component: str, limit: int | None) -> str:
    call_id = str(uuid4())
    with engine().begin() as db:
        _active(db, run_id)
        if limit is not None:
            settled = db.scalar(
                select(
                    func.coalesce(
                        func.sum(_calls.c.usage["total_tokens"].as_integer()), 0
                    )
                ).where(_calls.c.run_id == run_id)
            )
            if settled >= limit:
                raise TokenLimitReached(
                    "Settled tokens reached the configured threshold."
                )
        db.execute(
            insert(_calls).values(
                id=call_id, run_id=run_id, component=component, status="admitted"
            )
        )
    return call_id


def settle_model(run_id: str, call_id: str, status: str, usage: dict | None) -> None:
    with engine().begin() as db:
        _row(db, run_id, lock=True)
        db.execute(
            update(_calls)
            .where(
                _calls.c.id == call_id,
                _calls.c.run_id == run_id,
                _calls.c.status == "admitted",
            )
            .values(status=status, usage=usage, finished_at=func.clock_timestamp())
        )


def _usage(db, run_id: str) -> dict:
    receipts = []
    for row in db.execute(
        select(_calls)
        .where(_calls.c.run_id == run_id)
        .order_by(_calls.c.started_at, _calls.c.id)
    ).mappings():
        receipts.append(
            {
                "component": row["component"],
                "status": row["status"],
                **(row["usage"] or {}),
            }
        )
    totals = {}
    complete = True
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        values = [receipt[key] for receipt in receipts if receipt.get(key) is not None]
        totals[key] = sum(values) if values else None
        complete = complete and len(values) == len(receipts)
    return {
        "calls_started": len(receipts),
        "calls_returned": sum(r["status"] == "returned" for r in receipts),
        "complete": complete,
        **totals,
        "receipts": receipts,
    }


def read(run_id: str, owner: str) -> dict:
    with engine().connect() as db:
        record = dict(_row(db, run_id, owner=owner))
        usage = _usage(db, run_id)
    native = client().retrieve_workflow(run_id).get_status().status
    phase = record.pop("phase")
    started: datetime | None = record["started_at"]
    finished: datetime | None = record["finished_at"]
    if phase in TERMINAL:
        status = phase
    elif native in ("ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"):
        status = {
            "ERROR": "failed",
            "CANCELLED": "cancelled",
            "MAX_RECOVERY_ATTEMPTS_EXCEEDED": "interrupted",
        }[native]
    else:
        status = "cancel_requested" if record["cancel_requested"] else phase
    record.pop("request_key")
    return {
        **record,
        "status": status,
        "phase": phase,
        "native_status": native,
        "usage": usage,
        "duration_ms": round((finished - started).total_seconds() * 1000)
        if started and finished
        else None,
    }
