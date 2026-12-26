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

from por.config import ConfigurationError, positive_env


def database_url() -> str:
    value = os.environ.get("POR_DATABASE_URL", "").strip()
    if not value.startswith("postgresql+psycopg://"):
        raise ConfigurationError("Set POR_DATABASE_URL to a postgresql+psycopg URL.")
    return value


@lru_cache(maxsize=4)
def _engine(url: str):
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=positive_env("POR_DB_POOL_SIZE", 5),
        max_overflow=positive_env("POR_DB_MAX_OVERFLOW", 10),
        hide_parameters=True,
        connect_args={"connect_timeout": 5},
    )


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
    Column("title", String(200), nullable=False, server_default=""),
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
    Column("citations", JSONB),
    Column("trace", JSONB),
    Column("attachments", JSONB),
    Column("created_at", DateTime(timezone=True), server_default=func.now()),
    UniqueConstraint("session_id", "request_id"),
)
messages = Table(
    "growth_messages",
    metadata,
    Column("message_id", String, primary_key=True),
    Column(
        "session_id",
        ForeignKey(sessions.c.session_id, ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "run_id",
        ForeignKey(runs.c.run_id, ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("role", String, nullable=False),
    Column("visible_index", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now()),
    UniqueConstraint("session_id", "visible_index"),
)
wiki_changes = Table(
    "growth_wiki_changes",
    metadata,
    Column(
        "run_id",
        Uuid(as_uuid=False),
        ForeignKey(runs.c.run_id, ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("path", String(500), primary_key=True),
    Column("title", String(300), nullable=False, server_default=""),
    Column("action", String(16), nullable=False),
    Column("version", String(64)),
    Column("updated_at", DateTime(timezone=True), server_default=func.now()),
    Column("created_at", DateTime(timezone=True), server_default=func.now()),
)


def ensure_columns(session) -> None:
    """Idempotent column additions for databases created before this phase.

    SQLAlchemy ``create_all`` creates missing tables but never alters existing
    ones, so every new column on a pre-existing table is listed here.
    """
    statements = (
        "ALTER TABLE por_app.growth_sessions "
        "ADD COLUMN IF NOT EXISTS title VARCHAR(200) NOT NULL DEFAULT ''",
        "ALTER TABLE por_app.growth_runs "
        "ADD COLUMN IF NOT EXISTS citations JSONB",
        "ALTER TABLE por_app.growth_runs "
        "ADD COLUMN IF NOT EXISTS trace JSONB",
        "ALTER TABLE por_app.growth_runs "
        "ADD COLUMN IF NOT EXISTS attachments JSONB",
    )
    for statement in statements:
        session.execute(text(statement))
