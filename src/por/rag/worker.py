"""One PostgreSQL-backed cloud ingestion slot. No implicit scan of old originals."""

import argparse
import hashlib
import logging
import subprocess
import sys
import time
from uuid import uuid4

from sqlalchemy import text

from por.config import Settings
from por.data_platform.documents import DocumentConflict, KnowledgeDocuments

log = logging.getLogger(__name__)
DUE = """SELECT document_id FROM por_app.rag_jobs WHERE version=:version AND due<=now()
       ORDER BY due,document_id LIMIT 1"""


def claim(library):
    # Called only under the singleton advisory lock. After a crash, an existing
    # processing row is eligible immediately, with its previous attempts retained.
    with library.engine.begin() as db:
        doc = db.scalar(text(DUE), {"version": library.cloud_version})
        if not doc:
            return None
        db.execute(
            text(
                "SELECT 1 FROM por_app.knowledge_documents WHERE document_id=:doc FOR UPDATE"
            ),
            {"doc": doc},
        )
        job = (
            db.execute(
                text("""UPDATE por_app.rag_jobs SET attempts=attempts+1,generation=:generation
          WHERE document_id=:doc AND version=:version AND due<=now() RETURNING *"""),
                dict(doc=doc, version=library.cloud_version, generation=uuid4().hex),
            )
            .mappings()
            .one_or_none()
        )
        if not job:
            return None
        if job["action"] == "index":
            db.execute(
                text("""UPDATE por_app.knowledge_documents SET processing_status='processing',
               updated_at=now() WHERE document_id=:document_id AND user_id=:user_id"""),
                job,
            )
        return dict(job)


def encode(job, library, chunks):
    import numpy as np

    from por.rag.embedding import embedder

    s = library.settings
    texts = [x["text"] for x in chunks]
    digest = hashlib.sha256(repr(texts).encode()).hexdigest()
    cached = job["vectors"] if digest == job["digest"] else b""
    count = len(cached) // (s.rag_dimension * 4)
    model = embedder(s)
    size = s.rag_embedding_batch_size
    for i in range(count, len(texts), size):
        cached += model.encode_documents(texts[i : i + size]).tobytes()
        with library.engine.begin() as db:
            if not db.execute(
                text("""UPDATE por_app.rag_jobs SET vectors=:vectors,digest=:digest
               WHERE document_id=:document_id AND generation=:generation"""),
                {**job, "vectors": cached, "digest": digest},
            ).rowcount:
                raise DocumentConflict("Cancelled")
    return np.frombuffer(cached, dtype=np.float32).reshape(len(texts), s.rag_dimension)


def process(library, job):
    from por.rag.chunking import chunk_document
    from por.rag.milvus import index
    from por.rag.parsing import parse_document

    s = library.settings
    owner, doc = job["user_id"], job["document_id"]
    idx = index(s)
    if job["action"] == "delete":
        idx.delete_document(owner, doc)
        with library.engine.begin() as db:
            db.execute(
                text(
                    "DELETE FROM por_app.rag_jobs WHERE document_id=:document_id AND generation=:generation"
                ),
                job,
            )
        return
    row = library.get(owner, doc)
    path = library.user_storage_path(owner) / row["storage_path"]
    if (
        path.is_symlink()
        or path.parent != library.user_storage_path(owner)
        or path.stat().st_size > s.rag_max_bytes
    ):
        raise ValueError("Invalid original")
    if hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
        raise ValueError("Original checksum mismatch")

    def remember(task):
        with library.engine.begin() as db:
            if not db.execute(
                text("""UPDATE por_app.rag_jobs SET parse_id=:task
                WHERE document_id=:document_id AND generation=:generation"""),
                {**job, "task": task},
            ).rowcount:
                raise DocumentConflict("Cancelled")

    parsed = parse_document(
        path, row["file_type"], s, parse_id=job["parse_id"], on_submit=remember
    )
    parsed["document_id"] = doc
    chunks = chunk_document(parsed, s)
    if not chunks:
        raise ValueError("Empty chunks")
    idx.ensure_collection()
    vectors = encode(job, library, chunks)
    # A delete always leaves a durable tombstone. PG refuses publication if
    # the generation was replaced, including during the final remote RPC.
    job["indexed"] = True
    idx.upsert_document(owner, doc, row["file_type"], chunks, vectors)
    library.save_processed(
        owner, doc, parsed["text"], chunks, generation=job["generation"]
    )
    log.info("Indexed %s: %d chunks", doc, len(chunks))


def fail(library, job, error):
    from por.rag.bailian import CloudError
    from por.rag.chunking import ChunkingError
    from por.rag.parsing import ParseError

    permanent = isinstance(error, (ParseError, ChunkingError, CloudError, ValueError))
    final = permanent or job["attempts"] >= 1 + library.settings.rag_retries
    message = (
        str(error)
        if isinstance(error, (ParseError, ChunkingError, CloudError))
        else "文档处理失败，请检查文件、云服务连接与集群状态"
    )
    log.warning(
        "RAG job %s attempt=%d failed (%s)",
        job["document_id"],
        job["attempts"],
        type(error).__name__,
    )
    with library.engine.begin() as db:
        db.execute(
            text(
                "SELECT 1 FROM por_app.knowledge_documents WHERE document_id=:document_id FOR UPDATE"
            ),
            job,
        )
        if not final:
            db.execute(
                text("""UPDATE por_app.rag_jobs SET due=now()+make_interval(secs=>:delay)
              WHERE document_id=:document_id AND generation=:generation"""),
                {**job, "delay": 5 * 2 ** job["attempts"]},
            )
            return
        if job["action"] == "delete":
            db.execute(
                text("""UPDATE por_app.rag_jobs SET due='infinity'
              WHERE document_id=:document_id AND generation=:generation"""),
                job,
            )
            log.error("Cleanup exhausted; use retry-cleanup")
        elif db.execute(
            text("""UPDATE por_app.rag_jobs SET action='delete',attempts=0,
                due=now(),digest=null,vectors=null,parse_id=null
                WHERE document_id=:document_id AND generation=:generation"""),
            job,
        ).rowcount:
            if not (job.get("indexed") or job.get("vectors")):
                db.execute(
                    text("""DELETE FROM por_app.rag_jobs WHERE document_id=:document_id
                        AND generation=:generation"""),
                    job,
                )
            db.execute(
                text("""UPDATE por_app.knowledge_documents SET processing_status='failed',
              processing_error=:error,updated_at=now() WHERE document_id=:document_id"""),
                {**job, "error": message[:500]},
            )


def once(library):
    # This connection holds only the advisory lock. Claims/checkpoints commit
    # independently. Process death releases the lock without a lease timer.
    with library.engine.begin() as guard:
        if not guard.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtext('por-cloud-rag'))")
        ):
            return False
        job = claim(library)
        if not job:
            return False
        try:
            if job["attempts"] > library.settings.rag_retries + 1:
                raise TimeoutError()
            process(library, job)
        except Exception as exc:
            fail(library, job, exc)
        return True


def serve(library):
    # Drop all PDF, chunker and SDK allocations after each document. The small
    # supervisor bounds native-code hangs and survives a child failure.
    while True:
        try:
            with library.engine.connect() as db:
                due = db.scalar(text(DUE), {"version": library.cloud_version})
            if due:
                subprocess.run(
                    [sys.executable, "-m", "por.rag.worker", "once"],
                    check=True,
                    timeout=library.settings.rag_task_timeout,
                )
        except Exception as exc:
            log.error("Worker interrupted (%s)", type(exc).__name__)
        time.sleep(3)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=["serve", "once", "init", "backfill", "retry-cleanup", "status"],
    )
    parser.add_argument("--owner")
    parser.add_argument("--document")
    parser.add_argument("--approve-external", action="store_true")
    args = parser.parse_args()
    s = Settings.from_env()
    if not s.cloud or not s.rag_enabled:
        parser.error("Enable cloud RAG first")
    lib = KnowledgeDocuments.from_env(s)
    lib.prepare()
    if args.command == "serve":
        serve(lib)
    elif args.command == "once":
        once(lib)
    elif args.command == "init":
        from por.rag.milvus import index

        if not s.rag_milvus_uri.startswith("https://") or not s.rag_milvus_token:
            parser.error("Cloud deployment requires Zilliz HTTPS endpoint and token")
        index(s).ensure_collection()
        print("ready", s.rag_collection, s.rag_version)
    elif args.command == "status":
        with lib.engine.connect() as db:
            print(
                db.execute(
                    text("""SELECT version,action,due='infinity' AS exhausted,count(*)
             FROM por_app.rag_jobs GROUP BY 1,2,3""")
                ).all()
            )
    elif args.command == "retry-cleanup":
        with lib.engine.begin() as db:
            print(
                db.execute(
                    text("""UPDATE por_app.rag_jobs SET attempts=0,due=now()
                WHERE version=:version AND action='delete' AND due='infinity'"""),
                    dict(version=s.rag_version),
                ).rowcount
            )
    else:
        if not args.owner:
            parser.error("backfill requires --owner")
        with lib.engine.connect() as db:
            ids = db.scalars(
                text("""SELECT document_id FROM por_app.knowledge_documents
                WHERE user_id=:owner AND NOT is_seed AND processing_status!='failed'
                AND (processing_status!='ready' OR indexed_version IS DISTINCT FROM :version)"""),
                dict(owner=args.owner, version=s.rag_version),
            ).all()
        ids = [x for x in ids if not args.document or x == args.document]
        print("Candidates", ids)
        if args.approve_external:
            print(
                "Queued",
                sum(lib.request_index(args.owner, x, backfill=True) for x in ids),
            )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
