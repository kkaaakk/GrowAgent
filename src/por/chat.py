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

from por import models
from por.agents import business_agents, business_config, classify, compress
from por.budget import BudgetExceeded
from por.citations import resolve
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


async def answer(turn, client, message, snapshot, tools, wiki_auto_save=True):
    run = turn.memory
    start = business_agents(client, run, tools)[turn.route]
    run.emit("agent", agent=start.name)
    options = dict(
        context=Invocation(run),
        session=turn.session,
        hooks=HOOKS,
        run_config=business_config(turn, snapshot, wiki_auto_save, message),
        max_turns=16,
    )
    if run.events is None:
        result = await Runner.run(start, message, **options)
    else:
        result = Runner.run_streamed(start, message, **options)
        has_text = False
        try:
            async for event in result.stream_events():
                if (
                    event.type == "raw_response_event"
                    and event.data.type == "response.output_text.delta"
                ):
                    if event.data.delta:
                        has_text = True
                        run.emit("delta", text=event.data.delta)
                elif (
                    has_text
                    and event.type == "raw_response_event"
                    and event.data.type == "response.completed"
                    and any(
                        item.type == "function_call"
                        for item in event.data.response.output
                    )
                ):
                    # A provider can stream a preamble before deciding to call a tool.
                    run.emit("reset")
                    has_text = False
        except BaseException:
            result.cancel()
            with CancelScope(shield=True), suppress(Exception, asyncio.CancelledError):
                async for _ in result.stream_events():
                    pass
            raise
    if not isinstance(result.final_output, str) or not result.final_output.strip():
        raise ValueError("No final answer")
    turn.agent = result.last_agent.name
    return result.final_output


async def execute(turn: Turn, message, memory, servers):
    run = turn.memory
    run.user_message = message
    turn.user_message = message
    stats = {}
    try:
        async with models.model_client(run.settings) as client:
            history = await turn.session.get_items()
            turn.route = await classify(
                client, turn, message, visible_history(history)[-2:]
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
            async with mcp_tools(servers) as tools:
                output = await answer(
                    turn,
                    client,
                    message,
                    snapshot,
                    tools,
                    preferences["wiki_auto_save"],
                )
        turn.citations = resolve(output, run.evidence_ids)
        turn.usage = await run.budget.finish()
        turn.usage["memory"] = stats
        result = await turn.save("completed")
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
            "Run failed run=%s error=%s detail=%s",
            run.run_id,
            type(error).__name__,
            str(error).replace("\n", " ")[:240],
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
