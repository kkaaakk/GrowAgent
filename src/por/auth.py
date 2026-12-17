"""Bearer identity shared by the chat and personal data routes."""

import json
import os
import re
from functools import lru_cache
from secrets import compare_digest

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from por.config import ConfigurationError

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
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    if credentials is not None:
        for owner, token in _tokens(os.environ.get("POR_API_TOKENS", "")).items():
            if compare_digest(credentials.credentials.encode(), token.encode()):
                return owner
    raise HTTPException(
        401, "Bearer authentication required.", headers={"WWW-Authenticate": "Bearer"}
    )
