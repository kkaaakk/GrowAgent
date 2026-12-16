"""Invocation context, Run-scoped references, and SDK lifecycle observations."""

import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import uuid4

import httpx
from agents import RunConfig, RunHooks
from agents.tool_context import ToolContext

from por import runs
from por.config import Settings
from por.data_platform import evidence
from por.data_platform.evidence import EvidenceRecord, ResearchCase
from por.summary import CompactionBoundary, ResearchSummary


@dataclass
class RunMemory:
    run_id: str
    settings: Settings
    case: ResearchCase
    evidence_ids: set[str] = field(default_factory=set)
    specialists: dict[str, str] = field(default_factory=dict)

    def records(self, refs: list[str]) -> list[EvidenceRecord]:
        with runs.engine().connect() as db:
            return evidence.read_records(db, self.run_id, refs)

    def save(self, items: list[EvidenceRecord]) -> None:
        with runs.engine().begin() as db:
            evidence.save_records(db, self.run_id, items)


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
    research_summary: ResearchSummary | None = None
    compressed_until: CompactionBoundary | None = None
    estimated_input_tokens: int | None = None
    estimate_ratio: float = 1.0

    def grant(self, refs: list[str]) -> None:
        self.evidence_ids.update(refs)
        self.memory.evidence_ids.update(refs)

    def reset_visibility(self) -> None:
        """Drop what earlier messages used to show; L2 rebuilds it from kept messages."""
        self.inline_refs.clear()
        self._shown_ranges.clear()

    def record_estimate(self, estimate: int, actual: int) -> None:
        """Calibrate the local token estimate against real provider Usage."""
        if estimate <= 0 or actual <= 0:
            return
        observed = min(max(actual / estimate, 0.25), 4.0)
        self.estimate_ratio = round(0.5 * self.estimate_ratio + 0.5 * observed, 3)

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


async def _finish(context: Invocation, status: str, result: str | None = None) -> None:
    await asyncio.to_thread(
        runs.finish_agent,
        context.memory.run_id,
        context.id,
        status,
        result,
        sorted(context.evidence_ids),
        list(context.tools.values()),
    )


@asynccontextmanager
async def bind_invocation(context: Invocation):
    token = current_invocation.set(context)
    try:
        yield
    except BaseException:
        await asyncio.to_thread(
            runs.start_agent,
            context.memory.run_id,
            context.id,
            context.role,
            context.sdk_call_id,
        )
        await _finish(context, "failed")
        raise
    finally:
        current_invocation.reset(token)


class HarnessHooks(RunHooks[Invocation]):
    async def on_agent_start(self, context, agent) -> None:
        invocation = context.context
        await asyncio.to_thread(
            runs.start_agent,
            invocation.memory.run_id,
            invocation.id,
            invocation.role,
            invocation.sdk_call_id,
        )

    async def on_agent_end(self, context, agent, output) -> None:
        invocation = context.context
        # Manager text is already the Run's committed conclusion.
        result = (
            output if invocation.role != "manager" and isinstance(output, str) else None
        )
        await _finish(invocation, "completed", result)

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
RUN_CONFIG = RunConfig(
    tracing_disabled=True,
    trace_include_sensitive_data=False,
    tool_not_found_behavior="return_error_to_model",
)


@asynccontextmanager
async def tool_call(context: ToolContext[Invocation], *, search: bool):
    invocation = context.context
    run_id = invocation.memory.run_id
    receipt = await asyncio.to_thread(
        runs.admit_tool,
        run_id,
        invocation.id,
        context.tool_call_id,
        context.tool_name,
        search,
    )
    try:
        yield
    except asyncio.CancelledError:
        await asyncio.to_thread(runs.settle_tool, run_id, receipt, "unconfirmed")
        raise
    except Exception as exc:
        unknown = (httpx.TransportError, ConnectionError, TimeoutError)
        status = (
            "unconfirmed"
            if isinstance(exc, unknown) or isinstance(exc.__cause__, unknown)
            else "failed"
        )
        await asyncio.to_thread(runs.settle_tool, run_id, receipt, status)
        raise
    else:
        await asyncio.to_thread(runs.settle_tool, run_id, receipt, "returned")
