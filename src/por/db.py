"""The shared PostgreSQL engine and application schema helpers."""

import os
from functools import lru_cache

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    Uuid,
    create_engine,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from por.config import ConfigurationError


def database_url() -> str:
    value = os.environ.get("POR_DATABASE_URL", "").strip()
    if not value.startswith("postgresql+psycopg://"):
        raise ConfigurationError("Set POR_DATABASE_URL to a postgresql+psycopg URL.")
    return value


@lru_cache(maxsize=4)
def _engine(url: str):
    return create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})


def engine():
    return _engine(database_url())


def prepare_app_schema(session) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('por-v2-schema-init'))")
    )
    session.execute(text("CREATE SCHEMA IF NOT EXISTS por_app"))


metadata = MetaData(schema="por_app")
sessions = Table(
    "growth_sessions",
    metadata,
    Column("session_id", String, primary_key=True),
    Column("user_id", String, nullable=False, index=True),
    Column("created_at", DateTime(timezone=True), server_default=func.now()),
    Column("summary", String, nullable=False, server_default=""),
    Column("boundary", Integer, nullable=False, server_default="0"),
    Column("last_route", String),
)
runs = Table(
    "growth_runs",
    metadata,
    Column("run_id", Uuid(as_uuid=False), primary_key=True),
    Column(
        "session_id",
        ForeignKey(sessions.c.session_id, ondelete="CASCADE"),
        nullable=False,
    ),
    Column("request_id", String, nullable=False),
    Column("status", String, nullable=False),
    Column("route", String),
    Column("agent", String),
    Column("usage", JSONB),
    Column("elapsed_ms", Integer),
    Column("created_at", DateTime(timezone=True), server_default=func.now()),
    UniqueConstraint("session_id", "request_id"),
)
