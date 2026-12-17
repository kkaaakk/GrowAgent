"""Wiki metadata, index regeneration, versioning and user controls."""

import json

import pytest
from fastapi.testclient import TestClient

from por import wiki
from por.api import app
from por.config import Settings
from por.workspace import Workspace

ALICE = {"Authorization": "Bearer alice-wiki-test-token-0001"}
BOB = {"Authorization": "Bearer bob-wiki-test-token-00002"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "POR_API_TOKENS",
        json.dumps(
            {
                "alice": ALICE["Authorization"][7:],
                "bob": BOB["Authorization"][7:],
            }
        ),
    )
    monkeypatch.setenv("POR_WORKSPACE_DIR", str(tmp_path / "workspace"))
    with TestClient(app, headers=ALICE) as value:
        yield value


def page(title="PulseFlow 设计", tags=("[Kafka]",), summary="事件幂等"):
    tag_text = ", ".join(tag.strip("[]") for tag in tags)
    return (
        "---\n"
        f"title: {title}\n"
        f"summary: {summary}\n"
        f"tags: [{tag_text}]\n"
        "created_at: 2020-01-01\n"
        "sources:\n"
        "  - session_id: fabricated\n"
        "---\n\n"
        "# PulseFlow 设计\n\n使用 MySQL 唯一键保证幂等。\n"
    )


def test_wiki_create_read_update_delete_and_index(client):
    created = client.put("/wiki/pages/projects/pulseflow.md", json={"content": page()})
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["path"] == "projects/pulseflow.md"
    assert body["index"]["pages"] == 1
    read = client.get("/wiki/pages/projects/pulseflow.md").json()
    assert read["metadata"]["title"] == "PulseFlow 设计"
    assert read["metadata"]["tags"] == ["Kafka"]
    assert "2020-01-01" not in read["content"]
    assert "fabricated" not in read["content"]
    listed = client.get("/wiki/pages").json()
    assert listed["total"] == 1 and listed["items"][0]["title"] == "PulseFlow 设计"
    index = client.get("/wiki/index").json()["content"]
    assert "projects/pulseflow.md" in index

    conflict = client.put(
        "/wiki/pages/projects/pulseflow.md",
        json={"content": page(title="新标题")},
    )
    assert conflict.status_code == 409
    updated = client.put(
        "/wiki/pages/projects/pulseflow.md",
        json={"content": page(title="新标题"), "expected_version": read["version"]},
    )
    assert updated.status_code == 200, updated.text
    current = client.get("/wiki/pages/projects/pulseflow.md").json()
    assert current["metadata"]["title"] == "新标题"
    assert current["metadata"]["created_at"] == read["metadata"]["created_at"]

    assert client.delete("/wiki/pages/projects/pulseflow.md").status_code == 422
    assert (
        client.delete(
            "/wiki/pages/projects/pulseflow.md",
            params={"version": current["version"]},
        ).status_code
        == 200
    )
    assert client.get("/wiki/pages/projects/pulseflow.md").status_code == 404
    assert client.get("/wiki/pages").json()["total"] == 0


def test_wiki_isolation_settings_and_index_protection(client):
    assert client.put("/wiki/pages/index.md", json={"content": "x"}).status_code == 422
    assert client.get("/wiki/settings").json() == {"wiki_auto_save": True}
    off = client.put("/wiki/settings", json={"auto_save": False})
    assert off.status_code == 200 and off.json()["wiki_auto_save"] is False
    assert client.get("/wiki/settings").json()["wiki_auto_save"] is False
    assert client.put("/wiki/settings", json={"auto_save": "no"}).status_code == 422

    created = client.put(
        "/wiki/pages/learning/notes.md", json={"content": page(title="学习笔记")}
    )
    assert created.status_code == 200
    assert client.get("/wiki/pages/learning/notes.md", headers=BOB).status_code == 404
    assert client.get("/wiki/pages", headers=BOB).json()["total"] == 0
    assert client.put(
        "/wiki/pages/learning/notes.md",
        json={"content": page(title="Bob"), "expected_version": created.json()["version"]},
        headers=BOB,
    ).status_code == 404


def test_index_can_be_regenerated_and_tolerates_invalid_pages(tmp_path):
    settings = Settings(
        provider="dashscope", model="fixture", workspace_dir=str(tmp_path)
    )
    space = Workspace.get(settings).user("alice")
    first = wiki.save_page(space, "learning/one.md", page(title="页面一"), None)
    assert first["index"]["pages"] == 1
    (space.root / "wiki" / "index.md").unlink()
    (space.root / "wiki" / "learning" / "broken.md").write_text(
        "---\ntitle: [broken\n---\nbody", encoding="utf8"
    )
    rebuilt = wiki.refresh_index(space)
    assert rebuilt["pages"] == 2
    assert rebuilt["invalid"] == ["learning/broken.md"]
    content = (space.root / "wiki" / "index.md").read_text(encoding="utf8")
    assert "page" not in content and "learning/one.md" in content
    assert "broken.md" in content
