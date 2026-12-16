"""Invocation context, Run-scoped references, and SDK lifecycle observations."""

import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import uuid4

import httpx
from agents import RunHooks
from agents.tool_context import ToolContext

from por import budget, db
from por.config import Settings
from por.data_platform import evidence
from por.data_platform.evidence import EvidenceRecord, ResearchCase


@dataclass
class RunMemory:
    run_id: str
    settings: Settings
    case: ResearchCase
    evidence_ids: set[str] = field(default_factory=set)

    def records(self, refs: list[str]) -> list[EvidenceRecord]:
        with db.engine().connect() as session:
            return evidence.read_records(session, self.run_id, refs)

    def save(self, items: list[EvidenceRecord]) -> None:
        with db.engine().begin() as session:
            evidence.save_records(session, self.run_id, items)


@dataclass
class Invocation:
    memory: RunMemory
    role: str
    sdk_call_id: str
    id: str = field(default_factory=lambda: str(uuid4()))
    evidence_ids: set[str] = field(default_factory=set)
    tools: dict[str, dict] = field(default_factory=dict)
    inline_refs: set[str] = field(default_factory=set)
    _shown_ranges: dict[str, list[tuple[int, int]]] = field(default_factory=dict)

    def grant(self, refs: list[str]) -> None:
        self.evidence_ids.update(refs)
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

    async def collect(self, items: list[EvidenceRecord]) -> str:
        await asyncio.to_thread(self.memory.save, items)
        self.grant([item.id for item in items])
        settings = self.memory.settings
        limit = settings.evidence_preview_chars if settings.l1_enabled else None
        pages = [evidence.preview(item, limit) for item in items]
        for page in pages:
            self.show_page(page["id"], page)
        return json.dumps(pages, ensure_ascii=False)


current_invocation: ContextVar[Invocation | None] = ContextVar(
    "por_invocation", default=None
)


@asynccontextmanager
async def bind_invocation(context: Invocation):
    token = current_invocation.set(context)
    try:
        yield
    finally:
        current_invocation.reset(token)


class HarnessHooks(RunHooks[Invocation]):
    async def on_tool_start(self, context, agent, tool) -> None:
        if isinstance(context, ToolContext):
            context.context.tools[context.tool_call_id] = {
                "call_id": context.tool_call_id,
                "name": tool.name,
                "status": "started",
            }

    async def on_tool_end(self, context, agent, tool, result) -> None:
        if isinstance(context, ToolContext):
            context.context.tools[context.tool_call_id] = {
                "call_id": context.tool_call_id,
                "name": tool.name,
                "status": "returned",
            }


HOOKS = HarnessHooks()


@asynccontextmanager
async def tool_call(context: ToolContext[Invocation], *, search: bool):
    invocation = context.context
    settings = invocation.memory.settings
    run_id = invocation.memory.run_id
    receipt = await asyncio.to_thread(
        budget.admit_tool,
        run_id,
        invocation.id,
        context.tool_call_id,
        context.tool_name,
        search,
        settings.max_tool_calls,
        settings.max_search_calls,
    )
    try:
        yield
    except asyncio.CancelledError:
        await asyncio.to_thread(budget.settle_tool, run_id, receipt, "unconfirmed")
        raise
    except Exception as exc:
        unknown = (httpx.TransportError, ConnectionError, TimeoutError)
        status = (
            "unconfirmed"
            if isinstance(exc, unknown) or isinstance(exc.__cause__, unknown)
            else "failed"
        )
        await asyncio.to_thread(budget.settle_tool, run_id, receipt, status)
        raise
    else:
        await asyncio.to_thread(budget.settle_tool, run_id, receipt, "returned")
