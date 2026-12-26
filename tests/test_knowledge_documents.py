"""Personal knowledge assets: ownership, de-duplication, storage and processing."""

import json
import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from por.api import app
from por.db import engine
from por.rag import service

pytestmark = pytest.mark.skipif(
    not os.environ.get("POR_TEST_DATABASE_URL"),
    reason="requires a PostgreSQL test server",
)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
ORIGINALS = DATA / "knowledge" / "public_opinion"
COLLECTION = "/knowledge/documents"
ALICE = {"Authorization": "Bearer alice-knowledge-test-token"}
BOB = {"Authorization": "Bearer bob-knowledge-test-token"}


def fake_process(settings, user_id, document_id, *, library=None):
    library.save_processed(
        user_id,
        document_id,
        "解析后的个人资料正文",
        [
            {
                "chunk_id": f"{document_id}-0000-test",
                "chunk_index": 0,
                "text": "解析后的个人资料正文",
                "token_count": 6,
                "locator": {"file_types": "txt", "spans": []},
            }
        ],
    )


@pytest.fixture
def library(monkeypatch, tmp_path):
    url = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = f"growagent_knowledge_test_{uuid4().hex[:12]}"
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    monkeypatch.setenv(
        "POR_DATABASE_URL", url.set(database=name).render_as_string(hide_password=False)
    )
    monkeypatch.setenv(
        "POR_API_TOKENS",
        json.dumps(
            {
                "alice": ALICE["Authorization"][7:],
                "bob": BOB["Authorization"][7:],
            }
        ),
    )
    monkeypatch.delenv("POR_KNOWLEDGE_MAX_BYTES", raising=False)
    monkeypatch.setenv("POR_KNOWLEDGE_STORAGE_DIR", str(tmp_path / "seed"))
    monkeypatch.setenv("POR_WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("POR_ENABLE_RAG", "true")
    monkeypatch.setattr(service, "process_document", fake_process)
    db = engine()
    try:
        with TestClient(app, headers=ALICE, raise_server_exceptions=False) as client:
            yield client, db, tmp_path / "workspace"
    finally:
        db.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def manifest() -> list[dict]:
    return [
        json.loads(line)
        for line in (DATA / "metadata" / "documents.jsonl").read_bytes().splitlines()
    ]


def run_import(data: Path = DATA) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "import_knowledge.py"),
            "--data-dir",
            str(data),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        env={**os.environ, "PYTHONUTF8": "1"},
    )


def upload(client, name: str, content: bytes, headers=None, **fields):
    return client.post(
        COLLECTION,
        data=fields,
        files={"file": (name, content)},
        headers=headers,
    )


def test_originals_without_rag_never_touch_the_index(library, monkeypatch):
    client, _, _ = library
    monkeypatch.setenv("POR_ENABLE_RAG", "false")

    def forbidden(*args, **kwargs):
        pytest.fail("disabled RAG must not process or delete vectors")

    monkeypatch.setattr(service, "process_document", forbidden)
    monkeypatch.setattr(service, "delete_document_index", forbidden)
    assert not client.get("/capabilities").json()["retrieval"]["personal"]
    result = upload(client, "notes.txt", b"synthetic notes")
    assert result.status_code == 201
    assert result.json()["document"]["processing_status"] == "pending"
    path = f"{COLLECTION}/{result.json()['document_id']}"
    assert client.get(path + "/file").content == b"synthetic notes"
    assert client.post(path + "/reprocess").status_code == 503
    assert client.delete(path).status_code == 204


def test_import_frozen_seed_corpus_twice(library):
    client, db, _ = library
    first = run_import()
    assert first.returncode == 0, first.stderr
    assert first.stdout.strip() == "total=162 imported=162 duplicates=0 failed=0"
    second = run_import()
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == "total=162 imported=0 duplicates=162 failed=0"
    with db.connect() as conn:
        rows = (
            conn.execute(text("SELECT * FROM por_app.knowledge_documents"))
            .mappings()
            .all()
        )
    assert len(rows) == 162
    assert all(row["is_seed"] and row["user_id"] is None for row in rows)
    expected = {row["doc_id"]: row for row in manifest()}
    assert {row["document_id"] for row in rows} == expected.keys()
    assert Counter(row["category"] for row in rows) == {
        "product_docs": 34,
        "historical_cases": 64,
        "pr_playbooks": 20,
        "compliance": 28,
        "faq": 16,
    }
    # Seed documents stay protected from the personal API.
    first_id = rows[0]["document_id"]
    assert client.get(f"{COLLECTION}/{first_id}").status_code == 404
    assert client.get(COLLECTION).json()["total"] == 0


def test_personal_upload_dedupe_and_user_isolation(library):
    client, db, workspace = library
    content = b"# Personal note\nSQL join practice.\n"
    created = upload(client, "notes.md", content)
    assert created.status_code == 201, created.text
    document = created.json()["document"]
    assert document["user_id"] == "alice"
    assert document["processing_status"] == "ready"
    assert document["chunk_count"] == 1
    assert document["sha256"] == sha256(content).hexdigest()
    path = workspace / "users" / "alice" / "documents" / document["storage_path"]
    assert path.read_bytes() == content
    assert client.get(f"{COLLECTION}/{document['document_id']}/file").content == content

    duplicate = upload(client, "renamed.md", content)
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    assert duplicate.json()["document_id"] == document["document_id"]
    assert len(list(path.parent.iterdir())) == 1

    bob = upload(client, "notes.md", content, headers=BOB)
    assert bob.status_code == 201, bob.text
    assert bob.json()["document_id"] != document["document_id"]
    assert bob.json()["document"]["user_id"] == "bob"
    assert len(list(path.parent.iterdir())) == 1

    assert client.get(COLLECTION).json()["total"] == 1
    bob_list = client.get(COLLECTION, headers=BOB).json()
    assert bob_list["total"] == 1 and bob_list["items"][0]["user_id"] == "bob"
    for method in ("get",):
        assert (
            getattr(client, method)(
                f"{COLLECTION}/{document['document_id']}", headers=BOB
            ).status_code
            == 404
        )
    assert (
        client.get(
            f"{COLLECTION}/{document['document_id']}/file", headers=BOB
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"{COLLECTION}/{document['document_id']}", headers=BOB
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"{COLLECTION}/{document['document_id']}/reprocess", headers=BOB
        ).status_code
        == 404
    )

    assert client.delete(f"{COLLECTION}/{document['document_id']}").status_code == 204
    assert not path.exists()
    assert client.get(f"{COLLECTION}/{document['document_id']}").status_code == 404
    assert client.get(COLLECTION, headers=BOB).json()["total"] == 1


def test_concurrent_duplicate_uploads_share_one_record_and_file(library):
    client, _, workspace = library
    callers = Barrier(8)

    def send(index: int):
        callers.wait(timeout=10)
        return upload(client, f"report-{index}.txt", b"concurrent personal input")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(send, range(8)))
    assert Counter(result.status_code for result in results) == {201: 1, 200: 7}
    assert sum(result.json()["duplicate"] for result in results) == 7
    assert len({result.json()["document_id"] for result in results}) == 1
    files = list((workspace / "users" / "alice" / "documents").iterdir())
    assert len(files) == 1


def test_reprocess_and_failed_status(library, monkeypatch):
    client, _, _ = library
    created = upload(client, "retry.txt", b"retry me").json()["document"]
    document_id = created["document_id"]

    def fail(settings, user_id, document_id, *, library=None):
        library.mark_failed(
            user_id, document_id, "DocumentProcessingError: embedding failed"
        )
        raise service.DocumentProcessingError("embedding failed")

    monkeypatch.setattr(service, "process_document", fail)
    retried = client.post(f"{COLLECTION}/{document_id}/reprocess")
    assert retried.status_code == 200
    assert retried.json()["processing_status"] == "failed"
    assert "embedding failed" in retried.json()["processing_error"]
    status = client.get(f"{COLLECTION}/{document_id}/status").json()
    assert status["status"] == "failed"

    monkeypatch.setattr(service, "process_document", fake_process)
    repaired = client.post(f"{COLLECTION}/{document_id}/reprocess")
    assert repaired.status_code == 200
    assert repaired.json()["processing_status"] == "ready"
    assert repaired.json()["chunk_count"] == 1


def test_rejects_invalid_uploads_and_cross_user_paths(library, monkeypatch):
    client, db, workspace = library
    monkeypatch.setenv("POR_KNOWLEDGE_MAX_BYTES", "64")
    for name, content, status in (
        ("item.csv", b"valid text", 422),
        ("item.png", b"\x89PNG\r\n\x1a\ninvalid", 422),
        ("item.pdf", b"%PDF-1.7\nwithout end marker", 422),
        ("item.json", b"{bad json}", 422),
        ("item.md", b"\xff", 422),
        ("item.txt", b"", 422),
        ("../item.txt", b"valid text", 422),
        ("item.txt", b"x" * 65, 413),
    ):
        result = upload(client, name, content)
        assert result.status_code == status, (name, result.text)
    assert client.get(COLLECTION).json()["total"] == 0

    original = upload(client, "safe.txt", b"valid text")
    assert original.status_code == 201, original.text
    document = original.json()["document"]
    with db.begin() as conn:
        conn.execute(
            text(
                "UPDATE por_app.knowledge_documents SET storage_path = '../external.txt'"
            )
        )
    target = workspace / "users" / "alice" / "external.txt"
    target.write_bytes(b"outside")
    url = f"{COLLECTION}/{document['document_id']}"
    assert client.get(f"{url}/file").status_code == 503
    assert target.read_bytes() == b"outside"


def test_cloud_queue_recovery_deletion_and_backfill(library, monkeypatch):
    from unittest.mock import Mock

    import numpy as np

    from por.data_platform.documents import (
        DocumentConflict,
        DocumentNotFound,
        KnowledgeDocuments,
    )
    from por.rag import embedding, milvus, worker

    pytest.importorskip("docling_core")
    c, db, _ = library
    monkeypatch.setenv("POR_ENABLE_RAG", "false")
    existing = c.post(
        COLLECTION, files={"file": ("old.txt", b"already uploaded")}
    ).json()["document_id"]
    monkeypatch.setenv("POR_ENABLE_RAG", "true")
    monkeypatch.setenv("POR_RAG_MODE", "cloud")
    lib = KnowledgeDocuments.from_env()
    assert not worker.once(lib)
    content = {"file": ("new.txt", b"new knowledge")}
    r = c.post(COLLECTION, files=content)
    doc = r.json()["document_id"]
    assert r.json()["document"]["processing_status"] == "pending"
    assert c.post(COLLECTION, files=content).json()["duplicate"]
    assert not lib.request_index("alice", doc)
    assert c.get(f"{COLLECTION}/{doc}", headers=BOB).status_code == 404
    first = worker.claim(lib)
    assert first["attempts"] == 1 and lib.status("alice", doc)["status"] == "processing"
    assert c.post(f"{COLLECTION}/{doc}/reprocess").status_code == 409
    idx = Mock()
    model = Mock()
    model.encode_documents.return_value = np.ones((1, 1024), np.float32)
    monkeypatch.setattr(milvus, "index", lambda s: idx)
    monkeypatch.setattr(embedding, "embedder", lambda s: model)
    idx.upsert_document.side_effect = RuntimeError("mock disconnect")
    assert worker.once(lib)
    with db.begin() as conn:
        assert conn.scalar(text("SELECT attempts FROM por_app.rag_jobs")) == 2
        conn.execute(text("UPDATE por_app.rag_jobs SET due=now()"))
    idx.upsert_document.side_effect = None
    assert worker.once(lib)
    assert lib.status("alice", doc)["status"] == "ready"
    assert model.encode_documents.call_count == 1
    assert not lib.request_index("alice", doc, backfill=True)
    assert lib.request_index("alice", existing, backfill=True)
    assert not lib.request_index("alice", existing, backfill=True)

    def remove(*args):
        lib.delete("alice", existing)

    idx.upsert_document.side_effect = remove
    assert worker.once(lib)
    with pytest.raises(DocumentNotFound):
        lib.get("alice", existing)
    assert worker.once(lib)
    idx.delete_document.assert_called_once_with("alice", existing)
    assert not worker.once(lib)
    assert lib.request_index("alice", doc)
    with pytest.raises(DocumentConflict):
        lib.save_processed("alice", doc, "old", [], generation=first["generation"])
    with db.begin() as guard:
        guard.execute(text("SELECT pg_advisory_xact_lock(hashtext('por-cloud-rag'))"))
        assert not worker.once(lib)
    with db.begin() as conn:
        conn.execute(text("UPDATE por_app.rag_jobs SET attempts=4"))
    assert worker.once(lib)
    assert lib.status("alice", doc)["status"] == "failed"
    assert (
        c.post(f"{COLLECTION}/{doc}/reprocess").json()["processing_status"] == "pending"
    )


def test_parsex_temp_ledger_and_orphan_processing_recovery(library, monkeypatch):
    from por.data_platform.documents import KnowledgeDocuments
    from por.rag import parsex, worker
    from por.rag.bailian import CloudError

    c, db, _ = library
    monkeypatch.setenv("POR_RAG_MODE", "cloud")
    monkeypatch.setenv("POR_RAG_COLLECTION", "ga_v4_unit_" + uuid4().hex[:8])
    monkeypatch.setenv("POR_RAG_MILVUS_URI", "https://fixture.invalid")
    monkeypatch.setenv("POR_RAG_MILVUS_TOKEN", "fixture-secret")
    monkeypatch.setenv("POR_ENABLE_RAG", "false")
    orphan = c.post(
        COLLECTION, files={"file": ("orphan.txt", b"orphan processing row")}
    ).json()["document_id"]
    monkeypatch.setenv("POR_ENABLE_RAG", "true")
    active = c.post(
        COLLECTION, files={"file": ("active.txt", b"active queued job")}
    ).json()["document_id"]
    lib = KnowledgeDocuments.from_env()
    job = worker.claim(lib)
    assert job and job["document_id"] == active
    worker._record_upload(lib, job, "file-data-unit")
    with db.connect() as conn:
        row = conn.execute(
            text(
                "SELECT cleaned_at IS NULL, attempts FROM por_app.rag_temp_files WHERE file_id='file-data-unit'"
            )
        ).one()
        assert row[0] and row[1] == 0
        assert (
            conn.scalar(
                text("SELECT file_id FROM por_app.rag_jobs WHERE document_id=:d"),
                {"d": active},
            )
            == "file-data-unit"
        )
    worker._record_cleanup(lib, job, "file-data-unit", "百炼临时文件清理暂不可用")
    with db.connect() as conn:
        row = conn.execute(
            text(
                "SELECT cleaned_at IS NULL, attempts, last_error FROM por_app.rag_temp_files WHERE file_id='file-data-unit'"
            )
        ).one()
        assert row[0] and row[1] == 1 and "清理暂不可用" in row[2]

    def fail_delete(file_id, settings):
        raise CloudError("百炼临时文件清理暂不可用")

    monkeypatch.setattr(parsex, "delete_file", fail_delete)
    with db.begin() as conn:
        conn.execute(text("UPDATE por_app.rag_temp_files SET due=now()"))
    assert worker.sweep_temp_files(lib) == 0
    with db.connect() as conn:
        assert (
            conn.scalar(
                text(
                    "SELECT attempts FROM por_app.rag_temp_files WHERE file_id='file-data-unit'"
                )
            )
            == 2
        )
        conn.execute(
            text("UPDATE por_app.rag_temp_files SET due=now() WHERE cleaned_at IS NULL")
        )
        conn.commit()
    monkeypatch.setattr(parsex, "delete_file", lambda file_id, settings: True)
    assert worker.sweep_temp_files(lib) == 1
    with db.connect() as conn:
        assert (
            conn.scalar(
                text(
                    "SELECT cleaned_at IS NOT NULL FROM por_app.rag_temp_files WHERE file_id='file-data-unit'"
                )
            )
            is True
        )
    with db.begin() as conn:
        conn.execute(
            text(
                "UPDATE por_app.knowledge_documents SET processing_status='processing' WHERE document_id=:d"
            ),
            {"d": orphan},
        )
    worker.recover_orphaned_processing(lib)
    status = lib.status("alice", orphan)
    assert status["status"] == "failed" and "重新处理" in status["error"]


def test_blank_image_fails_with_clear_error_and_keeps_original(library, monkeypatch):
    from io import BytesIO
    from unittest.mock import Mock

    from PIL import Image

    from por.data_platform.documents import KnowledgeDocuments
    from por.rag import milvus, worker

    c, db, _ = library
    monkeypatch.setenv("POR_RAG_MODE", "cloud")
    monkeypatch.setenv("POR_ENABLE_RAG", "true")
    lib = KnowledgeDocuments.from_env()
    buffer = BytesIO()
    Image.new("RGB", (320, 240), "white").save(buffer, format="PNG")
    data = buffer.getvalue()
    created = c.post(COLLECTION, files={"file": ("blank.png", data)})
    assert created.status_code == 201
    doc_id = created.json()["document_id"]
    assert created.json()["document"]["processing_status"] == "pending"
    idx = Mock()
    monkeypatch.setattr(milvus, "index", lambda settings: idx)
    assert worker.once(lib)
    status = lib.status("alice", doc_id)
    assert status["status"] == "failed"
    assert "空白" in status["error"]
    idx.upsert_document.assert_not_called()
    original = c.get(f"{COLLECTION}/{doc_id}/file")
    assert original.status_code == 200 and original.content == data
    retry = c.post(f"{COLLECTION}/{doc_id}/reprocess")
    assert retry.status_code == 200
    assert retry.json()["processing_status"] == "pending"
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM por_app.rag_jobs")) == 1
