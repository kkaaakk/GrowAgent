"""Knowledge import, upload and storage contracts on real PostgreSQL."""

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
from por.runs import engine

pytestmark = pytest.mark.skipif(
    not os.environ.get("POR_TEST_DATABASE_URL"),
    reason="requires a PostgreSQL test server",
)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
ORIGINALS = DATA / "knowledge" / "public_opinion"
COLLECTION = "/knowledge/documents"
AUTH = {"Authorization": "Bearer local-knowledge-test-token"}
FORM = {
    "title": "Calibration 100% complete",
    "category": "product_docs",
    "organization": "Example Enterprise",
    "data_origin": "synthetic",
    "metadata": '{"version":"1.0","event_tags":["pilot"]}',
}


@pytest.fixture
def library(monkeypatch, tmp_path):
    url = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = f"por_knowledge_test_{uuid4().hex[:12]}"
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    monkeypatch.setenv(
        "POR_DATABASE_URL", url.set(database=name).render_as_string(hide_password=False)
    )
    monkeypatch.setenv("POR_API_TOKENS", '{"local":"local-knowledge-test-token"}')
    monkeypatch.delenv("POR_KNOWLEDGE_MAX_BYTES", raising=False)
    storage = tmp_path / "originals"
    monkeypatch.setenv("POR_KNOWLEDGE_STORAGE_DIR", str(storage))
    db = engine()
    try:
        with TestClient(app, headers=AUTH, raise_server_exceptions=False) as client:
            yield client, db, storage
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
        timeout=90,
        env={**os.environ, "PYTHONUTF8": "1"},
    )


def upload(client, name: str, content: bytes, **fields):
    return client.post(COLLECTION, data=FORM | fields, files={"file": (name, content)})


def test_import_frozen_corpus_twice(library):
    client, db, storage = library
    first = run_import()
    assert first.returncode == 0, first.stderr
    assert first.stdout.strip() == "total=162 imported=162 duplicates=0 failed=0"
    files = set(storage.iterdir())
    second = run_import()
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == "total=162 imported=0 duplicates=162 failed=0"
    assert set(storage.iterdir()) == files

    expected = {row["doc_id"]: row for row in manifest()}
    with db.connect() as conn:
        rows = (
            conn.execute(text("SELECT * FROM por_app.knowledge_documents"))
            .mappings()
            .all()
        )
    assert len(rows) == len(files) == 162
    assert {row["document_id"] for row in rows} == expected.keys()
    assert Counter(row["category"] for row in rows) == {
        "product_docs": 34,
        "historical_cases": 64,
        "pr_playbooks": 20,
        "compliance": 28,
        "faq": 16,
    }
    assert Counter(row["file_type"] for row in rows) == {
        "md": 74,
        "json": 44,
        "pdf": 29,
        "png": 9,
        "txt": 6,
    }
    for row in rows:
        original = expected[row["document_id"]]
        assert row["metadata"] == original and row["is_seed"]
        for field in (
            "title",
            "category",
            "organization",
            "data_origin",
            "source_url",
            "file_type",
        ):
            assert row[field] == original[field]
        assert row["file_name"] == Path(original["file_path"]).name
        content = (storage / row["storage_path"]).read_bytes()
        assert row["sha256"] == original["sha256"] == sha256(content).hexdigest()
        assert row["file_size"] == len(content)
        assert content == (ORIGINALS / original["file_path"]).read_bytes()

    # Digests pin every locator to the unmodified benchmark at the migrated V1 commit.
    names = {Path(row["file_path"]).name for row in expected.values()}
    evidence_count = 0
    for split, size, digest in (
        ("dev", 30, "277aa4b9cbc671ec76d8922f01b5d8f6cc7a8d039cf1365f200cd772091d329a"),
        (
            "test",
            120,
            "9f5330952c2e06eb6705378ca3d56c2631302c2c364d56fcb274b41e560b6f75",
        ),
    ):
        benchmark = (DATA / "benchmark" / f"{split}.jsonl").read_bytes()
        assert sha256(benchmark).hexdigest() == digest
        questions = [json.loads(line) for line in benchmark.splitlines()]
        assert len(questions) == size
        for question in questions:
            assert set(question["excluded_doc_ids"]) <= expected.keys()
            assert set(question["expected_sources"]) <= names
            for evidence in question["gold_evidence"]:
                evidence_count += 1
                assert evidence["doc_id"] in expected
    assert evidence_count == 240
    row = rows[0]
    path = f"{COLLECTION}/{row['document_id']}"
    assert client.delete(path).status_code == 409
    assert (
        client.get(f"{path}/file").content
        == (storage / row["storage_path"]).read_bytes()
    )


def test_import_reports_id_hash_and_path_conflicts(library, tmp_path):
    client, _, storage = library
    data = tmp_path / "seed"
    folder = data / "knowledge" / "public_opinion"
    folder.mkdir(parents=True)
    metadata = data / "metadata"
    metadata.mkdir()
    listing = metadata / "documents.jsonl"
    contents = {
        "first.txt": b"first",
        "changed.txt": b"changed",
        "uploaded.txt": b"uploaded",
    }
    for name, content in contents.items():
        (folder / name).write_bytes(content)
    uploaded = upload(client, "runtime.txt", contents["uploaded.txt"])
    assert uploaded.status_code == 201, uploaded.text

    def row(document_id, name, content):
        return {
            **{
                key: FORM[key]
                for key in ("title", "category", "organization", "data_origin")
            },
            "doc_id": document_id,
            "file_path": name,
            "file_type": "txt",
            "sha256": sha256(content).hexdigest(),
        }

    seed = row("TEST1", "first.txt", contents["first.txt"])
    problems = [
        row("TEST1", "changed.txt", contents["changed.txt"]),
        row("TEST2", "uploaded.txt", contents["uploaded.txt"]),
        row("TEST3", "changed.txt", b"bad manifest hash"),
        row("TEST4", "../outside.txt", b"outside"),
    ]
    listing.write_text(
        "".join(f"{json.dumps(entry)}\n" for entry in [seed, *problems]),
        encoding="utf-8",
    )
    result = run_import(data)
    assert result.returncode == 1
    assert result.stdout.strip() == "total=5 imported=1 duplicates=0 failed=4"
    for reason in (
        "already has a different SHA-256",
        "seed requires ID TEST2",
        "SHA-256 mismatch",
        "Invalid source file path",
    ):
        assert reason in result.stderr
    assert client.get(f"{COLLECTION}/TEST1/file").content == contents["first.txt"]
    assert client.get(COLLECTION).json()["total"] == len(list(storage.iterdir())) == 2


def test_upload_download_filter_paginate_and_delete(library):
    client, _, storage = library
    assert TestClient(app).get(COLLECTION).status_code == 401
    sample_by_type = {row["file_type"]: row["file_path"] for row in manifest()}
    urls = []
    for file_type, original in sample_by_type.items():
        content = (ORIGINALS / original).read_bytes()
        result = upload(
            client,
            f"review.{file_type}",
            content,
            source_url="https://example.org/source",
        )
        assert result.status_code == 201, result.text
        url = result.headers["Location"]
        urls.append(url)
        document = result.json()["document"]
        assert not result.json()["duplicate"] and not document["is_seed"]
        assert client.get(url).json() == document
        assert document["metadata"] == {"version": "1.0", "event_tags": ["pilot"]}
        file = client.get(f"{url}/file")
        assert file.status_code == 200 and file.content == content
        assert file.headers["Content-Disposition"].endswith(f"review.{file_type}")

    repeat = upload(client, f"renamed.{file_type}", content, title="Other title")
    assert repeat.status_code == 200
    assert repeat.json() == {**result.json(), "duplicate": True}
    assert len(list(storage.iterdir())) == 5
    another = upload(
        client, "review.txt", b"same name, different bytes", category="faq"
    )
    assert another.status_code == 201
    query = {
        "title": "100% COMPLETE",
        "organization": "enterprise",
        "category": "product_docs",
        "data_origin": "synthetic",
        "page_size": 3,
    }
    page1 = client.get(COLLECTION, params=query).json()
    page2 = client.get(COLLECTION, params={**query, "page": 2}).json()
    assert page1["total"] == page2["total"] == 5
    assert len(page1["items"]) == 3 and len(page2["items"]) == 2
    assert {
        f"{COLLECTION}/{item['document_id']}"
        for item in page1["items"] + page2["items"]
    } == set(urls)
    assert client.get(COLLECTION, params={"title": "_"}).json()["total"] == 0
    assert client.get(COLLECTION, params={**query, "page": 3}).json()["items"] == []
    assert client.get(COLLECTION, params={"page_size": 101}).status_code == 422

    path = storage / document["storage_path"]
    assert client.delete(url).status_code == 204
    assert not path.exists()
    assert client.get(url).status_code == client.get(f"{url}/file").status_code == 404


def test_concurrent_duplicate_uploads_share_one_record_and_file(library):
    client, _, storage = library
    callers = Barrier(8)

    def send(index: int):
        callers.wait(timeout=10)
        return upload(client, f"report-{index}.txt", b"concurrent input")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(send, range(8)))
    assert Counter(result.status_code for result in results) == {201: 1, 200: 7}
    assert sum(result.json()["duplicate"] for result in results) == 7
    assert len({result.json()["document_id"] for result in results}) == 1
    assert client.get(COLLECTION).json()["total"] == len(list(storage.iterdir())) == 1


def test_rejects_invalid_uploads_and_nonlocal_storage_path(library, monkeypatch):
    client, db, storage = library
    monkeypatch.setenv("POR_KNOWLEDGE_MAX_BYTES", "64")
    for name, content, fields, status in (
        ("item.csv", b"valid text", {}, 422),
        ("item.png", b"\x89PNG\r\n\x1a\ninvalid", {}, 422),
        ("item.pdf", b"%PDF-1.7\nwithout end marker", {}, 422),
        ("item.json", b"{bad json}", {}, 422),
        ("item.md", b"\xff", {}, 422),
        ("item.txt", b"", {}, 422),
        ("../item.txt", b"valid text", {}, 422),
        ("item.txt", b"x" * 65, {}, 413),
        ("item.txt", b"valid text", {"title": " "}, 422),
        ("item.txt", b"valid text", {"metadata": "[]"}, 422),
        ("item.txt", b"valid text", {"metadata": r'{"bad":"\u0000"}'}, 422),
        ("item.txt", b"valid text", {"source_url": "file:///secret"}, 422),
    ):
        result = upload(client, name, content, **fields)
        assert result.status_code == status, result.text
    assert client.get(COLLECTION).json()["total"] == 0
    assert not storage.exists()

    original = upload(client, "safe.txt", b"valid text")
    assert original.status_code == 201, original.text
    with db.begin() as conn:
        conn.execute(
            text(
                "UPDATE por_app.knowledge_documents SET storage_path = '../external.txt'"
            )
        )
    target = storage.parent / "external.txt"
    target.write_bytes(b"outside")
    url = original.headers["Location"]
    assert client.get(f"{url}/file").status_code == 503
    assert client.delete(url).status_code == 503
    assert client.get(url).status_code == 200 and target.read_bytes() == b"outside"


def test_io_and_deferred_database_failures_preserve_consistency(library, monkeypatch):
    client, db, storage = library
    invalid_root = storage.parent / "file-as-directory"
    invalid_root.write_bytes(b"keep me")
    with monkeypatch.context() as config:
        config.setenv("POR_KNOWLEDGE_STORAGE_DIR", str(invalid_root))
        failed = upload(client, "disk-failed.txt", b"file write fails")
        assert failed.status_code == 503, failed.text
    assert client.get(COLLECTION).json()["total"] == 0
    assert invalid_root.read_bytes() == b"keep me"

    keep = upload(client, "keep.txt", b"already committed")
    assert keep.status_code == 201, keep.text
    retained = set(storage.iterdir())
    with db.begin() as conn:
        conn.execute(
            text("""
            CREATE FUNCTION por_app.fail_knowledge_commit() RETURNS TRIGGER LANGUAGE plpgsql AS $$
            BEGIN
                RAISE check_violation USING MESSAGE = 'forced deferred failure';
            END;
            $$
        """)
        )
        conn.execute(
            text("""
            CREATE CONSTRAINT TRIGGER fail_knowledge_commit
            AFTER INSERT OR DELETE ON por_app.knowledge_documents
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            EXECUTE FUNCTION por_app.fail_knowledge_commit()
        """)
        )
    failed = upload(client, "db-failed.txt", b"database commit fails")
    assert failed.status_code == 500
    assert set(storage.iterdir()) == retained
    url = keep.headers["Location"]
    assert client.delete(url).status_code == 500
    assert set(storage.iterdir()) == retained
    assert client.get(f"{url}/file").content == b"already committed"
    assert client.get(COLLECTION).json()["total"] == 1
