"""PostgreSQL Run facts and the DBOS client's transactional commands."""

from contextvars import ContextVar
from datetime import datetime
from functools import lru_cache
from uuid import uuid4

from agents.exceptions import AgentsException
from dbos import DBOSClient, SQLAlchemyDatasource
from dbos import error as dbos_error
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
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

from por import events, images
from por.brief import Approval, Clarification, ResearchRequest
from por.config import Settings, database_url
from por.data_platform import evidence
from por.data_platform.evidence import load_case

APP = "public-opinion-research-v2"
VERSION = "phase035-v1"
SYSTEM = "por_dbos"
QUEUE = "por-research"
WORKFLOW = "por.run"
TERMINAL = {"completed", "failed", "cancelled", "rejected", "expired", "interrupted"}
NATIVE_TERMINAL = {"SUCCESS", "ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"}
execution_generation: ContextVar[tuple[str, int] | None] = ContextVar(
    "por_execution_generation", default=None
)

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
    Column("image_context", String),
    Column("generation", Integer, nullable=False, server_default=text("0")),
    Column("interaction_version", Integer, nullable=False, server_default=text("0")),
    Column("retry_key", String(128)),
    Column("stopped_phase", String),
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
_images = Table(
    "run_images",
    _metadata,
    Column("run_id", Uuid(as_uuid=False), ForeignKey(_runs.c.id), primary_key=True),
    Column("position", Integer, primary_key=True),
    Column("media_type", String, nullable=False),
    Column("content", LargeBinary, nullable=False),
)
_retries = Table(
    "run_retries",
    _metadata,
    Column("run_id", Uuid(as_uuid=False), ForeignKey(_runs.c.id), primary_key=True),
    Column("key", String(128), primary_key=True),
    Column("native_status", String, nullable=False),
    Column("completed_at", BigInteger),
    Column("start_step", Integer, nullable=False),
    Column("keep", JSONB, nullable=False),
    Column("activated", Boolean, nullable=False, server_default=text("false")),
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
    Column("invocation_id", Uuid(as_uuid=False)),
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
_tools = Table(
    "tool_calls",
    _metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column(
        "run_id",
        Uuid(as_uuid=False),
        ForeignKey(_runs.c.id),
        nullable=False,
        index=True,
    ),
    Column("invocation_id", Uuid(as_uuid=False), nullable=False),
    Column("sdk_call_id", String, nullable=False),
    Column("name", String, nullable=False),
    Column("search", Boolean, nullable=False),
    Column("status", String, nullable=False),
    Column("generation", Integer, nullable=False, server_default=text("0")),
    Column(
        "started_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    Column("finished_at", DateTime(timezone=True)),
)
_agents = Table(
    "agent_calls",
    _metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column(
        "run_id",
        Uuid(as_uuid=False),
        ForeignKey(_runs.c.id),
        nullable=False,
        index=True,
    ),
    Column("role", String, nullable=False),
    Column("sdk_call_id", String, nullable=False),
    Column("status", String, nullable=False),
    Column("generation", Integer, nullable=False, server_default=text("0")),
    Column("result", String),
    Column("evidence_ids", JSONB),
    Column("tools", JSONB),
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


class CallLimitReached(AgentsException):
    """The specified physical call allowance is exhausted."""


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


def prepare_app_schema(db) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('por-v2-schema-init'))"))
    db.execute(text("CREATE SCHEMA IF NOT EXISTS por_app"))


def prepare_database() -> None:
    with engine().begin() as db:
        prepare_app_schema(db)
        _metadata.create_all(db)
        db.execute(
            text(
                "ALTER TABLE por_app.model_calls ADD COLUMN IF NOT EXISTS invocation_id uuid"
            )
        )
        db.execute(
            text("""
            ALTER TABLE por_app.runs
                ADD COLUMN IF NOT EXISTS image_context varchar,
                ADD COLUMN IF NOT EXISTS generation integer NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS interaction_version integer NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS retry_key varchar(128),
                ADD COLUMN IF NOT EXISTS stopped_phase varchar
        """)
        )
        db.execute(
            text(
                "ALTER TABLE por_app.tool_calls ADD COLUMN IF NOT EXISTS generation integer NOT NULL DEFAULT 0"
            )
        )
        db.execute(
            text(
                "ALTER TABLE por_app.agent_calls ADD COLUMN IF NOT EXISTS generation integer NOT NULL DEFAULT 0"
            )
        )
        evidence.prepare(db)
        events.prepare(db)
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
    _require_current_generation(row)
    if row["cancel_requested"] or row["phase"] in TERMINAL:
        raise RunCancelled("Run no longer admits work.")
    return row


def _require_current_generation(row) -> None:
    execution = execution_generation.get()
    if (
        execution is not None
        and execution[0] == row["id"]
        and execution[1] != row["generation"]
    ):
        raise dbos_error.DBOSWorkflowConflictIDError(row["id"])


def human_topic(generation: int) -> str:
    return f"por.human.{generation}"


def submit(owner: str, key: str, request: ResearchRequest, settings: Settings) -> str:
    uploads = images.validate_images(request.images)
    request_data = request.model_dump(mode="json", exclude={"images"})
    if uploads:
        request_data["images"] = [item.metadata for item in uploads]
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
        if uploads:
            db.execute(
                insert(_images),
                [
                    {
                        "run_id": run_id,
                        "position": item.metadata["position"],
                        "media_type": item.metadata["media_type"],
                        "content": item.content,
                    }
                    for item in uploads
                ],
            )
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
        events.append(db, run_id, 0, "run_queued")
    return run_id


def read_images(run_id: str) -> list[tuple[str, bytes]]:
    with engine().connect() as db:
        return [
            tuple(item)
            for item in db.execute(
                select(_images.c.media_type, _images.c.content)
                .where(_images.c.run_id == run_id)
                .order_by(_images.c.position)
            )
        ]


def read_image(run_id: str, owner: str, position: int) -> tuple[str, bytes]:
    with engine().connect() as db:
        _row(db, run_id, owner=owner)
        item = db.execute(
            select(_images.c.media_type, _images.c.content).where(
                _images.c.run_id == run_id, _images.c.position == position
            )
        ).one_or_none()
        if item is None:
            raise RunNotFound("Image not found.")
        return item.media_type, item.content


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
        elif command.decision == "revise" and pending["ai_edits_remaining"] == 0:
            raise RunConflict("AI Brief revision limit reached.")
        _write(db, run_id, pending={**pending, "accepted": True})
        client().send_in_transaction(
            db,
            run_id,
            {"kind": kind, **command.model_dump(mode="json")},
            topic=human_topic(row["generation"]),
            idempotency_key=f"human:{command.version}",
        )


def cancel(run_id: str, owner: str) -> None:
    with engine().begin() as db:
        row = _row(db, run_id, owner=owner, lock=True)
        if row["phase"] in TERMINAL or row["cancel_requested"]:
            return
        _write(db, run_id, cancel_requested=True)
        generation = row["generation"]
        client().send_in_transaction(
            db,
            run_id,
            {"kind": "cancel"},
            topic=human_topic(generation),
            idempotency_key=f"cancel:{generation}",
        )
        events.append(db, run_id, generation, "cancel_requested")


def begin_run(db, run_id: str) -> dict:
    row = _active(db, run_id)
    _write(
        db,
        run_id,
        phase="planning",
        started_at=func.coalesce(_runs.c.started_at, func.clock_timestamp()),
    )
    events.append(db, run_id, row["generation"], "run_started")
    return {
        key: row[key]
        for key in ("configuration", "request", "case_version", "question")
    }


def set_phase(db, run_id: str, phase: str, event: str | None = None, **values) -> None:
    row = _active(db, run_id)
    _write(db, run_id, phase=phase, pending=None, **values)
    if event:
        events.append(db, run_id, row["generation"], event)


def store_image_context(db, run_id: str, image_context: str) -> None:
    set_phase(
        db,
        run_id,
        "planning",
        "image_understanding_completed",
        image_context=image_context,
    )


def plan_completed(db, run_id: str, action: str) -> None:
    row = _active(db, run_id)
    events.append(db, run_id, row["generation"], "plan_completed", action=action)


def store_brief(db, run_id: str, brief: dict) -> None:
    set_phase(db, run_id, "research", "research_started", brief=brief)


def store_research(db, run_id: str, research: dict) -> None:
    set_phase(db, run_id, "report", "report_started", research=research)


def open_interaction(
    db,
    run_id: str,
    kind: str,
    values: dict,
    seconds: int,
    prior: dict | None = None,
) -> dict:
    row = _active(db, run_id)
    generation = row["generation"]
    deadline = (
        prior["expires_at"]
        if prior and prior["generation"] == generation
        else db.scalar(select(func.clock_timestamp())).timestamp() + seconds
    )
    version = row["interaction_version"] + 1
    pending = {
        "kind": kind,
        "version": version,
        "generation": generation,
        "expires_at": deadline,
        "accepted": False,
        **values,
    }
    _write(
        db,
        run_id,
        phase=f"awaiting_{kind}",
        pending=pending,
        interaction_version=version,
    )
    if pending.get("updated_by"):
        events.append(
            db,
            run_id,
            generation,
            "brief_updated",
            version=version,
            method=pending["updated_by"],
        )
    events.append(
        db, run_id, generation, f"awaiting_{kind}", version=version, expires_at=deadline
    )
    return {"version": version, "generation": generation, "expires_at": deadline}


def finish(
    db, run_id: str, phase: str, report: dict | None = None, error: dict | None = None
) -> str:
    row = _row(db, run_id, lock=True)
    _require_current_generation(row)
    if row["phase"] in TERMINAL:
        return row["phase"]
    if row["cancel_requested"]:
        phase, report, error = "cancelled", None, None
    generation = row["generation"]
    _mark_unconfirmed(db, run_id)
    _write(
        db,
        run_id,
        phase=phase,
        pending=None,
        report=report,
        error=error,
        stopped_phase=row["phase"],
        finished_at=func.clock_timestamp(),
    )
    if phase == "completed":
        events.append(db, run_id, generation, "report_completed")
    events.append(db, run_id, generation, "run_terminal", status=phase, error=error)
    return phase


def check_active(run_id: str) -> None:
    with engine().begin() as db:
        _active(db, run_id)


def _mark_unconfirmed(db, run_id: str) -> None:
    for table, state in (
        (_calls, "admitted"),
        (_tools, "admitted"),
        (_agents, "running"),
    ):
        result = db.execute(
            update(table)
            .where(table.c.run_id == run_id, table.c.status == state)
            .values(status="unconfirmed", finished_at=func.clock_timestamp())
            .returning(
                *(
                    (_tools.c.id, _tools.c.name, _tools.c.generation)
                    if table is _tools
                    else (table.c.id,)
                )
            )
        )
        if table is _tools:
            for receipt, name, admitted_generation in result:
                events.append(
                    db,
                    run_id,
                    admitted_generation,
                    "tool_finished",
                    call_id=receipt,
                    tool=name,
                    status="unconfirmed",
                )


def begin_attempt(run_id: str) -> int:
    """Close receipts left in flight by the prior execution under native recovery."""
    with engine().begin() as db:
        row = _row(db, run_id, lock=True)
        if row["retry_key"]:
            return activate_retry(db, row)
        _mark_unconfirmed(db, run_id)
        return row["generation"]


def activate_retry(db, row) -> int:
    """Apply the pending business reset once the native execution is enqueued or owned."""
    run_id, key = row["id"], row["retry_key"]
    intent = (
        db.execute(
            select(_retries).where(_retries.c.run_id == run_id, _retries.c.key == key)
        )
        .mappings()
        .one()
    )
    generation = row["generation"] + 1
    keep = intent["keep"]
    _mark_unconfirmed(db, run_id)
    _write(
        db,
        run_id,
        generation=generation,
        retry_key=None,
        phase=keep["phase"],
        cancel_requested=False,
        error=None,
        stopped_phase=None,
        pending=None,
        finished_at=None,
        report=None,
        image_context=row["image_context"] if keep["image_context"] else None,
        brief=row["brief"] if keep["brief"] else None,
        research=row["research"] if keep["research"] else None,
    )
    db.execute(
        update(_retries)
        .where(_retries.c.run_id == run_id, _retries.c.key == key)
        .values(activated=True)
    )
    events.append(db, run_id, generation, "retry_started", phase=keep["phase"])
    return generation


def _check_call_limit(
    db, table, run_id: str, resource: str, limit: int | None, *where
) -> None:
    if (
        limit is not None
        and db.scalar(
            select(func.count())
            .select_from(table)
            .where(table.c.run_id == run_id, *where)
        )
        >= limit
    ):
        raise CallLimitReached(resource)


def admit_model(
    run_id: str, component: str, limit: int | None, invocation_id: str | None = None
) -> str:
    call_id = str(uuid4())
    with engine().begin() as db:
        row = _active(db, run_id)
        _check_call_limit(
            db,
            _calls,
            run_id,
            "model_calls",
            row["configuration"].get("max_model_calls"),
        )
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
                id=call_id,
                run_id=run_id,
                component=component,
                invocation_id=invocation_id,
                status="admitted",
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
                _calls.c.status.in_(("admitted", "unconfirmed")),
            )
            .values(status=status, usage=usage, finished_at=func.clock_timestamp())
        )


def admit_tool(
    run_id: str, invocation_id: str, sdk_call_id: str, name: str, search: bool
) -> str:
    call_id = str(uuid4())
    with engine().begin() as db:
        row = _active(db, run_id)
        config = row["configuration"]
        _check_call_limit(
            db, _tools, run_id, "tool_calls", config.get("max_tool_calls")
        )
        if search:
            _check_call_limit(
                db,
                _tools,
                run_id,
                "search_calls",
                config.get("max_search_calls"),
                _tools.c.search.is_(True),
            )
        db.execute(
            insert(_tools).values(
                id=call_id,
                run_id=run_id,
                invocation_id=invocation_id,
                sdk_call_id=sdk_call_id,
                name=name,
                search=search,
                status="admitted",
                generation=row["generation"],
            )
        )
        events.append(
            db,
            run_id,
            row["generation"],
            "tool_started",
            call_id=call_id,
            invocation_id=invocation_id,
            tool=name,
            search=search,
        )
    return call_id


def settle_tool(run_id: str, call_id: str, status: str) -> None:
    with engine().begin() as db:
        _row(db, run_id, lock=True)
        receipt = db.execute(
            update(_tools)
            .where(
                _tools.c.run_id == run_id,
                _tools.c.id == call_id,
                _tools.c.status.in_(("admitted", "unconfirmed")),
                _tools.c.status != status,
            )
            .values(status=status, finished_at=func.clock_timestamp())
            .returning(_tools.c.name, _tools.c.generation)
        ).one_or_none()
        if receipt:
            events.append(
                db,
                run_id,
                receipt.generation,
                "tool_finished",
                call_id=call_id,
                tool=receipt.name,
                status=status,
            )


def start_agent(run_id: str, invocation_id: str, role: str, sdk_call_id: str) -> None:
    with engine().begin() as db:
        row = _row(db, run_id, lock=True)
        _require_current_generation(row)
        generation = row["generation"]
        inserted = db.scalar(
            pg_insert(_agents)
            .values(
                id=invocation_id,
                run_id=run_id,
                role=role,
                sdk_call_id=sdk_call_id,
                status="running",
                generation=generation,
            )
            .on_conflict_do_nothing()
            .returning(_agents.c.id)
        )
        if inserted and role != "manager":
            events.append(
                db,
                run_id,
                generation,
                "specialist_started",
                invocation_id=invocation_id,
                role=role,
            )


def finish_agent(
    run_id: str,
    invocation_id: str,
    status: str,
    result: str | None,
    refs: list[str],
    tools: list[dict],
) -> None:
    with engine().begin() as db:
        _row(db, run_id, lock=True)
        invocation = db.execute(
            update(_agents)
            .where(
                _agents.c.run_id == run_id,
                _agents.c.id == invocation_id,
                _agents.c.status == "running",
            )
            .values(
                status=status,
                result=result,
                evidence_ids=refs,
                tools=tools,
                finished_at=func.clock_timestamp(),
            )
            .returning(_agents.c.role, _agents.c.generation)
        ).one_or_none()
        if invocation and invocation.role != "manager":
            events.append(
                db,
                run_id,
                invocation.generation,
                "specialist_finished",
                invocation_id=invocation_id,
                role=invocation.role,
                status=status,
                evidence_ids=refs,
            )


def agent_result(run_id: str, invocation_id: str) -> dict:
    with engine().connect() as db:
        item = (
            db.execute(
                select(_agents).where(
                    _agents.c.run_id == run_id,
                    _agents.c.id == invocation_id,
                    _agents.c.status == "completed",
                )
            )
            .mappings()
            .one_or_none()
        )
        if item is None:
            raise RunNotFound("Research result not found.")
        return dict(item)


def _tool_usage(db, run_id: str) -> dict:
    receipts = [
        dict(row)
        for row in db.execute(
            select(_tools)
            .where(_tools.c.run_id == run_id)
            .order_by(_tools.c.started_at, _tools.c.id)
        ).mappings()
    ]
    return {
        "tool_calls": len(receipts),
        "search_calls": sum(row["search"] for row in receipts),
        "tools_in_flight": sum(row["status"] == "admitted" for row in receipts),
        "tools_unconfirmed": sum(row["status"] == "unconfirmed" for row in receipts),
        "tool_receipts": receipts,
    }


def _usage(db, run_id: str) -> dict:
    receipts = []
    for row in db.execute(
        select(_calls)
        .where(_calls.c.run_id == run_id)
        .order_by(_calls.c.started_at, _calls.c.id)
    ).mappings():
        receipts.append(
            {
                "id": row["id"],
                "component": row["component"],
                "invocation_id": row["invocation_id"],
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
        "models_in_flight": sum(r["status"] == "admitted" for r in receipts),
        "models_unconfirmed": sum(
            r["status"] == "unconfirmed"
            or (r["status"] == "returned" and r.get("total_tokens") is None)
            for r in receipts
        ),
        "complete": complete,
        **totals,
        "receipts": receipts,
        **_tool_usage(db, run_id),
    }


def read(run_id: str, owner: str) -> dict:
    with engine().connect() as db:
        record = dict(_row(db, run_id, owner=owner))
        usage = _usage(db, run_id)
        agent_calls = [
            dict(row)
            for row in db.execute(
                select(_agents)
                .where(_agents.c.run_id == run_id)
                .order_by(_agents.c.started_at, _agents.c.id)
            ).mappings()
        ]
        if record["research"] and "evidence_ids" in record["research"]:
            record["research"]["evidence"] = [
                item.model_dump(mode="json")
                for item in evidence.read_records(
                    db, run_id, record["research"]["evidence_ids"]
                )
            ]
    native = client().retrieve_workflow(run_id).get_status().status
    phase = record["phase"]
    started: datetime | None = record["started_at"]
    finished: datetime | None = record["finished_at"]
    status = project_status(record, native)
    record.pop("request_key")
    record.pop("retry_key")
    return {
        **record,
        "status": status,
        "phase": phase,
        "native_status": native,
        "usage": usage,
        "agent_calls": agent_calls,
        "duration_ms": round((finished - started).total_seconds() * 1000)
        if started and finished
        else None,
    }


def project_status(row, native: str) -> str:
    phase = row["phase"]
    if row["retry_key"]:
        return "retry_pending"
    if phase in TERMINAL:
        return phase
    abnormal = {
        "ERROR": "failed",
        "CANCELLED": "cancelled",
        "MAX_RECOVERY_ATTEMPTS_EXCEEDED": "interrupted",
    }
    if native in abnormal:
        return abnormal[native]
    if row["cancel_requested"]:
        return "cancel_requested"
    return "queued" if native in {"ENQUEUED", "DELAYED"} else phase


def check_owner(run_id: str, owner: str) -> None:
    with engine().connect() as db:
        _row(db, run_id, owner=owner)


def event_page(run_id: str, owner: str, cursor: int) -> tuple[list[dict], dict]:
    with engine().connect() as db:
        row = _row(db, run_id, owner=owner)
        native = ""
        if row["phase"] not in TERMINAL and not row["retry_key"]:
            native = client().retrieve_workflow(run_id).get_status().status
            if native in NATIVE_TERMINAL:
                row = _row(db, run_id, owner=owner)
        # A terminal Run update and its event commit together. Read events after the state snapshot.
        results = events.after(db, run_id, cursor)
    status = project_status(row, native)
    return results, {
        "status": status,
        "generation": row["generation"],
        "native_only": status in TERMINAL and row["phase"] not in TERMINAL,
    }
