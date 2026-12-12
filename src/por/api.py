"""Owner-scoped FastAPI commands and durable Run reads."""

import json
import os
import re
from functools import lru_cache
from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import OperationalError

from por import runs
from por.brief import Approval, Clarification, ResearchRequest
from por.config import ConfigurationError, Settings

app = FastAPI(title="Public Opinion Research V2")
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


Owner = Annotated[str, Depends(trusted_owner)]
RequestKey = Annotated[
    str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
]


@app.exception_handler(ConfigurationError)
async def configuration_error(_request: Request, error: ConfigurationError):
    return JSONResponse({"detail": str(error)}, 503)


@app.exception_handler(OperationalError)
async def database_error(_request: Request, _error: OperationalError):
    return JSONResponse({"detail": "The Run database is unavailable."}, 503)


@app.exception_handler(runs.RunNotFound)
async def run_not_found(_request: Request, error: runs.RunNotFound):
    return JSONResponse({"detail": str(error)}, 404)


@app.exception_handler(runs.RunConflict)
async def run_conflict(_request: Request, error: runs.RunConflict):
    return JSONResponse({"detail": str(error)}, 409)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/runs", status_code=202)
def create_run(
    request: ResearchRequest, owner: Owner, key: RequestKey, response: Response
) -> dict:
    run_id = runs.submit(owner, key, request, Settings.from_env())
    response.headers["Location"] = f"/runs/{run_id}"
    return runs.read(run_id, owner)


@app.get("/runs/{run_id}")
def get_run(run_id: UUID, owner: Owner) -> dict:
    return runs.read(str(run_id), owner)


@app.get("/runs/{run_id}/report", response_class=PlainTextResponse)
def get_report(run_id: UUID, owner: Owner) -> PlainTextResponse:
    record = runs.read(str(run_id), owner)
    if record["report"] is None:
        raise HTTPException(409, "The Run has no committed report.")
    return PlainTextResponse(record["report"]["markdown"], media_type="text/markdown")


@app.post("/runs/{run_id}/clarification", status_code=202)
def clarify(run_id: UUID, request: Clarification, owner: Owner) -> dict:
    runs.interact(str(run_id), owner, "clarification", request)
    return runs.read(str(run_id), owner)


@app.post("/runs/{run_id}/approval", status_code=202)
def approve(run_id: UUID, request: Approval, owner: Owner) -> dict:
    runs.interact(str(run_id), owner, "approval", request)
    return runs.read(str(run_id), owner)


@app.post("/runs/{run_id}/cancel", status_code=202)
def cancel(run_id: UUID, owner: Owner) -> dict:
    runs.cancel(str(run_id), owner)
    return runs.read(str(run_id), owner)
