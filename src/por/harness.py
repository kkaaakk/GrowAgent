"""Invocation context, Run-scoped references, and SDK lifecycle observations."""

import asyncio
import json
from dataclasses import dataclass, field

from agents import RunHooks
from agents.tool_context import ToolContext

from por import db
from por.budget import Budget
from por.config import Settings
from por.data_platform import evidence
from por.data_platform.evidence import EvidenceRecord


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
    user_message: str = ""

    def __post_init__(self):
        self.budget = Budget(self.settings)

    def emit(self, event, **payload):
        if self.events is not None:
            self.events.put_nowait((event, payload))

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

    async def collect(self, items: list[EvidenceRecord]) -> str:
        await asyncio.to_thread(self.memory.save, items)
        self.grant([item.id for item in items])
        settings = self.memory.settings
        limit = settings.evidence_preview_chars if settings.l1_enabled else None
        pages = [evidence.preview(item, limit) for item in items]
        for page in pages:
            self.show_page(page["id"], page)
        return json.dumps(pages, ensure_ascii=False)


class HarnessHooks(RunHooks[Invocation]):
    async def on_handoff(self, context, from_agent, to_agent):
        invocation = context.context
        invocation.memory.handed_off = True
        invocation.inline_refs.clear()
        invocation._shown_ranges.clear()
        invocation.memory.emit("agent", agent=to_agent.name, previous=from_agent.name)

    async def on_tool_start(self, context, agent, tool):
        context.context.memory.emit(
            "tool",
            agent=agent.name,
            name=tool.name,
            status="started",
            call_id=context.tool_call_id,
        )

    async def on_tool_end(self, context, agent, tool, result):
        context.context.memory.emit(
            "tool",
            agent=agent.name,
            name=tool.name,
            status="failed"
            if isinstance(result, str) and result.startswith('{"error":')
            else "returned",
            call_id=context.tool_call_id,
        )


HOOKS = HarnessHooks()


def tool_call(context: ToolContext[Invocation], *, search: bool):
    return context.context.memory.budget.call(
        context.tool_name, tool_id=context.tool_call_id, search=search
    )
