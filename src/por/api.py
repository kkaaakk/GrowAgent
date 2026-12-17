"""GrowAgent API and existing knowledge asset routes."""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from functools import lru_cache
from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from anyio import CancelScope
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import OperationalError

from por.chat import Chat, execute, frames
from por.config import ConfigurationError, Settings
from por.data_platform import api as knowledge_api
from por.data_platform.documents import DocumentError
from por.data_platform.storage import StorageError
from por.memory import FileMemory
from por.sessions import Store


@asynccontextmanager
async def lifespan(app):
    app.state.memory = FileMemory()
    app.state.store = None
    try:
        yield
    finally:
        if app.state.store:
            await app.state.store.engine.dispose()


app = FastAPI(title="GrowAgent", lifespan=lifespan)
app.state.mcp_servers = ()
_bearer = HTTPBearer(auto_error=False)


@lru_cache(maxsize=1)
def _tokens(raw: str) -> dict[str, str]:
    try:
        tokens = json.loads(raw)
        if (
            not isinstance(tokens, dict)
            or not tokens
            or any(
                not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", owner)
                or not isinstance(token, str)
                or not token.isascii()
                or not re.fullmatch(r"\S{16,256}", token)
                for owner, token in tokens.items()
            )
            or len(set(tokens.values())) != len(tokens)
        ):
            raise ValueError
    except ValueError:
        raise ConfigurationError(
            "Configure distinct owner bearer tokens in POR_API_TOKENS."
        ) from None
    return tokens


def trusted_owner(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    if credentials is not None:
        for owner, token in _tokens(os.environ.get("POR_API_TOKENS", "")).items():
            if compare_digest(credentials.credentials.encode(), token.encode()):
                return owner
    raise HTTPException(
        401, "Bearer authentication required.", headers={"WWW-Authenticate": "Bearer"}
    )


app.include_router(knowledge_api.router, dependencies=[Depends(trusted_owner)])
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


Owner = Annotated[str, Depends(trusted_owner)]


async def storage(request: Request, owner: Owner):
    state = request.app.state
    if state.store is None:
        state.store = Store()
    await state.store.prepare()
    return state.store


Storage = Annotated[Store, Depends(storage)]


@app.post("/sessions", status_code=201)
async def create_session(owner: Owner, store: Storage):
    return await store.create(owner)


@app.get("/sessions")
async def list_sessions(owner: Owner, store: Storage):
    return await store.list_sessions(owner)


@app.get("/sessions/{session_id}/history")
async def history(session_id: UUID, owner: Owner, store: Storage):
    return await store.history(owner, str(session_id))


@app.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: UUID, owner: Owner, store: Storage):
    await store.delete(owner, str(session_id))


@app.get("/runs/{run_id}")
async def run_info(run_id: UUID, owner: Owner, store: Storage):
    return await store.get_run(owner, str(run_id))


async def active_chat(request: Request, body: Chat, owner: Owner, store: Storage):
    state = request.app.state
    async with store.claim(
        owner, str(body.session_id), str(body.request_id), Settings.from_env()
    ) as turn:
        run = turn.memory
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
