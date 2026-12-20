"""Real Docling/BGE-M3/Milvus integration; opt in with POR_TEST_RAG=1."""

import io
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from por.config import Settings
from por.data_platform.documents import DocumentFields, KnowledgeDocuments
from por.rag import service
from por.rag.milvus import index

pytestmark = pytest.mark.skipif(
    not os.environ.get("POR_TEST_DATABASE_URL") or not os.environ.get("POR_TEST_RAG"),
    reason="requires PostgreSQL, Milvus, BGE-M3 and POR_TEST_RAG=1",
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def library(monkeypatch, tmp_path):
    url = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = f"growagent_rag_test_{uuid4().hex[:12]}"
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    database = url.set(database=name).render_as_string(hide_password=False)
    monkeypatch.setenv("POR_DATABASE_URL", database)
    monkeypatch.setenv("POR_WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("POR_ENABLE_RAG", "true")
    settings = Settings.from_env()
    try:
        index(settings).connect().list_collections()
    except Exception as exc:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()
        pytest.skip(f"Milvus is unavailable: {type(exc).__name__}")
    if not Path(settings.rag_embedding_path).exists():
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()
        pytest.skip("BGE-M3 model is not downloaded")
    try:
        yield settings, KnowledgeDocuments.from_env(settings), database
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def test_real_ingest_hybrid_search_read_and_delete(library):
    settings, documents, _ = library
    alice = "rag_alice_" + uuid4().hex[:8]
    bob = "rag_bob_" + uuid4().hex[:8]
    content = (
        "# 项目文档\n\n## 已确认方案\n\n使用 MySQL 唯一键和本地事务保证事件幂等入库。\n"
        "\n## 待验证事项\n\n异常重投场景仍需验证。\n"
    ).encode()
    result = documents.ingest(
        io.BytesIO(content),
        "project.md",
        DocumentFields(title="项目文档"),
        user_id=alice,
    )
    info = service.process_document(
        settings, alice, result["document_id"], library=documents
    )
    assert info["status"]["status"] == "ready"
    assert info["chunks"] >= 2

    outcome = service.search_documents(
        settings, alice, "事件幂等如何实现？", library=documents
    )
    assert outcome["results"]
    top = outcome["results"][0]
    assert top["document_id"] == result["document_id"]
    assert "MySQL" in top["text"]
    assert top["locator"]["section"] in ("项目文档", "已确认方案")

    chunk = service.read_document(
        settings, alice, result["document_id"], chunk_id=top["chunk_id"], library=documents
    )
    assert "唯一键" in chunk["text"]

    isolated = service.search_documents(
        settings, bob, "事件幂等如何实现？", library=documents
    )
    assert all(row["document_id"] != result["document_id"] for row in isolated["results"])

    documents.delete(alice, result["document_id"])
    after = service.search_documents(
        settings, alice, "事件幂等如何实现？", library=documents
    )
    assert all(row["document_id"] != result["document_id"] for row in after["results"])
    with pytest.raises(Exception):
        documents.get(alice, result["document_id"])

    reprocess = documents.ingest(
        io.BytesIO(content),
        "project.md",
        DocumentFields(title="项目文档"),
        user_id=alice,
    )
    assert reprocess["duplicate"] is False
    service.process_document(
        settings, alice, reprocess["document_id"], library=documents
    )
    again = service.search_documents(
        settings, alice, "事件幂等如何实现？", library=documents
    )
    assert again["results"][0]["document_id"] == reprocess["document_id"]
    assert json.dumps(again["results"][0]["locator"], ensure_ascii=False)
