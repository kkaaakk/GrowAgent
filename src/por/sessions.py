"""Owner-scoped chat sessions. SDK messages and Run success share one transaction."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from time import perf_counter
from uuid import uuid4

from agents.extensions.memory import SQLAlchemySession
from anyio import CancelScope
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from por import db
from por.db import metadata, runs, sessions
from por.harness import RunMemory


def sdk_session(bind, sid, *, create=False):
    # In 0.24.0 SQLAlchemySession passes the bind to async_sessionmaker.
    # An AsyncConnection with an outer transaction keeps incremental SDK saves atomic.
    return SQLAlchemySession(
        sid,
        engine=bind,
        create_tables=create,
        ensure_ascii=False,
        sessions_table="grow_sdk_sessions",
        messages_table="grow_sdk_messages",
    )


def visible_history(items):
    """Only the last assistant message of each committed user turn is public."""
    messages = []
    for item in items:
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = item["content"]
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content)
        if role == "assistant" and messages and messages[-1]["role"] == role:
            messages.pop()
        messages.append(dict(role=role, content=content))
    return messages


@dataclass
class Turn:
    conn: AsyncConnection
    memory: RunMemory
    session: SQLAlchemySession
    summary: str
    boundary: int
    last_route: str | None
    route: str | None = None
    agent: str | None = None
    started: float = field(default_factory=perf_counter)
    usage: dict = field(default_factory=dict)
    committed: bool = False

    async def save(self, status):
        if not self.usage:
            self.usage = await self.memory.budget.finish()
        values = dict(
            status=status,
            route=self.route,
            agent=self.agent,
            usage=self.usage,
            elapsed_ms=round((perf_counter() - self.started) * 1000),
        )
        await self.conn.execute(
            runs.update()
            .where(runs.c.run_id == self.memory.run_id, runs.c.status == "running")
            .values(**values)
        )
        if status == "completed":
            await self.conn.execute(
                sessions.update()
                .where(sessions.c.session_id == self.memory.session_id)
                .values(
                    summary=self.summary, boundary=self.boundary, last_route=self.route
                )
            )
        await self.conn.commit()
        self.committed = True
        return dict(
            run_id=self.memory.run_id, session_id=self.memory.session_id, **values
        )


class Store:
    def __init__(self):
        url = make_url(db.database_url()).set(drivername="postgresql+asyncpg")
        # A dedicated physical connection owns the advisory lock across commits.
        # NullPool closes it (and releases the lock) even on a failed or cancelled Run.
        self.engine = create_async_engine(url, poolclass=NullPool)
        self.lock = asyncio.Lock()
        self.ready = False

    async def prepare(self):
        async with self.lock:
            if not self.ready:
                async with self.engine.begin() as c:
                    await c.run_sync(db.prepare_app_schema)
                    await c.run_sync(metadata.create_all)
                    await sdk_session(self.engine, "init", create=True).get_items()
                self.ready = True

    async def create(self, user):
        sid = str(uuid4())
        async with self.engine.begin() as c:
            await c.execute(sessions.insert().values(session_id=sid, user_id=user))
        return {"session_id": sid}

    async def list_sessions(self, user):
        async with self.engine.connect() as c:
            result = await c.execute(
                select(sessions.c.session_id, sessions.c.created_at)
                .where(sessions.c.user_id == user)
                .order_by(sessions.c.created_at.desc())
            )
            return result.mappings().all()

    async def get_run(self, user, rid):
        async with self.engine.connect() as c:
            row = (
                (
                    await c.execute(
                        select(runs)
                        .join(sessions)
                        .where(runs.c.run_id == rid, sessions.c.user_id == user)
                    )
                )
                .mappings()
                .first()
            )
            if not row:
                raise HTTPException(404, "Run not found")
            return row

    async def owned(self, c, user, sid, *, lock=False):
        locked = True
        if lock:
            locked = await c.scalar(
                text("SELECT pg_try_advisory_lock(hashtextextended(:sid, 0))"),
                {"sid": sid},
            )
        row = (
            (
                await c.execute(
                    select(sessions).where(
                        sessions.c.session_id == sid, sessions.c.user_id == user
                    )
                )
            )
            .mappings()
            .first()
        )
        if not row:
            raise HTTPException(404, "Session not found")
        if not locked:
            raise HTTPException(409, "Session busy")
        return row

    async def history(self, user, sid):
        async with self.engine.begin() as c:
            await self.owned(c, user, sid)
            return visible_history(await sdk_session(c, sid).get_items())

    async def delete(self, user, sid):
        async with self.engine.begin() as c:
            await self.owned(c, user, sid, lock=True)
            await sdk_session(c, sid).clear_session()
            await c.execute(sessions.delete().where(sessions.c.session_id == sid))

    @asynccontextmanager
    async def claim(self, user, sid, request_id, settings):
        async with self.engine.connect() as c:
            row = await self.owned(c, user, sid, lock=True)
            rid = str(uuid4())
            # Publish the idempotency key before execution, independently of message rollback.
            inserted = await c.scalar(
                insert(runs)
                .values(
                    run_id=rid,
                    session_id=sid,
                    request_id=request_id,
                    status="running",
                )
                .on_conflict_do_nothing()
                .returning(runs.c.run_id)
            )
            if not inserted:
                existing = await c.scalar(
                    select(runs.c.run_id).where(
                        runs.c.session_id == sid, runs.c.request_id == request_id
                    )
                )
                raise HTTPException(409, {"duplicate_run_id": existing})
            await c.commit()
            await c.begin()
            turn = Turn(
                c,
                RunMemory(rid, settings, user, sid),
                sdk_session(c, sid),
                row["summary"],
                row["boundary"],
                row["last_route"],
            )
            status = "cancelled"
            try:
                yield turn
            except Exception:
                status = "failed"
                raise
            finally:
                if not turn.committed:
                    with CancelScope(shield=True):
                        await c.rollback()
                        await turn.save(status)
