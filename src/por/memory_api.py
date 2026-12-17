"""User-facing management of the two long-term memory files."""

import asyncio
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import Path as PathParam
from pydantic import BaseModel, ConfigDict, Field

from por.auth import trusted_owner
from por.config import Settings
from por.workspace import NotFound, VersionConflict, Workspace, WorkspaceError

router = APIRouter(prefix="/memory", tags=["memory"])
Owner = Annotated[str, Depends(trusted_owner)]
MemoryName = Annotated[str, PathParam(pattern="^(profile|progress)$")]
Version = Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")]

LABELS: dict[str, tuple[str, str]] = {
    "profile": ("用户画像", "profile.md"),
    "progress": ("学习与项目进展", "progress.md"),
}


class MemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(max_length=200_000)
    expected_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def _space(owner: str):
    return Workspace.get(Settings.from_env()).user(owner)


def _limit(settings: Settings, name: str) -> int:
    return (
        settings.memory_profile_chars
        if name == "profile"
        else settings.memory_progress_chars
    )


def _iso(timestamp: int | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


def _item(name: str, content: str, version: str | None, updated_at: int | None) -> dict:
    label, file_name = LABELS[name]
    return {
        "name": name,
        "label": label,
        "fileName": file_name,
        "content": content,
        "version": version,
        "updated_at": _iso(updated_at),
    }


@router.get("/files")
async def list_files(owner: Owner) -> dict:
    space = _space(owner)
    try:
        snapshot = await asyncio.to_thread(space.memory)
    except WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "items": [
            _item(name, snapshot[name]["text"], snapshot[name]["version"], snapshot[name]["updated_at"])
            for name in ("profile", "progress")
        ]
    }


@router.put("/files/{name}")
async def put_file(name: MemoryName, body: MemoryInput, owner: Owner) -> dict:
    settings = Settings.from_env()
    limit = _limit(settings, name)
    if len(body.content) > limit:
        raise HTTPException(
            422,
            f"记忆内容超出长度上限（{len(body.content)} / {limit} 字符），已保留旧文件。",
        )
    space = Workspace.get(settings).user(owner)
    try:
        async with space.writing():
            result = await asyncio.to_thread(
                space.write_memory, name, body.content, body.expected_version
            )
    except VersionConflict as exc:
        raise HTTPException(
            409, "记忆文件已被其他操作更新（版本冲突），请重新加载最新内容后再保存。"
        ) from exc
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc
    updated_at = int((space.root / f"memory/{LABELS[name][1]}").stat().st_mtime)
    return _item(name, body.content, result["version"], updated_at)


@router.delete("/files/{name}")
async def delete_file(name: MemoryName, version: Version, owner: Owner) -> dict:
    space = _space(owner)
    try:
        async with space.writing():
            result = await asyncio.to_thread(space.clear_memory, name, version)
    except VersionConflict as exc:
        raise HTTPException(
            409, "记忆文件已被其他操作更新（版本冲突），请重新加载后再清除。"
        ) from exc
    except NotFound as exc:
        raise HTTPException(404, "该记忆文件当前为空或不存在。") from exc
    except WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc
    updated_at = int((space.root / f"memory/{LABELS[name][1]}").stat().st_mtime)
    return _item(name, "", result["version"], updated_at)
