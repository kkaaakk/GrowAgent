"""Durable Run events and the SSE wire format."""

import json

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Uuid,
    func,
    insert,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB

_metadata = MetaData(schema="por_app")
_events = Table(
    "run_events",
    _metadata,
    Column("id", BigInteger, primary_key=True),
    Column("run_id", Uuid(as_uuid=False), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("event", String, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    Index("ix_run_events_cursor", "run_id", "id"),
)


def prepare(db) -> None:
    _metadata.create_all(db)


def append(db, run_id: str, generation: int, event: str, **payload) -> None:
    """Append on the transaction already holding the Run row lock."""
    db.execute(
        insert(_events).values(
            run_id=run_id, generation=generation, event=event, payload=payload
        )
    )


def after(db, run_id: str, cursor: int) -> list[dict]:
    return [
        dict(row)
        for row in db.execute(
            select(_events)
            .where(_events.c.run_id == run_id, _events.c.id > cursor)
            .order_by(_events.c.id)
            .limit(100)
        ).mappings()
    ]


def frame(event: str, generation: int, payload: dict, cursor: int | None = None) -> str:
    identifier = f"id: {cursor}\n" if cursor is not None else ""
    data = json.dumps({"generation": generation, **payload}, ensure_ascii=False)
    return f"{identifier}event: {event}\ndata: {data}\n\n"
