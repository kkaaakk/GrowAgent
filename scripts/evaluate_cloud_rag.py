"""Opt-in, metered run on the frozen synthetic corpus and a fresh collection only."""

import argparse
import hashlib
import json
import os
import statistics
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from experiments.evaluation.metrics.retrieval import evaluate_question, summarize
from por.config import Settings
from por.data_platform.documents import DocumentFields, KnowledgeDocuments
from por.db import engine
from por.rag import worker
from por.rag.embedding import embedder
from por.rag.milvus import index
from por.rag.service import search_documents

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "experiments/evaluation/datasets/rag_v2"


def rows(name):
    return [
        json.loads(line)
        for line in (DATA / name).read_text(encoding="utf8").splitlines()
    ]


def evaluate(s, lib, folder):
    idx = index(s)
    if idx.connect().has_collection(idx.collection, timeout=s.rag_timeout):
        raise RuntimeError("Collection already exists")
    docs = {}
    names = {}
    owners = {}
    records = []
    timings = []
    model = embedder(s)
    start = time.perf_counter()
    try:
        client = idx.ensure_collection()
        for item in rows("documents_manifest.jsonl"):
            doc_start = time.perf_counter()
            tokens_before = model.total_tokens
            path = item["path"]
            source = DATA / "documents" / path
            assert source.resolve().is_relative_to((DATA / "documents").resolve())
            assert hashlib.sha256(source.read_bytes()).hexdigest() == item["sha256"]
            user = item["user_id"]
            with source.open("rb") as f:
                doc = lib.ingest(
                    f, source.name, DocumentFields(title=item["title"]), user_id=user
                )["document_id"]
            names[path] = doc
            owners[doc] = user
            while lib.status(user, doc)["status"] in ("pending", "processing"):
                if not worker.once(lib):
                    time.sleep(1)
            docs[path] = lib.status(user, doc)
            docs[path].update(
                elapsed_ms=round(1000 * (time.perf_counter() - doc_start), 2),
                tokens=model.total_tokens - tokens_before,
            )
            print(source.suffix, docs[path]["status"], flush=True)
        elapsed = time.perf_counter() - start
        written = model.total_tokens
        for q in rows("qa_v2.jsonl"):
            res = search_documents(
                s, q["user_id"], q["question"], top_k=10, library=lib
            )
            hits = res["results"]
            metrics = evaluate_question(q, hits, [1, 3, 5, 10], names, owners)
            timings.append(res["latency_ms"])
            strict = None
            if q.get("expected_pages"):
                strict = False
                for hit in hits[:5]:
                    if hit["document_id"] not in [names[p] for p in q["gold_doc_ids"]]:
                        continue
                    docrow = lib.ready_documents(q["user_id"], [hit["document_id"]])[
                        hit["document_id"]
                    ]
                    for span in hit["locator"]["spans"]:
                        piece = docrow["parsed_text"][
                            span["char_start"] : span["char_end"]
                        ]
                        if span.get("page") in q["expected_pages"] and any(
                            "".join(e.split()) in "".join(piece.split())
                            for e in q["gold_evidence"]
                        ):
                            strict = True
            records.append(
                dict(
                    id=q["id"],
                    metrics=metrics,
                    strict_page=strict,
                    embedding_ms=res["embedding_ms"],
                    latency_ms=res["latency_ms"],
                    gold=q["gold_doc_ids"],
                    hits=[
                        (x["document_title"], x["locator"].get("pages")) for x in hits
                    ],
                )
            )
        summary = summarize(records, [1, 3, 5, 10])
        summary["query_tokens"] = model.total_tokens - written
        summary["query_embed_p95"] = sorted(x["embedding_ms"] for x in records)[-3]
        summary["doc_p50"] = statistics.median(
            d["elapsed_ms"] for d in docs.values() if d["status"] == "ready"
        )
        summary["doc_p95"] = sorted(
            d["elapsed_ms"] for d in docs.values() if d["status"] == "ready"
        )[-2]
        indexes = [
            client.describe_index(idx.collection, n, timeout=s.rag_timeout)
            for n in client.list_indexes(idx.collection)
        ]
        first = next(k for k, x in docs.items() if x["status"] == "ready")
        doc = names[first]
        user = owners[doc]
        query = "合成测试"
        v = model.encode_query(query)
        assert idx.search_dense(user, v)["results"]
        assert idx.search_bm25(user, lib.chunks_for(user, doc)[0]["text"])["results"]
        hit = idx.search(user, v, query, document_ids=[doc])["results"][0]
        assert (
            hit["document_id"] == doc
            and hit["text"]
            and hit["locator"]
            and hit["metadata"]
        )
        assert not idx.search("other", v, query, document_ids=[doc])["results"]
        lib.delete(user, doc)
        worker.once(lib)
        assert not idx.count_document(user, doc)
        assert not idx.search(user, v, query, document_ids=[doc])["results"]
        summary.update(
            collection=idx.collection,
            backend="local-milvus"
            if s.rag_milvus_uri.startswith("http:")
            else "zilliz",
            embedding=s.rag_embedding_model,
            docs_ok=sum(d["status"] == "ready" for d in docs.values()),
            chunks=sum(d["chunk_count"] for d in docs.values()),
            p50=statistics.median(timings),
            p95=sorted(timings)[-3],
            ingest_seconds=elapsed,
            write_tokens=written,
            total_tokens=model.total_tokens,
            cny=model.total_tokens * 0.5 / 1e6,
            residual=0,
            indexes=indexes,
            strict_pages=sum(r["strict_page"] is True for r in records),
            query_embed_p50=statistics.median(x["embedding_ms"] for x in records),
        )
        for suffix in sorted({Path(p).suffix for p in docs}):
            subset = [
                x for x in records if any(Path(p).suffix == suffix for p in x["gold"])
            ]
            if subset:
                summary[suffix] = summarize(subset, [1, 3, 5])
        (folder / "summary.json").write_text(
            json.dumps(
                dict(summary=summary, docs=docs, records=records),
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf8",
        )
        print(summary["recall@5"], summary["mrr@5"], summary["evidence_recall@5"])
    finally:
        idx.drop_collection()
        if idx.connect().has_collection(idx.collection, timeout=s.rag_timeout):
            raise RuntimeError("Test collection cleanup pending")
        idx.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-synthetic-cloud", action="store_true", required=True)
    parser.parse_args()
    name = "ga_v4_eval_" + uuid4().hex[:14]
    url = make_url(os.environ["POR_TEST_DATABASE_URL"])
    if url.host not in ("localhost", "127.0.0.1"):
        parser.error("Use a disposable local PostgreSQL test server")
    folder = ROOT / ".tmp/cloud-rag" / name
    folder.mkdir(parents=True)
    os.environ.update(
        POR_RAG_MODE="cloud",
        POR_ENABLE_RAG="true",
        POR_RAG_COLLECTION=name,
        POR_DATABASE_URL=url.set(database=name).render_as_string(hide_password=False),
    )
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        with tempfile.TemporaryDirectory() as workspace:
            os.environ["POR_WORKSPACE_DIR"] = workspace
            s = Settings.from_env()
            print(name, flush=True)
            evaluate(s, KnowledgeDocuments.from_env(s), folder)
    finally:
        engine().dispose()
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


if __name__ == "__main__":
    main()
