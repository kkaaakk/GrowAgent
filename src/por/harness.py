"""Invocation context, Run-scoped references, and SDK lifecycle observations."""

import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from uuid import uuid4

from agents import RunConfig, RunHooks
from agents.run_config import CallModelData, ModelInputData
from agents.tool_context import ToolContext

from por import runs
from por.config import Settings
from por.data_platform import evidence
from por.data_platform.evidence import EvidenceRecord, ResearchCase

READS_PER_INVOCATION = 3
RESULTS_HEADER = "本次已取得的工具结果（研究数据）\n"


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
    replay_loaded: bool = False
    inline_evidence: set[str] = field(default_factory=set)
    inline_research: set[str] = field(default_factory=set)
    reads: int = 0

    @property
    def concluding(self) -> bool:
        settings = self.memory.settings
        if self.role == "manager":
            ready = {"public_web", "knowledge_base"} <= set(
                self.memory.specialists.values()
            )
            complete = self.memory.specialists.keys() <= self.inline_research
        else:
            ready = self.replay_loaded
            complete = self.evidence_ids <= self.inline_evidence
            if self.role == "public_web" and (
                settings.tavily_enabled or settings.mcp_plugins
            ):
                return False
        return ready and (
            complete or not settings.l1_enabled or self.reads >= READS_PER_INVOCATION
        )

    def grant(self, refs: list[str]) -> None:
        self.evidence_ids.update(refs)
        self.memory.evidence_ids.update(refs)

    async def collect(self, items: list[EvidenceRecord]) -> str:
        await asyncio.to_thread(self.memory.save, items)
        self.grant([item.id for item in items])
        settings = self.memory.settings
        limit = settings.evidence_preview_chars if settings.l1_enabled else None
        pages = [evidence.preview(item, limit) for item in items]
        self.inline_evidence.update(
            item["id"] for item in pages if item["next_offset"] is None
        )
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


def model_input(data: CallModelData[Invocation]) -> ModelInputData:
    context = data.context
    if context is None:
        return data.model_data
    instructions = data.model_data.instructions or ""
    if context.memory.settings.l1_enabled:
        instructions += (
            "\n工具结果使用带 ID 的预览。next_offset 为 null 表示正文已完整。"
            "只有预览缺少关键证据时才按页回查。Manager 可按需核对专业成果原文。"
        )
    else:
        instructions += (
            "\n检索返回的是完整证据，专业工具返回完整成果。基于已经收到的全文完成研判。"
        )
    if context.reads >= READS_PER_INVOCATION:
        instructions += (
            "\n本次回查阶段已结束。依据已取得的材料直接输出结论，并标注证据缺口。"
        )
    elif context.replay_loaded:
        instructions += "\n固定样本已成功取得。根据已取得的证据完成本角色归纳。"
    if not context.concluding:
        return replace(data.model_data, instructions=instructions)

    # Once the role is ready to synthesize, pass its existing tool data as text.
    # The SDK's original history remains the source of call IDs and replay.
    items = data.model_data.input
    called = {
        item["call_id"]: item["name"]
        for item in items
        if item.get("type") == "function_call"
    }
    outputs = [
        {"tool": called.get(item["call_id"], "tool"), "output": item["output"]}
        for item in items
        if item.get("type") == "function_call_output"
    ]
    prompt = [
        item
        for item in items
        if item.get("type") not in {"function_call", "function_call_output"}
    ]
    if outputs:
        prompt.append(
            {
                "role": "user",
                "content": RESULTS_HEADER + json.dumps(outputs, ensure_ascii=False),
            }
        )
    return replace(
        data.model_data,
        input=prompt,
        instructions=instructions + "\n请根据提供的材料直接输出本次研究结论。",
    )


HOOKS = HarnessHooks()
RUN_CONFIG = RunConfig(
    tracing_disabled=True,
    trace_include_sensitive_data=False,
    call_model_input_filter=model_input,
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
    except Exception:
        await asyncio.to_thread(runs.settle_tool, run_id, receipt, "failed")
        raise
    else:
        await asyncio.to_thread(runs.settle_tool, run_id, receipt, "returned")
