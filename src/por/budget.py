"""Model and tool call receipts with per-Run admission and settlement.

Admission counts existing receipts and inserts inside one transaction. It is not a
concurrency-safe reservation: two callers can both pass the count check. Round two
moves admission to a shared per-Run budget guarded by an asyncio.Lock and keeps this
module for durable records and usage summaries.
"""

from uuid import uuid4

from agents.exceptions import AgentsException
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    MetaData,
    String,
    Table,
    Uuid,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB

from por import db

_metadata = MetaData(schema="por_app")
_calls = Table(
    "model_calls",
    _metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("run_id", Uuid(as_uuid=False), nullable=False, index=True),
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
    Column("run_id", Uuid(as_uuid=False), nullable=False, index=True),
    Column("invocation_id", Uuid(as_uuid=False), nullable=False),
    Column("sdk_call_id", String, nullable=False),
    Column("name", String, nullable=False),
    Column("search", Boolean, nullable=False),
    Column("status", String, nullable=False),
    Column(
        "started_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    Column("finished_at", DateTime(timezone=True)),
)


class RunCancelled(AgentsException):
    """The invocation is closing and admits no further provider calls."""


class TokenLimitReached(AgentsException):
    """Settled Usage reached the configured threshold."""


class CallLimitReached(AgentsException):
    """The specified physical call allowance is exhausted."""


def prepare(session) -> None:
    _metadata.create_all(session)


def _count(session, table, run_id: str, *where) -> int:
    return session.scalar(
        select(func.count()).select_from(table).where(table.c.run_id == run_id, *where)
    )


def _admit(session, table, run_id: str, limit: int | None, label: str, **values) -> str:
    if limit is not None and _count(session, table, run_id) >= limit:
        raise CallLimitReached(label)
    call_id = str(uuid4())
    session.execute(insert(table).values(id=call_id, run_id=run_id, **values))
    return call_id


def admit_model(
    run_id: str,
    component: str,
    max_calls: int | None,
    token_limit: int | None,
    invocation_id: str | None = None,
) -> str:
    with db.engine().begin() as session:
        if token_limit is not None:
            settled = session.scalar(
                select(
                    func.coalesce(
                        func.sum(_calls.c.usage["total_tokens"].as_integer()), 0
                    )
                ).where(_calls.c.run_id == run_id)
            )
            if settled >= token_limit:
                raise TokenLimitReached(
                    "Settled tokens reached the configured threshold."
                )
        return _admit(
            session,
            _calls,
            run_id,
            max_calls,
            "model_calls",
            component=component,
            invocation_id=invocation_id,
            status="admitted",
        )


def settle_model(run_id: str, call_id: str, status: str, usage: dict | None) -> None:
    with db.engine().begin() as session:
        session.execute(
            update(_calls)
            .where(
                _calls.c.id == call_id,
                _calls.c.run_id == run_id,
                _calls.c.status.in_(("admitted", "unconfirmed")),
            )
            .values(status=status, usage=usage, finished_at=func.clock_timestamp())
        )


def admit_tool(
    run_id: str,
    invocation_id: str,
    sdk_call_id: str,
    name: str,
    search: bool,
    max_calls: int | None,
    max_search_calls: int | None,
) -> str:
    with db.engine().begin() as session:
        if search and max_search_calls is not None:
            if (
                _count(session, _tools, run_id, _tools.c.search.is_(True))
                >= max_search_calls
            ):
                raise CallLimitReached("search_calls")
        return _admit(
            session,
            _tools,
            run_id,
            max_calls,
            "tool_calls",
            invocation_id=invocation_id,
            sdk_call_id=sdk_call_id,
            name=name,
            search=search,
            status="admitted",
        )


def settle_tool(run_id: str, call_id: str, status: str) -> None:
    with db.engine().begin() as session:
        session.execute(
            update(_tools)
            .where(
                _tools.c.id == call_id,
                _tools.c.run_id == run_id,
                _tools.c.status.in_(("admitted", "unconfirmed")),
                _tools.c.status != status,
            )
            .values(status=status, finished_at=func.clock_timestamp())
        )


def usage(run_id: str) -> dict:
    """Summarize recorded model Usage and tool receipts for one Run."""
    with db.engine().connect() as session:
        calls = [
            dict(row)
            for row in session.execute(
                select(_calls)
                .where(_calls.c.run_id == run_id)
                .order_by(_calls.c.started_at, _calls.c.id)
            ).mappings()
        ]
        tool_calls = session.scalar(
            select(func.count()).select_from(_tools).where(_tools.c.run_id == run_id)
        )
    totals = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        values = [
            row["usage"][key]
            for row in calls
            if row["usage"] and row["usage"].get(key) is not None
        ]
        totals[key] = sum(values) if values else None
    return {
        "model_calls": len(calls),
        "models_in_flight": sum(row["status"] == "admitted" for row in calls),
        "tool_calls": tool_calls,
        **totals,
        "receipts": [
            {
                "id": row["id"],
                "component": row["component"],
                "invocation_id": row["invocation_id"],
                "status": row["status"],
                **(row["usage"] or {}),
            }
            for row in calls
        ],
    }
