"""FastAPI surface for the shared knowledge platform."""

import json
import os
import re
from functools import lru_cache
from secrets import compare_digest
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import OperationalError

from por.config import ConfigurationError
from por.data_platform import api as knowledge_api
from por.data_platform.documents import DocumentError
from por.data_platform.storage import StorageError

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
