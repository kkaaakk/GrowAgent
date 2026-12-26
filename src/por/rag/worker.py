"""One PostgreSQL-backed cloud ingestion slot. No implicit scan of old originals."""

import argparse
import hashlib
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text

from por.config import Settings
from por.data_platform.documents import DocumentConflict, KnowledgeDocuments

log = logging.getLogger(__name__)
DUE = """SELECT document_id FROM por_app.rag_jobs WHERE version=:version AND due<=now()
       ORDER BY due,document_id LIMIT 1"""
HEARTBEAT_MAX_AGE = 90.0


def heartbeat_path() -> Path:
    configured = os.environ.get("POR_WORKER_HEARTBEAT", "").strip()
    return Path(configured) if configured else Path(tempfile.gettempdir()) / "growagent-worker.heartbeat"


def write_heartbeat(path: Path | None = None) -> None:
    """Record that the long-running supervisor loop is alive."""
    target = path or heartbeat_path()
    target.write_text(f"{time.time():.3f}\n", encoding="ascii")


def heartbeat_healthy(
    path: Path | None = None, max_age: float = HEARTBEAT_MAX_AGE
) -> bool:
    """Fresh heartbeat means the supervisor is alive (even during a long child parse)."""
    try:
        value = float((path or heartbeat_path()).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return False
    age = time.time() - value
    return -5.0 <= age <= max_age


def heartbeat_loop(
    path: Path | None = None, interval: float = 5.0, stop: threading.Event | None = None
) -> None:
    """Daemon loop; independent of per-document subprocess work and paid RPCs."""
    target = path or heartbeat_path()
    while stop is None or not stop.is_set():
        try:
            write_heartbeat(target)
        except OSError:
            log.warning("Worker heartbeat write failed")
        if stop is not None:
            stop.wait(interval)
        else:
            time.sleep(interval)


def _record_upload(library, job, file_id):
    with library.engine.begin() as db:
        db.execute(
            text("""INSERT INTO por_app.rag_temp_files(file_id,document_id,user_id)
            VALUES(:file_id,:document_id,:user_id)
            ON CONFLICT(file_id) DO UPDATE SET document_id=excluded.document_id,
            user_id=excluded.user_id,cleaned_at=NULL,last_error=NULL,due=now()"""),
            {**job, "file_id": file_id},
        )
        changed = db.execute(
            text("""UPDATE por_app.rag_jobs SET file_id=:file_id
            WHERE document_id=:document_id AND generation=:generation"""),
            {**job, "file_id": file_id},
        ).rowcount
        if not changed:
            raise DocumentConflict("Cancelled")


def _record_cleanup(library, job, file_id, error):
    if not file_id:
        return
    with library.engine.begin() as db:
        if error is None:
            db.execute(
                text("""UPDATE por_app.rag_temp_files
                SET cleaned_at=now(),last_error=NULL,attempts=attempts+1
                WHERE file_id=:file_id"""),
                {"file_id": file_id},
            )
        else:
            db.execute(
                text("""INSERT INTO por_app.rag_temp_files
                (file_id,document_id,user_id,attempts,due,last_error,cleaned_at)
                VALUES(:file_id,:document_id,:user_id,1,now()+make_interval(secs=>30),
                :error,NULL)
                ON CONFLICT(file_id) DO UPDATE SET
                attempts=rag_temp_files.attempts+1,
                due=now()+make_interval(secs=>least(3600,
                30*power(2,least(rag_temp_files.attempts,10)))),
                last_error=:error,cleaned_at=NULL"""),
                {**job, "file_id": file_id, "error": error[:300]},
            )
            log.warning(
                "ParseX temporary file cleanup pending file_id=%s", file_id
            )


def sweep_temp_files(library):
    """Compensate remote ParseX temporary files left by failed/timeout cleanups."""
    s = library.settings
    with library.engine.connect() as db:
        ids = db.scalars(
            text("""SELECT file_id FROM por_app.rag_temp_files
            WHERE cleaned_at IS NULL AND due<=now() ORDER BY due LIMIT 10""")
        ).all()
    if not ids:
        return 0
    from por.rag.bailian import CloudError
    from por.rag.parsex import delete_file

    cleaned = 0
    for file_id in ids:
        try:
            delete_file(file_id, s)
        except Exception as exc:  # noqa: BLE001
            error = str(exc) if isinstance(exc, CloudError) else "百炼临时文件清理失败"
            with library.engine.begin() as db:
                db.execute(
                    text("""UPDATE por_app.rag_temp_files SET attempts=attempts+1,
                    due=now()+make_interval(secs=>least(3600, 30*power(2,least(attempts,10)))),
                    last_error=:error WHERE file_id=:file_id"""),
                    {"file_id": file_id, "error": error[:300]},
                )
            log.warning("ParseX temporary file cleanup retry pending file_id=%s", file_id)
        else:
            with library.engine.begin() as db:
                db.execute(
                    text("""UPDATE por_app.rag_temp_files SET cleaned_at=now(),
                    last_error=NULL,attempts=attempts+1 WHERE file_id=:file_id"""),
                    {"file_id": file_id},
                )
            cleaned += 1
    return cleaned


def recover_orphaned_processing(library):
    """Fail documents left in processing without an index job (e.g. killed worker)."""
    message = "处理任务中断，请重新处理"
    with library.engine.begin() as db:
        db.execute(
            text("""UPDATE por_app.knowledge_documents d
            SET processing_status='failed',processing_error=:message,updated_at=now()
            WHERE d.processing_status='processing' AND NOT EXISTS (
                SELECT 1 FROM por_app.rag_jobs j
                WHERE j.document_id=d.document_id AND j.action='index')"""),
            {"message": message},
        )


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
    from por.rag.parsing import parse_document, sha256_file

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
    if sha256_file(path) != row["sha256"]:
        raise ValueError("Original checksum mismatch")

    def remember(task):
        with library.engine.begin() as db:
            if not db.execute(
                text("""UPDATE por_app.rag_jobs SET parse_id=:task
                WHERE document_id=:document_id AND generation=:generation"""),
                {**job, "task": task},
            ).rowcount:
                raise DocumentConflict("Cancelled")

    def remember_upload(file_id):
        _record_upload(library, job, file_id)

    def remember_cleanup(file_id, error):
        if file_id is None and not error:
            return
        _record_cleanup(library, job, file_id, error)

    parsed = parse_document(
        path,
        row["file_type"],
        s,
        parse_id=job["parse_id"],
        file_id=job.get("file_id"),
        on_submit=remember,
        on_upload=remember_upload,
        on_cleanup=remember_cleanup,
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
    from por.rag.bailian import CloudError, RemoteTimeoutError
    from por.rag.chunking import ChunkingError
    from por.rag.parsing import ParseError

    # Remote parse timeouts resume the saved parse_id without resubmitting and
    # consume the bounded job attempts. Other cloud failures already spent their
    # internal request retry budget, so retrying at job level would multiply it.
    permanent = isinstance(
        error, (ParseError, ChunkingError, CloudError, ValueError)
    ) and not isinstance(error, RemoteTimeoutError)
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
                due=now(),digest=null,vectors=null,parse_id=null,file_id=null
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
        recover_orphaned_processing(library)
        try:
            sweep_temp_files(library)
        except Exception:
            log.warning("ParseX temporary file sweep failed", exc_info=False)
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
    heartbeat = heartbeat_path()
    write_heartbeat(heartbeat)
    threading.Thread(
        target=heartbeat_loop, args=(heartbeat,), daemon=True, name="worker-heartbeat"
    ).start()
    while True:
        try:
            sweep_temp_files(library)
        except Exception:
            log.warning("ParseX temporary file sweep failed", exc_info=False)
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
        choices=["serve", "once", "init", "backfill", "retry-cleanup", "status", "health"],
    )
    parser.add_argument("--owner")
    parser.add_argument("--document")
    parser.add_argument("--approve-external", action="store_true")
    args = parser.parse_args()
    s = Settings.from_env()
    if args.command == "health":
        # Container health probe: cheap, local-only, never calls paid services.
        if not s.cloud or not s.rag_enabled or not heartbeat_healthy():
            raise SystemExit(1)
        print("ok")
        return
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
            print(
                "temp_files_pending",
                db.scalar(
                    text("""SELECT count(*) FROM por_app.rag_temp_files
                    WHERE cleaned_at IS NULL""")
                ),
            )
    elif args.command == "retry-cleanup":
        with lib.engine.begin() as db:
            jobs = db.execute(
                text("""UPDATE por_app.rag_jobs SET attempts=0,due=now()
                WHERE version=:version AND action='delete' AND due='infinity'"""),
                dict(version=s.rag_version),
            ).rowcount
            files = db.execute(
                text("""UPDATE por_app.rag_temp_files SET due=now()
                WHERE cleaned_at IS NULL AND due>now()""")
            ).rowcount
            print(jobs, files)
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
