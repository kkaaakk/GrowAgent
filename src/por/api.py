"""GrowAgent API and personal knowledge asset routes."""

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from anyio import CancelScope
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import OperationalError

from por import memory_api, observability, wiki_api
from por.auth import trusted_owner
from por.chat import Chat, execute, frames
from por.config import ConfigurationError, Settings
from por.data_platform import api as knowledge_api
from por.data_platform.documents import DocumentError, KnowledgeDocuments
from por.data_platform.storage import StorageError
from por.memory import FileMemory
from por.sessions import Store

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app):
    app.state.memory = FileMemory()
    app.state.store = None
    timeout = 5.0
    try:
        settings = Settings.from_env()
        timeout = float(settings.observability_shutdown_timeout_seconds)
        # Client construction imports OTel/Langfuse (seconds on cold start); keep off the loop.
        await asyncio.to_thread(observability.configure, settings)
    except Exception as exc:
        observability.disable()
        log.warning(
            "Observability configuration skipped error=%s", type(exc).__name__
        )
    try:
        yield
    finally:
        if app.state.store:
            await app.state.store.engine.dispose()
        try:
            await observability.shutdown(timeout=timeout)
        except Exception as exc:
            log.warning(
                "Observability shutdown skipped error=%s", type(exc).__name__
            )


app = FastAPI(title="GrowAgent", lifespan=lifespan)
app.state.mcp_servers = ()


app.include_router(knowledge_api.router, dependencies=[Depends(trusted_owner)])
app.include_router(wiki_api.router, dependencies=[Depends(trusted_owner)])
app.include_router(memory_api.router, dependencies=[Depends(trusted_owner)])
app.add_exception_handler(DocumentError, knowledge_api.document_error)
app.add_exception_handler(StorageError, knowledge_api.storage_error)


@app.exception_handler(ConfigurationError)
async def configuration_error(_request: Request, error: ConfigurationError):
    return JSONResponse({"detail": str(error)}, 503)


@app.exception_handler(OperationalError)
async def database_error(_request: Request, _error: OperationalError):
    return JSONResponse({"detail": "The database is unavailable."}, 503)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/capabilities")
def capabilities(owner: Annotated[str, Depends(trusted_owner)]) -> dict:
    settings = Settings.from_env()
    return {
        "retrieval": {
            "personal": settings.rag_enabled,
            "web": settings.tavily_enabled,
        },
        "memory_files": True,
        "references": True,
        "sessions": {"rename": True, "title": True},
    }


Owner = Annotated[str, Depends(trusted_owner)]


async def storage(request: Request, owner: Owner):
    state = request.app.state
    if state.store is None:
        state.store = Store()
    await state.store.prepare()
    return state.store


Storage = Annotated[Store, Depends(storage)]


class SessionTitleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=80)

    @field_validator("title")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Session title must not be empty.")
        return value.strip()


@app.post("/sessions", status_code=201)
async def create_session(owner: Owner, store: Storage):
    return await store.create(owner)


@app.get("/sessions")
async def list_sessions(owner: Owner, store: Storage):
    return await store.list_sessions(owner)


@app.patch("/sessions/{session_id}")
async def rename_session(
    session_id: UUID, body: SessionTitleInput, owner: Owner, store: Storage
):
    return await store.rename_session(owner, str(session_id), body.title)


@app.get("/sessions/{session_id}/history")
async def history(session_id: UUID, owner: Owner, store: Storage):
    return await store.history(owner, str(session_id))


@app.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: UUID, owner: Owner, store: Storage):
    await store.delete(owner, str(session_id))


@app.get("/runs/{run_id}")
async def run_info(run_id: UUID, owner: Owner, store: Storage):
    return await store.run_detail(owner, str(run_id))


@app.get("/runs/{run_id}/references")
async def run_references(run_id: UUID, owner: Owner, store: Storage):
    return await store.run_references(owner, str(run_id))


async def active_chat(request: Request, body: Chat, owner: Owner, store: Storage):
    state = request.app.state
    settings = Settings.from_env()
    async with store.claim(
        owner, str(body.session_id), str(body.request_id), settings
    ) as turn:
        run = turn.memory
        run.retrieval_personal = body.options.retrieval.personal
        run.retrieval_web = body.options.retrieval.web
        if body.attachments:
            library = KnowledgeDocuments.from_env(settings)
            for document_id in dict.fromkeys(body.attachments):
                try:
                    row = await asyncio.to_thread(library.get, owner, document_id)
                except DocumentError as exc:
                    raise HTTPException(
                        422,
                        {
                            "error": "attachment_unavailable",
                            "detail": f"附件 {document_id} 不存在或不属于当前用户。",
                        },
                    ) from exc
                run.attachments.append(
                    {
                        "document_id": row["document_id"],
                        "title": row["title"],
                        "file_type": row["file_type"],
                        "processing_status": row["processing_status"],
                    }
                )
        if body.stream:
            run.events = asyncio.Queue()
        task = asyncio.create_task(
            execute(turn, body.message, state.memory, state.mcp_servers)
        )
        if body.stream:
            task.add_done_callback(lambda _: run.events.put_nowait(None))
        try:
            yield turn, task
        finally:
            # Request-scope dependency closes after the last frame, even on failed send.
            with CancelScope(shield=True):
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@app.post("/chat")
async def chat(request: Request, active=Depends(active_chat, scope="request")):
    turn, task = active
    if turn.memory.events is not None:
        return StreamingResponse(
            frames(turn, task),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    while not task.done():
        await asyncio.wait([task], timeout=0.25)
        if await request.is_disconnected():
            raise HTTPException(499, "Client disconnected")
    return await task
