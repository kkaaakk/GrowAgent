"""User-facing Wiki management API built on the workspace service."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from por import wiki
from por.auth import trusted_owner
from por.config import Settings
from por.workspace import (
    FileExists,
    NotFound,
    VersionConflict,
    Workspace,
    WorkspaceError,
)

router = APIRouter(prefix="/wiki", tags=["wiki"])
Owner = Annotated[str, Depends(trusted_owner)]
Version = Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")]


class PageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=200000)
    expected_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto_save: bool = Field(strict=True)


def space(owner: Owner):
    return Workspace.get(Settings.from_env()).user(owner)


def _error(exc: Exception):
    if isinstance(exc, NotFound):
        return HTTPException(404, str(exc))
    if isinstance(exc, (FileExists, VersionConflict)):
        return HTTPException(409, str(exc))
    if isinstance(exc, (wiki.WikiPathError, wiki.WikiMetadataError)):
        return HTTPException(422, str(exc))
    if isinstance(exc, WorkspaceError):
        return HTTPException(400, str(exc))
    raise exc


@router.get("/pages")
async def list_pages(owner: Owner) -> dict:
    try:
        return wiki.list_pages(space(owner))
    except WorkspaceError as exc:
        raise _error(exc) from exc


@router.get("/index")
async def read_index(owner: Owner) -> dict:
    try:
        return space(owner).read("wiki/index.md")
    except NotFound as exc:
        raise HTTPException(404, "The Wiki index does not exist yet.") from exc
    except WorkspaceError as exc:
        raise _error(exc) from exc


@router.get("/settings")
async def get_settings(owner: Owner) -> dict:
    try:
        return wiki.get_settings(space(owner))
    except WorkspaceError as exc:
        raise _error(exc) from exc


@router.put("/settings")
async def put_settings(body: SettingsInput, owner: Owner) -> dict:
    try:
        return wiki.set_settings(space(owner), body.auto_save)
    except WorkspaceError as exc:
        raise _error(exc) from exc


@router.get("/pages/{path:path}")
async def read_page(path: str, owner: Owner) -> dict:
    try:
        return wiki.read_page(space(owner), path)
    except (WorkspaceError, ValueError) as exc:
        raise _error(exc) from exc


@router.put("/pages/{path:path}")
async def put_page(path: str, body: PageInput, owner: Owner) -> dict:
    user_space = space(owner)
    try:
        async with user_space.writing():
            return await asyncio.to_thread(
                wiki.save_page,
                user_space,
                path,
                body.content,
                body.expected_version,
            )
    except (WorkspaceError, ValueError) as exc:
        raise _error(exc) from exc


@router.delete("/pages/{path:path}")
async def delete_page(path: str, version: Version, owner: Owner) -> dict:
    user_space = space(owner)
    try:
        async with user_space.writing():
            return await asyncio.to_thread(
                wiki.delete_page, user_space, path, version
            )
    except (WorkspaceError, ValueError) as exc:
        raise _error(exc) from exc
