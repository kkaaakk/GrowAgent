"""Invocation context, Run-scoped references, and SDK lifecycle observations."""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import perf_counter

from agents import RunHooks
from agents.tool_context import ToolContext
from sqlalchemy.dialects.postgresql import insert

from por import db, observability
from por.budget import Budget
from por.config import Settings
from por.data_platform import evidence
from por.data_platform.evidence import EvidenceRecord

log = logging.getLogger(__name__)


def wiki_change_statement(run_id: str, entries: list[dict]):
    """Idempotent upsert statement for backend-recorded Wiki writes."""
    rows = []
    for item in entries:
        updated_at = item.get("updated_at")
        if isinstance(updated_at, str):
            updated_at = datetime.fromisoformat(updated_at)
        rows.append(
            {
                "run_id": run_id,
                "path": item["path"],
                "title": item["title"][:300],
                "action": item["action"],
                "version": item.get("version"),
                "updated_at": updated_at,
            }
        )
    statement = insert(db.wiki_changes).values(rows)
    return statement.on_conflict_do_update(
        index_elements=["run_id", "path"],
        set_={
            "title": statement.excluded.title,
            "version": statement.excluded.version,
            "updated_at": statement.excluded.updated_at,
            # A page created earlier in the same Run keeps its "created" action.
            "action": db.wiki_changes.c.action,
        },
    )


def write_wiki_changes(run_id: str, entries: list[dict]) -> None:
    """Persist Wiki change records on an independent connection (best effort)."""
    with db.engine().begin() as session:
        session.execute(wiki_change_statement(run_id, entries))


@dataclass
class RunMemory:
    run_id: str
    settings: Settings
    user_id: str
    session_id: str
    budget: Budget = field(init=False)
    handed_off: bool = False
    delegated: set[str] = field(default_factory=set)
    events: asyncio.Queue | None = None
    evidence_ids: set[str] = field(default_factory=set)
    wiki_auto_save: bool = True
    wiki_explicit_save: bool = False
    wiki_no_save: bool = False
    rag_searches: int = 0
    knowledge_calls: int = 0
    retrieval_required: bool = False
    retrieval_forced: bool = False
    forced_calls: int = 0
    citation_report: dict | None = None
    user_message: str = ""
    retrieval_personal: bool = True
    retrieval_web: bool = True
    route_error: str | None = None
    telemetry: object | None = field(default=None, repr=False)
    attachments: list[dict] = field(default_factory=list)
    wiki_changes: list[dict] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    _wiki_persisted: set[str] = field(default_factory=set, repr=False)
    _started: float = field(default_factory=perf_counter)

    def __post_init__(self):
        self.budget = Budget(self.settings)

    def emit(self, event, **payload):
        if self.events is not None:
            self.events.put_nowait((event, payload))

    def at_ms(self) -> int:
        return round((perf_counter() - self._started) * 1000)

    def add_trace(self, entry: dict) -> dict:
        entry = {"at_ms": self.at_ms(), **entry}
        self.trace.append(entry)
        return entry

    def finish_trace_tool(self, call_id: str, status: str) -> None:
        for item in reversed(self.trace):
            if (
                item.get("kind") == "tool"
                and item.get("status") == "running"
                and item.get("call_id") == call_id
            ):
                item["status"] = status
                item["ms"] = max(0, self.at_ms() - int(item.get("at_ms", 0)))
                return

    def pending_wiki_changes(self) -> list[dict]:
        """In-memory change records not yet confirmed persisted to PostgreSQL."""
        return [
            item
            for item in self.wiki_changes
            if item["path"] not in self._wiki_persisted
        ]

    def mark_wiki_changes_persisted(self, entries: list[dict]) -> None:
        self._wiki_persisted.update(item["path"] for item in entries)

    def _persist_wiki_changes(self, entries: list[dict]) -> bool:
        if not entries:
            return True
        try:
            write_wiki_changes(self.run_id, entries)
        except Exception as exc:  # pragma: no cover - retried at Run end
            log.warning(
                "Wiki change record failed run=%s paths=%s error=%s",
                self.run_id,
                [item["path"] for item in entries],
                type(exc).__name__,
            )
            return False
        self.mark_wiki_changes_persisted(entries)
        return True

    def record_wiki_change(
        self, path: str, title: str, action: str, version: str | None
    ) -> bool:
        """Record a successful Wiki tool write. The file is already on disk.

        Persistence here is best effort: if the insert fails, the in-memory
        record is kept and ``Turn.save`` idempotently writes pending rows in the
        same transaction that finalizes the Run, keeping the live ``done``
        payload and historical Run queries consistent.
        """
        item = None
        for existing in self.wiki_changes:
            if existing["path"] == path:
                existing.update(
                    title=title or existing.get("title", ""),
                    version=version,
                    updated_at=datetime.now(timezone.utc).isoformat(),
                )
                item = existing
                break
        if item is None:
            item = {
                "path": path,
                "title": title,
                "action": action,
                "version": version,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            self.wiki_changes.append(item)
        self._wiki_persisted.discard(path)
        return self._persist_wiki_changes([item])

    def records(self, refs: list[str]) -> list[EvidenceRecord]:
        with db.engine().connect() as session:
            return evidence.read_records(
                session, self.run_id, self.session_id, self.user_id, refs
            )

    def save(self, items: list[EvidenceRecord]) -> None:
        with db.engine().begin() as session:
            evidence.save_records(session, self.run_id, items)


@dataclass
class Invocation:
    memory: RunMemory
    wiki_write: bool = True
    inline_refs: set[str] = field(default_factory=set)
    delegation_tool_call_id: str | None = None
    _shown_ranges: dict[str, list[tuple[int, int]]] = field(default_factory=dict)

    def grant(self, refs: list[str]) -> None:
        self.memory.evidence_ids.update(refs)

    def show_page(self, ref: str, page: dict) -> None:
        """Track visible ranges, including out-of-order reads, within this invocation."""
        if ref in self.inline_refs:
            return
        start = page["offset"]
        end = start + len(page["text"])
        total = page["total_chars"]
        if start == 0 and end == total:
            self.inline_refs.add(ref)
            self._shown_ranges.pop(ref, None)
        elif end > start:
            ranges = [*self._shown_ranges.get(ref, ()), (start, end)]
            merged: list[tuple[int, int]] = []
            for left, right in sorted(ranges):
                if merged and left <= merged[-1][1]:
                    previous_left, previous_right = merged[-1]
                    merged[-1] = (previous_left, max(previous_right, right))
                else:
                    merged.append((left, right))
            if merged == [(0, total)]:
                self.inline_refs.add(ref)
                self._shown_ranges.pop(ref, None)
            else:
                self._shown_ranges[ref] = merged

    async def collect(
        self, items: list[EvidenceRecord], *, tool_call_id: str | None = None
    ) -> str:
        run = self.memory
        tracked = getattr(run, "telemetry", None) is not None
        original_chars = sum(len(item.text) for item in items)
        started = perf_counter()
        try:
            await asyncio.to_thread(self.memory.save, items)
        except BaseException:
            if tracked:
                observability.note_tool_externalization(
                    run,
                    tool_call_id,
                    externalized=False,
                    original_chars=original_chars,
                    first_returned_chars=0,
                    externalized_chars=0,
                    save_ms=round((perf_counter() - started) * 1000),
                    save_failed=True,
                )
            raise
        self.grant([item.id for item in items])
        settings = self.memory.settings
        limit = settings.evidence_preview_chars if settings.l1_enabled else None
        pages = [evidence.preview(item, limit) for item in items]
        for page in pages:
            self.show_page(page["id"], page)
        if tracked:
            first_returned = sum(len(page["text"]) for page in pages)
            externalized = any(
                page["total_chars"] > len(page["text"]) for page in pages
            )
            observability.note_tool_externalization(
                run,
                tool_call_id,
                externalized=externalized,
                original_chars=original_chars,
                first_returned_chars=first_returned,
                externalized_chars=max(0, original_chars - first_returned),
                save_ms=round((perf_counter() - started) * 1000),
                save_failed=False,
            )
        return json.dumps(pages, ensure_ascii=False)


class HarnessHooks(RunHooks[Invocation]):
    async def on_agent_start(self, context, agent):
        telemetry = getattr(context.context.memory, "telemetry", None)
        if telemetry is not None:
            telemetry.agent_started(
                agent.name,
                getattr(context.context, "delegation_tool_call_id", None),
            )
        await super().on_agent_start(context, agent)

    async def on_agent_end(self, context, agent, output):
        telemetry = getattr(context.context.memory, "telemetry", None)
        if telemetry is not None:
            telemetry.agent_finished(agent.name)
        await super().on_agent_end(context, agent, output)

    async def on_handoff(self, context, from_agent, to_agent):
        invocation = context.context
        invocation.memory.handed_off = True
        invocation.inline_refs.clear()
        invocation._shown_ranges.clear()
        invocation.memory.add_trace(
            {
                "kind": "agent",
                "agent": to_agent.name,
                "previous": from_agent.name,
                "status": "done",
            }
        )
        invocation.memory.emit("agent", agent=to_agent.name, previous=from_agent.name)
        telemetry = getattr(invocation.memory, "telemetry", None)
        if telemetry is not None:
            telemetry.handoff(from_agent.name, to_agent.name)

    async def on_tool_start(self, context, agent, tool):
        context.context.memory.add_trace(
            {
                "kind": "tool",
                "agent": agent.name,
                "name": tool.name,
                "status": "running",
                "call_id": context.tool_call_id,
            }
        )
        context.context.memory.emit(
            "tool",
            agent=agent.name,
            name=tool.name,
            status="started",
            call_id=context.tool_call_id,
        )
        telemetry = getattr(context.context.memory, "telemetry", None)
        if telemetry is not None:
            telemetry.tool_started(agent.name, tool.name, context.tool_call_id)

    async def on_tool_end(self, context, agent, tool, result):
        status = (
            "failed"
            if isinstance(result, str) and result.startswith('{"error":')
            else "returned"
        )
        context.context.memory.finish_trace_tool(context.tool_call_id, status)
        context.context.memory.emit(
            "tool",
            agent=agent.name,
            name=tool.name,
            status=status,
            call_id=context.tool_call_id,
        )
        telemetry = getattr(context.context.memory, "telemetry", None)
        if telemetry is not None:
            telemetry.tool_finished(
                context.tool_call_id, failed=status == "failed"
            )


HOOKS = HarnessHooks()


def tool_call(context: ToolContext[Invocation], *, search: bool):
    return context.context.memory.budget.call(
        context.tool_name, tool_id=context.tool_call_id, search=search
    )
