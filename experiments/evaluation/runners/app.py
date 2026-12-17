"""Shared helpers to run real GrowAgent HTTP runs in an isolated workspace."""

from __future__ import annotations

import json
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from experiments.evaluation import common


def ensure_database(url: str) -> None:
    parsed = make_url(url)
    if not parsed.database:
        raise ValueError("Database URL must include a database name.")
    admin = create_engine(
        parsed.set(drivername="postgresql+psycopg", database="postgres"),
        isolation_level="AUTOCOMMIT",
    )
    try:
        with admin.connect() as connection:
            exists = connection.scalar(
                text("select 1 from pg_database where datname=:name"),
                {"name": parsed.database},
            )
            if not exists:
                connection.execute(text(f'CREATE DATABASE "{parsed.database}"'))
    finally:
        admin.dispose()


def parse_frames(response) -> list[tuple[str, dict]]:
    frames = []
    for block in response.text.strip().split("\n\n"):
        lines = block.splitlines()
        event = next((line[7:] for line in lines if line.startswith("event: ")), None)
        data = next((line[6:] for line in lines if line.startswith("data: ")), None)
        if event and data:
            frames.append((event, json.loads(data)))
    return frames


def tool_events(frames: list[tuple[str, dict]]) -> list[dict]:
    return [
        data
        for event, data in frames
        if event == "tool" and data.get("status") in ("returned", "failed")
    ]


def agent_events(frames: list[tuple[str, dict]]) -> list[dict]:
    return [data for event, data in frames if event == "agent"]


class FrozenMemory:
    """Replace FileMemory.update so both Wiki groups share a frozen Memory snapshot."""

    def __init__(self, inner):
        self.inner = inner

    async def load(self, run, message=None):
        return await self.inner.load(run, message)

    async def update(self, run, message, answer, history, stats):
        stats["update"] = {"status": "frozen", "calls": 0, "ms": 0}


class AppHandle:
    def __init__(self, client, app, user, token, settings, workspace_root):
        self.client = client
        self.app = app
        self.user = user
        self.token = token
        self.settings = settings
        self.workspace_root = Path(workspace_root)

    @property
    def headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def space(self, user: str | None = None):
        from por.workspace import Workspace

        return Workspace.get(self.settings).user(user or self.user)

    def create_session(self) -> str:
        response = self.client.post("/sessions", headers=self.headers)
        if response.status_code != 201:
            raise RuntimeError(f"session create failed: {response.status_code} {response.text[:300]}")
        return response.json()["session_id"]

    def seed_session(self, session_id: str, items: list[dict], *, summary: str = "", boundary: int = 0) -> None:
        from por.sessions import sdk_session

        async def run():
            async with self.app.state.store.engine.begin() as connection:
                if items:
                    await sdk_session(connection, session_id).add_items(items)
                await connection.execute(
                    text(
                        "update por_app.growth_sessions set summary=:summary, "
                        "boundary=:boundary where session_id=:sid"
                    ),
                    {"summary": summary, "boundary": boundary, "sid": session_id},
                )

        self.client.portal.call(run)

    def chat(self, session_id: str, message: str) -> dict:
        started = time.perf_counter()
        response = self.client.post(
            "/chat",
            headers=self.headers,
            json={
                "session_id": session_id,
                "request_id": str(uuid4()),
                "message": message,
                "stream": True,
            },
        )
        wall_ms = round((time.perf_counter() - started) * 1000, 2)
        if response.status_code != 200:
            return {
                "ok": False,
                "status": response.status_code,
                "error": response.text[:1000],
                "frames": [],
                "events": [],
                "tool_calls": [],
                "result": {},
                "wall_ms": wall_ms,
            }
        frames = parse_frames(response)
        if not frames or frames[-1][0] not in ("done", "error"):
            return {
                "ok": False,
                "status": "invalid_stream",
                "error": response.text[-1000:],
                "frames": frames,
                "events": [],
                "tool_calls": [],
                "result": {},
                "wall_ms": wall_ms,
            }
        done_event, payload = frames[-1]
        if done_event == "error":
            return {
                "ok": False,
                "status": "error",
                "error": payload,
                "frames": frames,
                "events": [data for event, data in frames if event in ("agent", "tool")],
                "tool_calls": tool_events(frames),
                "result": payload if isinstance(payload, dict) else {},
                "wall_ms": wall_ms,
            }
        return {
            "ok": True,
            "status": payload.get("status"),
            "error": None,
            "frames": frames,
            "events": [data for event, data in frames if event in ("agent", "tool")],
            "tool_calls": tool_events(frames),
            "agent_events": agent_events(frames),
            "result": payload,
            "wall_ms": wall_ms,
        }


@contextmanager
def experiment_app(
    *,
    user: str,
    env: dict,
    database_url: str,
    workspace_dir: Path,
    frozen_memory: bool = False,
    prepare=None,
):
    ensure_database(database_url)
    workspace_dir = Path(workspace_dir)
    workspace_dir.mkdir(parents=True, exist_ok=True)
    token = "phase04-" + uuid4().hex
    values = {
        **env,
        "POR_DATABASE_URL": database_url,
        "POR_WORKSPACE_DIR": str(workspace_dir),
        "POR_API_TOKENS": json.dumps({user: token}),
    }
    previous = common.env_guard(**values)
    try:
        from fastapi.testclient import TestClient

        from por.api import app
        from por.config import Settings
        from por.memory import FileMemory

        if prepare is not None:
            prepare()
        with TestClient(
            app,
            headers={"Authorization": f"Bearer {token}"},
            raise_server_exceptions=False,
        ) as client:
            if frozen_memory:
                app.state.memory = FrozenMemory(FileMemory())
            handle = AppHandle(client, app, user, token, Settings.from_env(), workspace_dir)
            yield handle
    finally:
        common.env_restore(previous)


DEFAULT_ENV = {
    "POR_ENABLE_MEMORY": "true",
    "POR_ENABLE_TAVILY": "false",
    "POR_ENABLE_RAG": "true",
    "POR_WIKI_AUTO_SAVE": "false",
    "POR_RECENT_TURNS": "4",
    "POR_SUMMARY_THRESHOLD_CHARS": "12000",
    "POR_L1_ENABLED": "true",
    "POR_EVIDENCE_PREVIEW_CHARS": "360",
    "POR_REQUEST_TIMEOUT_SECONDS": "120",
}


def reset_workspace(
    handle: AppHandle,
    *,
    initial_memory: dict,
    wiki_auto_save: bool,
    clear_wiki: bool = True,
    clear_memory: bool = True,
) -> None:
    space = handle.space()
    space.ensure()
    if clear_wiki:
        wiki_root = space.root / "wiki"
        for path in sorted(wiki_root.rglob("*"), reverse=True):
            if path.is_file() or path.is_symlink():
                path.unlink(missing_ok=True)
            elif path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
    if clear_memory:
        current = space.memory()
        space.replace_memory(
            initial_memory.get("profile", ""),
            initial_memory.get("progress", ""),
            {
                "profile": current["profile"]["version"],
                "progress": current["progress"]["version"],
            },
        )
    space.set_preferences({"wiki_auto_save": bool(wiki_auto_save)})


def upload_fixtures(
    handle: AppHandle,
    dataset_dir: Path,
    fixtures: list[dict],
    *,
    root: Path | None = None,
) -> list[dict]:
    uploaded = []
    base = Path(root) if root is not None else Path(dataset_dir) / "documents"
    for fixture in fixtures:
        path = base / fixture["path"]
        with path.open("rb") as stream:
            response = handle.client.post(
                "/knowledge/documents",
                headers=handle.headers,
                data={"title": fixture["title"]},
                files={"file": (path.name, stream.read())},
            )
        if response.status_code not in (200, 201):
            raise RuntimeError(
                f"upload failed {fixture['path']}: {response.status_code} {response.text[:300]}"
            )
        document = response.json()["document"]
        if document.get("processing_status") != "ready":
            reprocess = handle.client.post(
                f"/knowledge/documents/{document['document_id']}/reprocess",
                headers=handle.headers,
            )
            if reprocess.status_code not in (200, 201):
                raise RuntimeError(f"reprocess failed: {reprocess.status_code} {reprocess.text[:300]}")
            document = reprocess.json().get("document", document)
        uploaded.append(
            {
                "path": fixture["path"],
                "title": fixture["title"],
                "document_id": document["document_id"],
                "status": document.get("processing_status"),
                "chunks": document.get("chunk_count"),
                "duplicate": response.json().get("duplicate", False),
            }
        )
    return uploaded


def wiki_pages(handle: AppHandle) -> dict[str, str]:
    space = handle.space()
    wiki_root = space.root / "wiki"
    pages = {}
    if not wiki_root.is_dir():
        return pages
    for path in sorted(wiki_root.rglob("*.md")):
        relative = path.relative_to(wiki_root).as_posix()
        if relative == "index.md":
            continue
        pages[relative] = path.read_text(encoding="utf8")
    return pages


def usage_and_latency(result: dict, wall_ms: float, model_id: str) -> tuple[dict, dict, dict]:
    usage = result.get("usage") or {}
    tokens = common.decompose_usage(usage)
    cost = common.estimate_cost(tokens, model_id)
    memory_stats = usage.get("memory") or {}
    update = memory_stats.get("update") or {}
    update_ms = int(update.get("ms") or 0)
    elapsed_ms = result.get("elapsed_ms")
    full_ms = float(elapsed_ms if elapsed_ms is not None else wall_ms)
    receipts = usage.get("receipts") or []
    model_ms = sum(
        int(row.get("ms") or 0) for row in receipts if row.get("kind") == "model"
    )
    tool_ms = sum(
        int(row.get("ms") or 0) for row in receipts if row.get("kind") == "tool"
    )
    latency = {
        "wall_ms": wall_ms,
        "full_ms": round(full_ms, 2),
        "response_ms": round(max(0.0, full_ms - update_ms), 2),
        "memory_update_ms": update_ms,
        "model_ms": model_ms,
        "tool_ms": tool_ms,
        "receipt_count": len(receipts),
    }
    return tokens, cost, latency
