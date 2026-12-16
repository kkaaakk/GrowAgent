"""The shared PostgreSQL engine and application schema helpers."""

import os
from functools import lru_cache

from sqlalchemy import create_engine, text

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
    session.execute(text("SELECT pg_advisory_xact_lock(hashtext('por-v2-schema-init'))"))
    session.execute(text("CREATE SCHEMA IF NOT EXISTS por_app"))
