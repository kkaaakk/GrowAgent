"""Owner-scoped chat sessions. SDK messages and Run success share one transaction."""

import asyncio
import hashlib
import logging
import re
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

from por import db, observability
from por.data_platform import evidence
from por.db import messages, metadata, runs, sessions, wiki_changes
from por.harness import RunMemory, wiki_change_statement

log = logging.getLogger(__name__)
_WHITESPACE = re.compile(r"\s+")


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


def derive_title(message: str, limit: int = 24) -> str:
    """Derive a concise session title from the first user message."""
    text_value = _WHITESPACE.sub(" ", (message or "").strip())
    if not text_value:
        return ""
    if len(text_value) <= limit:
        return text_value
    return text_value[:limit].rstrip() + "…"


def visible_history(items):
    """Only the last assistant message of each committed user turn is public."""
    messages_out = []
    for item in items:
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = item["content"]
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content)
        if role == "assistant" and messages_out and messages_out[-1]["role"] == role:
            messages_out.pop()
        messages_out.append(dict(role=role, content=content))
    return messages_out


def _legacy_id(session_id: str, index: int, role: str, content: str) -> str:
    digest = hashlib.sha256(
        f"{session_id}\0{index}\0{role}\0{content}".encode()
    ).hexdigest()
    return f"legacy-{digest[:20]}"


def _evidence_for_run(run_id: str):
    with db.engine().connect() as session:
        return evidence.records_for_run(session, run_id)


@dataclass
class Turn:
    conn: AsyncConnection
    memory: RunMemory
    session: SQLAlchemySession
    summary: str
    boundary: int
    last_route: str | None
    title: str = ""
    route: str | None = None
    agent: str | None = None
    user_message: str = ""
    citations: dict | None = None
    started: float = field(default_factory=perf_counter)
    usage: dict = field(default_factory=dict)
    committed: bool = False

    async def save(self, status):
        if not self.usage:
            self.usage = await self.memory.budget.finish()
        run = self.memory
        pending_wiki = run.pending_wiki_changes()
        if pending_wiki:
            observability.record_wiki_backfill(run, len(pending_wiki))
            try:
                await self.conn.execute(wiki_change_statement(run.run_id, pending_wiki))
            except BaseException:
                observability.record_wiki_persist_failure(run, len(pending_wiki))
                raise
        values = dict(
            status=status,
            route=self.route,
            agent=self.agent,
            usage=self.usage,
            elapsed_ms=round((perf_counter() - self.started) * 1000),
            trace=run.trace or None,
            attachments=run.attachments or None,
        )
        if self.citations is not None:
            values["citations"] = self.citations
        await self.conn.execute(
            runs.update()
            .where(runs.c.run_id == run.run_id, runs.c.status == "running")
            .values(**values)
        )
        if status == "completed":
            session_values = dict(
                summary=self.summary, boundary=self.boundary, last_route=self.route
            )
            if not self.title:
                self.title = derive_title(self.user_message)
                if not self.title:
                    visible = visible_history(await self.session.get_items())
                    first_user = next(
                        (m["content"] for m in visible if m["role"] == "user"), ""
                    )
                    self.title = derive_title(first_user)
            if self.title:
                session_values["title"] = self.title
            await self.conn.execute(
                sessions.update()
                .where(sessions.c.session_id == run.session_id)
                .values(**session_values)
            )
            await self._record_messages()
        await self.conn.commit()
        if pending_wiki:
            # Only acknowledge persistence after the transaction actually commits;
            # a failed/rolled-back commit must leave records pending for retry.
            run.mark_wiki_changes_persisted(pending_wiki)
        self.committed = True
        return dict(
            run_id=run.run_id,
            session_id=run.session_id,
            title=self.title,
            **values,
        )

    async def _record_messages(self) -> None:
        """Bind the committed user/assistant pair to this Run in one transaction."""
        visible = visible_history(await self.session.get_items())
        if len(visible) < 2:
            return
        rows = []
        for index in (len(visible) - 2, len(visible) - 1):
            rows.append(
                {
                    "message_id": str(uuid4()),
                    "session_id": self.memory.session_id,
                    "run_id": self.memory.run_id,
                    "role": visible[index]["role"],
                    "visible_index": index,
                }
            )
        await self.conn.execute(
            insert(messages).values(rows).on_conflict_do_nothing()
        )


class Store:
    def __init__(self):
        url = make_url(db.database_url()).set(drivername="postgresql+asyncpg")
        # A dedicated physical connection owns the advisory lock across commits.
        # NullPool closes it (and releases the lock) even on a failed or cancelled Run.
        self.engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
        self.lock = asyncio.Lock()
        self.ready = False

    async def prepare(self):
        async with self.lock:
            if not self.ready:
                async with self.engine.begin() as c:
                    await c.run_sync(db.prepare_app_schema)
                    await c.run_sync(metadata.create_all)
                    await c.run_sync(db.ensure_columns)
                    await sdk_session(self.engine, "init", create=True).get_items()
                self.ready = True

    async def create(self, user):
        sid = str(uuid4())
        async with self.engine.begin() as c:
            await c.execute(sessions.insert().values(session_id=sid, user_id=user))
        return {"session_id": sid, "title": ""}

    async def _backfill_title(self, c: AsyncConnection, sid: str) -> str:
        try:
            items = await sdk_session(c, sid).get_items()
            first_user = next(
                (
                    item["content"]
                    for item in visible_history(items)
                    if item["role"] == "user"
                ),
                "",
            )
        except Exception as exc:
            log.warning("Title backfill failed session=%s error=%s", sid, type(exc).__name__)
            return ""
        title = derive_title(first_user)
        if title:
            await c.execute(
                sessions.update().where(sessions.c.session_id == sid).values(title=title)
            )
        return title

    async def list_sessions(self, user):
        async with self.engine.begin() as c:
            rows = (
                (
                    await c.execute(
                        select(
                            sessions.c.session_id,
                            sessions.c.title,
                            sessions.c.created_at,
                        )
                        .where(sessions.c.user_id == user)
                        .order_by(sessions.c.created_at.desc())
                    )
                )
                .mappings()
                .all()
            )
            result = []
            for row in rows:
                item = dict(row)
                if not item["title"]:
                    item["title"] = await self._backfill_title(c, item["session_id"])
                result.append(item)
            return result

    async def rename_session(self, user, sid, title):
        async with self.engine.begin() as c:
            row = (
                await c.execute(
                    sessions.update()
                    .where(
                        sessions.c.session_id == sid, sessions.c.user_id == user
                    )
                    .values(title=title)
                    .returning(
                        sessions.c.session_id,
                        sessions.c.title,
                        sessions.c.created_at,
                    )
                )
            ).mappings().first()
            if not row:
                raise HTTPException(404, "Session not found")
            return dict(row)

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
            row = await self.owned(c, user, sid)
            visible = visible_history(await sdk_session(c, sid).get_items())
            stored = (
                (
                    await c.execute(
                        select(messages)
                        .where(messages.c.session_id == sid)
                        .order_by(messages.c.visible_index)
                    )
                )
                .mappings()
                .all()
            )
            binding = {item["visible_index"]: item for item in stored}
            result = []
            for index, item in enumerate(visible):
                linked = binding.get(index)
                entry = {
                    "id": linked["message_id"]
                    if linked
                    else _legacy_id(sid, index, item["role"], item["content"]),
                    "role": item["role"],
                    "content": item["content"],
                }
                if linked:
                    entry["run_id"] = linked["run_id"]
                result.append(entry)
            if not row["title"] and result:
                first_user = next(
                    (m["content"] for m in result if m["role"] == "user"), ""
                )
                title = derive_title(first_user)
                if title:
                    await c.execute(
                        sessions.update()
                        .where(sessions.c.session_id == sid)
                        .values(title=title)
                    )
            return result

    async def delete(self, user, sid):
        async with self.engine.begin() as c:
            await self.owned(c, user, sid, lock=True)
            await sdk_session(c, sid).clear_session()
            await c.execute(sessions.delete().where(sessions.c.session_id == sid))

    async def _owned_run(self, c, user, rid):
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

    async def get_run(self, user, rid):
        async with self.engine.connect() as c:
            return await self._owned_run(c, user, rid)

    async def run_detail(self, user, rid):
        async with self.engine.connect() as c:
            row = dict(await self._owned_run(c, user, rid))
            changes = (
                (
                    await c.execute(
                        select(wiki_changes)
                        .where(wiki_changes.c.run_id == rid)
                        .order_by(wiki_changes.c.created_at)
                    )
                )
                .mappings()
                .all()
            )
        row["wiki_updates"] = [
            {
                "path": item["path"],
                "title": item["title"],
                "action": item["action"],
                "version": item["version"],
                "updated_at": item["updated_at"],
            }
            for item in changes
        ]
        return row

    async def run_references(self, user, rid):
        async with self.engine.connect() as c:
            run = await self._owned_run(c, user, rid)
        records = await asyncio.to_thread(_evidence_for_run, rid)
        citations = run["citations"] or {}
        cited = list(citations.get("cited") or [])
        cited_set = set(cited)
        kind_map = {
            "synthetic_internal": "personal",
            "public_web": "web",
            "tool_output": "tool",
        }
        items = []
        for record in records:
            data = record.model_dump(mode="json")
            items.append(
                {
                    "id": data["id"],
                    "kind": kind_map.get(record.kind, "tool"),
                    "title": record.title,
                    "snippet": record.text[:400],
                    "locator": record.locator,
                    "url": data.get("url"),
                    "document_id": data.get("document_id"),
                    "chunk_id": data.get("chunk_id"),
                    "cited": record.id in cited_set,
                    "status": "cited" if record.id in cited_set else "retrieved",
                }
            )
        items.sort(key=lambda item: (not item["cited"],))
        return {
            "run_id": str(rid),
            "supported": True,
            "items": items,
            "retrieved_count": len(items),
            "cited_count": sum(1 for item in items if item["cited"]),
            "invalid_citations": list(citations.get("invalid") or []),
        }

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
                title=row["title"] or "",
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
