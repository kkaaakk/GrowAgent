"""One business Runner per request, with optional SDK event streaming."""

import asyncio
import logging
import re
from contextlib import suppress
from time import perf_counter
from typing import Annotated
from uuid import UUID

from agents import Runner
from anyio import CancelScope
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from por import citations, models, observability
from por.agents import (
    WIKI_TOOLS,
    business_agents,
    business_config,
    classify,
    compress,
    needs_personal_evidence,
    prior_personal_evidence,
)
from por.budget import BudgetExceeded
from por.db import runs
from por.events import frame
from por.harness import HOOKS, Invocation
from por.plugins import mcp_tools
from por.sessions import Turn, visible_history
from por.workspace import Workspace

log = logging.getLogger(__name__)
EXPLICIT_SAVE = re.compile(
    r"(保存|记录|写入|沉淀|更新|整理|记住).{0,16}(wiki|页面|笔记|文档|成果)"
    r"|(wiki|页面|笔记|文档).{0,16}(保存|记录|写入|沉淀|更新|整理)",
    re.IGNORECASE,
)
NO_SAVE = re.compile(
    r"(不要|不用|别|无需|不需要|甭).{0,10}(保存|记录|写入|沉淀|整理|创建|更新|记)"
    r"|(本轮|这次).{0,8}(不要|不用|别).{0,8}(保存|记录|沉淀)",
    re.IGNORECASE,
)
# A text produced after a Wiki write is auxiliary when it announces the save
# instead of answering the user. Only a real answer should become final output.
WIKI_NOTICE = re.compile(
    r"(?:保存|沉淀|创建|更新|写入|整理|记录).{0,14}(?:wiki|页面|笔记)"
    r"|(?:wiki|页面).{0,14}(?:已|成功|创建|更新|保存|写入|沉淀)"
    r"|已(?:经)?(?:成功)?(?:为你|帮你)?(?:保存|创建|更新|写入|沉淀)"
    r"|(?:保存|写入|沉淀)(?:到|至)?\s*wiki",
    re.IGNORECASE,
)
WIKI_PREAMBLE = re.compile(
    r"^(?:好的|好|嗯|明白)?[，,。.！!\s]*(?:"
    r"未找到[^。\n]{0,36}(?:wiki|页面|笔记)"
    r"|(?:我)?(?:先|将|会|来|正在|马上|现在|这就)?[^。\n]{0,16}"
    r"(?:新建|创建|写入|保存|沉淀|更新|整理|查找)[^。\n]{0,28}(?:wiki|页面|笔记)"
    r")",
    re.IGNORECASE,
)
WIKI_ACTIVITY = re.compile(
    r"(?:wiki|页面|笔记).{0,16}(?:新建|创建|写入|保存|更新|整理|沉淀|查找)"
    r"|(?:新建|创建|写入|保存|更新|整理|沉淀|查找).{0,16}(?:wiki|页面|笔记)"
    r"|(?:未|没有?)(?:在|找到|看到)[^。\n]{0,28}(?:wiki|页面|笔记)",
    re.IGNORECASE,
)
WIKI_FAILURE = re.compile(r"失败|未能|无法(?:保存|写入|创建)|未保存|没有保存|未写入|出错")
PROCESS_NOTE = re.compile(
    r"^(?:好的|好|嗯)?[，,。\s]*(?:我)?(?:需要|先|将|会|来|正在|马上|现在|让我)"
    r"[^。\n]{0,24}(?:检索|查找|搜索|查看|读取|确认|整理|新建|创建|写入|保存|沉淀|更新)",
    re.IGNORECASE,
)
ACK_ONLY = re.compile(
    r"^(?:好的|好|嗯|明白|收到|已保存|保存成功|已完成|完成|ok)[。.!！\s]*$", re.I
)


class RetrievalOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    web: bool = True
    personal: bool = True


class ChatOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retrieval: RetrievalOptions = Field(default_factory=RetrievalOptions)


AttachmentId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")]


class Chat(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_id: UUID
    session_id: UUID
    message: str = Field(min_length=1, max_length=16000)
    stream: bool = False
    options: ChatOptions = Field(default_factory=ChatOptions)
    attachments: list[AttachmentId] = Field(default_factory=list, max_length=10)


def message_text(raw) -> str:
    content = getattr(raw, "content", None)
    if content is None and isinstance(raw, dict):
        content = raw.get("content")
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for part in content:
            value = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
            if isinstance(value, str):
                parts.append(value)
    return "".join(parts)


def message_entries(items) -> list[dict]:
    """Assistant texts in order, tagged with the Wiki-write epoch they follow."""
    entries = []
    wiki_calls: set[str] = set()
    epoch = 0
    wiki_failed = False
    for item in items:
        kind = type(item).__name__
        raw = getattr(item, "raw_item", None)
        if kind == "MessageOutputItem":
            text = message_text(raw)
            if text.strip():
                entries.append(
                    {"text": text, "epoch": epoch, "wiki_failed": wiki_failed}
                )
        elif kind == "ToolCallItem":
            name = getattr(raw, "name", None)
            call_id = getattr(raw, "call_id", None)
            if isinstance(raw, dict):
                name = raw.get("name", name)
                call_id = raw.get("call_id", call_id)
            if name in WIKI_TOOLS and call_id:
                wiki_calls.add(call_id)
        elif kind == "ToolCallOutputItem":
            if isinstance(raw, dict):
                output, call_id = raw.get("output"), raw.get("call_id")
            else:
                output = getattr(raw, "output", None)
                call_id = getattr(raw, "call_id", None)
            if call_id in wiki_calls:
                epoch += 1
                wiki_failed = isinstance(output, str) and output.lstrip().startswith(
                    '{"error"'
                )
    return entries


def substantive_answer(text: str) -> bool:
    value = text.strip()
    if not value:
        return False
    if re.search(r"\d|\[(?:KB|WEB|MCP)-", value):
        return True
    if WIKI_PREAMBLE.search(value):
        return False
    if len(value) <= 140 and WIKI_ACTIVITY.search(value):
        return False
    if len(value) <= 80 and PROCESS_NOTE.search(value):
        return False
    if ACK_ONLY.match(value):
        return False
    return len(value) >= 4


def wiki_postscript(note: str, prior: str) -> bool:
    value = note.strip()
    if not value or not substantive_answer(prior):
        return False
    # Only the opening of the message is checked: a full answer that mentions
    # the saved Wiki page at the end is still the answer, not a confirmation.
    head = value[:90]
    if WIKI_NOTICE.search(head):
        return True
    if re.search(r"wiki|保存|写入|沉淀|页面", head, re.I) and WIKI_FAILURE.search(head):
        return True
    return len(value) <= 40 and len(value) < 0.35 * len(prior.strip())


def select_answer(entries: list[dict]) -> str:
    """Keep the user's answer when a trailing Wiki acknowledgement follows it."""
    if not entries:
        return ""
    last = entries[-1]
    earlier = [entry for entry in entries if entry["epoch"] < last["epoch"]]
    prior = next(
        (entry["text"] for entry in reversed(earlier) if substantive_answer(entry["text"])),
        None,
    )
    if prior is None:
        # Earlier text was only process narration or a save preamble; the
        # post-write message is the best available answer.
        return last["text"]
    if wiki_postscript(last["text"], prior):
        if last["wiki_failed"] and last["text"].strip() not in prior:
            return prior.rstrip() + "\n\n" + last["text"].strip()
        return prior
    return last["text"]


async def rewind_session(turn, before: int) -> None:
    items = await turn.session.get_items()
    for _ in range(max(0, len(items) - before)):
        if await turn.session.pop_item() is None:
            break


async def reconcile_history(turn, before: int, final: str) -> None:
    """Keep the SDK session's last visible assistant text equal to the final answer."""
    items = await turn.session.get_items()
    added = list(items[before:])
    visible = visible_history(added)
    stored = (
        visible[-1]["content"]
        if visible and visible[-1]["role"] == "assistant"
        else None
    )
    if stored == final:
        return
    # Drop only trailing assistant message items from this attempt; tool call
    # records and earlier intermediate messages remain traceable.
    for _ in range(4):
        if not added or added[-1].get("role") != "assistant":
            break
        if await turn.session.pop_item() is None:
            break
        added.pop()
    visible = visible_history(added)
    current = (
        visible[-1]["content"]
        if visible and visible[-1]["role"] == "assistant"
        else None
    )
    if current != final:
        await turn.session.add_items([{"role": "assistant", "content": final}])


async def answer(turn, client, message, snapshot, tools, wiki_auto_save=True):
    run = turn.memory
    before = len(await turn.session.get_items())
    attempt = 0
    while True:
        trace_len = len(run.trace)
        start = business_agents(client, run, tools)[turn.route]
        run.emit("agent", agent=start.name)
        options = dict(
            context=Invocation(run),
            session=turn.session,
            hooks=HOOKS,
            run_config=business_config(turn, snapshot, wiki_auto_save, message),
            max_turns=16,
        )
        emitted = ""
        withhold = False
        if run.events is None:
            result = await Runner.run(start, message, **options)
        else:
            result = Runner.run_streamed(start, message, **options)
            has_text = False
            try:
                async for event in result.stream_events():
                    if event.type != "raw_response_event":
                        continue
                    data = event.data
                    if data.type == "response.output_text.delta":
                        if data.delta:
                            has_text = True
                            if not withhold:
                                emitted += data.delta
                                run.emit("delta", text=data.delta)
                                if data.delta.strip():
                                    observability.mark_first_response(
                                        run, "stream_delta"
                                    )
                    elif (
                        has_text
                        and data.type == "response.completed"
                        and any(
                            item.type == "function_call"
                            for item in data.response.output
                        )
                    ):
                        calls = [
                            item.name
                            for item in data.response.output
                            if getattr(item, "type", "") == "function_call"
                        ]
                        if calls and all(name in WIKI_TOOLS for name in calls):
                            # The answer already streamed; a Wiki write must not wipe it.
                            withhold = True
                            has_text = False
                        else:
                            # A provider can stream a preamble before deciding to call a tool.
                            run.emit("reset")
                            observability.record_reset(run)
                            emitted = ""
                            has_text = False
                            withhold = False
            except BaseException:
                result.cancel()
                with CancelScope(shield=True), suppress(Exception, asyncio.CancelledError):
                    async for _ in result.stream_events():
                        pass
                raise
        raw_answer = select_answer(message_entries(result.new_items))
        citation_handle = observability.citation_start(
            run, evidence_count=len(run.evidence_ids)
        )
        if not raw_answer.strip():
            observability.citation_end(
                run, citation_handle, status="empty", no_answer=True
            )
            raise ValueError("No final answer")
        try:
            clean, report = citations.sanitize(raw_answer, run.evidence_ids)
        except BaseException as exc:
            observability.citation_end(
                run,
                citation_handle,
                status="failed",
                error_type=type(exc).__name__,
            )
            raise
        observability.citation_end(
            run,
            citation_handle,
            status="ok",
            candidate_count=len(report["cited"]) + len(report["invalid"]),
            valid_count=len(report["cited"]),
            invalid_count=len(report["invalid"]),
            removed_count=len(report["invalid"]),
        )
        run.citation_report = report
        if attempt < 2 and run.retrieval_required and run.knowledge_calls == 0:
            # Deterministic guard: discard an answer produced without any
            # retrieval attempt and re-run with an explicit constraint and a
            # required first tool call (at most twice).
            await rewind_session(turn, before)
            del run.trace[trace_len:]
            run.handed_off = False
            run.delegated.clear()
            run.retrieval_forced = True
            run.forced_calls = 0
            attempt += 1
            if run.events is not None:
                if emitted:
                    run.emit("reset")
                    observability.record_reset(run)
                emitted = ""
            continue
        await reconcile_history(turn, before, clean)
        if run.events is not None and emitted != clean:
            run.emit("reset")
            observability.record_reset(run)
            if clean:
                run.emit("delta", text=clean)
                observability.mark_first_response(run, "final_delta_fallback")
        turn.agent = result.last_agent.name
        return clean


async def execute(turn: Turn, message, memory, servers):
    run = turn.memory
    run.user_message = message
    turn.user_message = message
    stats = {}
    telemetry = observability.start_run(run)
    status = "completed"
    error_type = None
    try:
        async with models.model_client(run.settings) as client:
            history = await turn.session.get_items()
            visible = visible_history(history)
            route_handle = (
                telemetry.route_start(run.settings.router_model)
                if telemetry is not None
                else None
            )
            try:
                turn.route = await classify(client, turn, message, visible[-2:])
            except BaseException as exc:
                if telemetry is not None:
                    telemetry.route_end(
                        route_handle,
                        route=None,
                        failed=True,
                        error_type=type(exc).__name__,
                    )
                raise
            else:
                if telemetry is not None:
                    telemetry.route_end(
                        route_handle,
                        route=turn.route,
                        degraded=bool(run.route_error),
                        error_type=run.route_error,
                    )
            run.retrieval_required = needs_personal_evidence(
                run, message, prior_personal_evidence(visible)
            )
            snapshot = None
            if run.settings.memory_enabled:
                try:
                    snapshot = await memory.load(run, message)
                    stats["read"] = {"chars": snapshot["chars"] if snapshot else 0}
                except Exception as exc:
                    stats["read"] = {"error": type(exc).__name__}
                    log.warning(
                        "Memory read failed run=%s error=%s",
                        run.run_id,
                        type(exc).__name__,
                    )
            await compress(client, turn, history)
            try:
                space = Workspace.get(run.settings).user(run.user_id)
                preferences = await asyncio.to_thread(space.preferences)
            except Exception as exc:
                preferences = {"wiki_auto_save": True}
                log.warning(
                    "Preferences read failed run=%s error=%s",
                    run.run_id,
                    type(exc).__name__,
                )
            stats["wiki"] = {
                "auto_save": preferences["wiki_auto_save"],
                "explicit_save": bool(EXPLICIT_SAVE.search(message)),
                "no_save": bool(NO_SAVE.search(message)),
            }
            run.wiki_auto_save = preferences["wiki_auto_save"]
            run.wiki_explicit_save = stats["wiki"]["explicit_save"]
            run.wiki_no_save = stats["wiki"]["no_save"]
            observability.record_wiki_preference(run, preferences["wiki_auto_save"])
            async with mcp_tools(servers) as tools:
                output = await answer(
                    turn,
                    client,
                    message,
                    snapshot,
                    tools,
                    preferences["wiki_auto_save"],
                )
        observability.mark_answer_ready(run)
        if run.events is None:
            observability.mark_first_response(run, "non_stream_answer")
        turn.citations = run.citation_report or citations.resolve(
            output, run.evidence_ids
        )
        turn.usage = await run.budget.finish()
        turn.usage["memory"] = stats
        result = await turn.save("completed")
        observability.mark_saved(run)
        if run.settings.memory_enabled:
            try:
                await memory.update(run, message, output, history, stats)
            except Exception as exc:
                stats["update"] = {"error": type(exc).__name__}
                log.warning(
                    "Memory update failed run=%s error=%s",
                    run.run_id,
                    type(exc).__name__,
                )
            with CancelScope(shield=True), suppress(Exception):
                turn.usage = await run.budget.finish()
                turn.usage["memory"] = stats
                result["elapsed_ms"] = round((perf_counter() - turn.started) * 1000)
                await turn.conn.execute(
                    runs.update()
                    .where(runs.c.run_id == run.run_id)
                    .values(usage=turn.usage, elapsed_ms=result["elapsed_ms"])
                )
                await turn.conn.commit()
        return dict(**result, answer=output, wiki_updates=run.wiki_changes)
    except BaseException as error:
        if isinstance(error, asyncio.CancelledError):
            status = "cancelled"
        elif isinstance(error, BudgetExceeded):
            status = "budget_exceeded"
        else:
            status = "failed"
        error_type = type(error).__name__
        if not turn.committed:
            with CancelScope(shield=True):
                await turn.conn.rollback()
                turn.usage = await run.budget.finish()
                turn.usage["memory"] = stats
                await turn.save(
                    "cancelled"
                    if isinstance(error, asyncio.CancelledError)
                    else "failed"
                )
        if not isinstance(error, Exception):
            raise
        log.warning(
            "Run failed run=%s error=%s",
            run.run_id,
            type(error).__name__,
        )
        limited = isinstance(error, BudgetExceeded)
        raise HTTPException(
            429 if limited else 502,
            dict(
                run_id=run.run_id,
                error=str(error) if limited else "Execution failed",
                usage=turn.usage,
            ),
        ) from error
    finally:
        observability.finish_run(
            run,
            telemetry,
            status=status,
            error_type=error_type,
            usage=turn.usage,
            route=turn.route,
            agent=turn.agent,
        )


async def frames(turn, task):
    run = turn.memory
    yield frame("start", {"run_id": run.run_id, "session_id": run.session_id})
    while True:
        event = await run.events.get()
        if event is None:
            break
        yield frame(*event)
    try:
        result = await task
    except HTTPException as exc:
        yield frame("error", exc.detail)
    else:
        yield frame("done", result)
