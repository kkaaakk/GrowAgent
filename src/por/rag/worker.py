"""One PostgreSQL-backed cloud ingestion slot. No implicit scan of old originals."""

import argparse
import hashlib
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4

from sqlalchemy import text

from por import observability
from por.config import Settings
from por.data_platform.documents import DocumentConflict, KnowledgeDocuments
from por.rag.heartbeat import HEARTBEAT_MAX_AGE as HEARTBEAT_MAX_AGE
from por.rag.heartbeat import (
    health_check,
    heartbeat_loop,
    heartbeat_path,
    write_heartbeat,
)
from por.rag.heartbeat import heartbeat_healthy as heartbeat_healthy

log = logging.getLogger(__name__)
DUE = """SELECT document_id FROM por_app.rag_jobs WHERE version=:version AND due<=now()
       ORDER BY due,document_id LIMIT 1"""


class _NullStep:
    stage = None

    def set(self, **fields):
        return None


@contextmanager
def _worker_step(telemetry, name, metadata=None):
    if telemetry is None:
        yield _NullStep()
        return
    with telemetry.step(name, metadata) as step:
        yield step


def _round_ms(seconds: float) -> int:
    return max(0, round(seconds * 1000))


def _page_count(parsed: dict) -> int | None:
    pages = []
    for segment in parsed.get("segments") or []:
        locator = segment.get("locator") or {}
        page = locator.get("page")
        if isinstance(page, int) and not isinstance(page, bool) and page > 0:
            pages.append(page)
    return max(pages) if pages else None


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


def encode(job, library, chunks, metrics=None):
    import numpy as np

    from por.rag.embedding import embedder

    s = library.settings
    texts = [x["text"] for x in chunks]
    digest = hashlib.sha256(repr(texts).encode()).hexdigest()
    cached = job["vectors"] if digest == job["digest"] else b""
    count = len(cached) // (s.rag_dimension * 4)
    model = embedder(s)
    size = s.rag_embedding_batch_size
    embed_seconds = 0.0
    checkpoint_seconds = 0.0
    batches = 0
    for i in range(count, len(texts), size):
        batch_started = perf_counter()
        cached += model.encode_documents(texts[i : i + size]).tobytes()
        embed_seconds += perf_counter() - batch_started
        checkpoint_started = perf_counter()
        with library.engine.begin() as db:
            if not db.execute(
                text("""UPDATE por_app.rag_jobs SET vectors=:vectors,digest=:digest
               WHERE document_id=:document_id AND generation=:generation"""),
                {**job, "vectors": cached, "digest": digest},
            ).rowcount:
                raise DocumentConflict("Cancelled")
        checkpoint_seconds += perf_counter() - checkpoint_started
        batches += 1
    if metrics is not None:
        metrics.update(
            embedding_batches=batches,
            cached_chunks=count,
            embedding_ms=round(embed_seconds * 1000, 3),
            checkpoint_ms=round(checkpoint_seconds * 1000, 3),
        )
    return np.frombuffer(cached, dtype=np.float32).reshape(len(texts), s.rag_dimension)


def process(library, job, telemetry=None):
    from por.rag.chunking import chunk_document
    from por.rag.milvus import index
    from por.rag.parsing import parse_document, sha256_file

    s = library.settings
    owner, doc = job["user_id"], job["document_id"]
    idx = index(s)
    if job["action"] == "delete":
        with _worker_step(telemetry, "rag.delete"):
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
    try:
        if (
            path.is_symlink()
            or path.parent != library.user_storage_path(owner)
            or path.stat().st_size > s.rag_max_bytes
        ):
            raise ValueError("Invalid original")
        if sha256_file(path) != row["sha256"]:
            raise ValueError("Original checksum mismatch")
    except Exception:
        if telemetry is not None and telemetry.failure_stage is None:
            telemetry.failure_stage = "input_validation"
        raise
    file_type = row.get("file_type") or "unknown"
    file_size = row.get("file_size")
    if telemetry is not None:
        telemetry.set(fileType=file_type, fileSizeBytes=file_size)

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

    route_metrics = {} if telemetry is not None else None
    parse_started = perf_counter()
    with _worker_step(
        telemetry, "rag.parse", {"fileType": file_type, "fileSizeBytes": file_size}
    ) as step:
        parsed = parse_document(
            path,
            file_type,
            s,
            parse_id=job["parse_id"],
            file_id=job.get("file_id"),
            on_submit=remember,
            on_upload=remember_upload,
            on_cleanup=remember_cleanup,
            metrics=route_metrics,
        )
        parsed["document_id"] = doc
        route = route_metrics or {}
        parse_fields = {
            "parseMethod": parsed.get("method"),
            "parseRoute": route.get("parse_route", "local"),
            "parsexReason": route.get("parsex_reason", "none"),
            "parsexPolls": route.get("parsex_polls", 0),
            "parsexPollMs": _round_ms((route.get("parsex_poll_ms") or 0) / 1000),
            "segmentCount": len(parsed.get("segments") or []),
            "pageCount": _page_count(parsed),
        }
        step.set(**parse_fields)
    parse_ms = _round_ms(perf_counter() - parse_started)
    if telemetry is not None:
        telemetry.set(parseMs=parse_ms, **parse_fields)

    chunk_started = perf_counter()
    with _worker_step(telemetry, "rag.chunk") as step:
        chunks = chunk_document(parsed, s)
        if not chunks:
            raise ValueError("Empty chunks")
        step.set(chunkCount=len(chunks))
    chunk_ms = _round_ms(perf_counter() - chunk_started)
    if telemetry is not None:
        telemetry.set(chunkCount=len(chunks), chunkMs=chunk_ms)

    collection_started = perf_counter()
    with _worker_step(telemetry, "rag.collection"):
        idx.ensure_collection()
    collection_ms = _round_ms(perf_counter() - collection_started)
    if telemetry is not None:
        telemetry.set(ensureCollectionMs=collection_ms)

    embed_metrics = {} if telemetry is not None else None
    embed_started = perf_counter()
    with _worker_step(telemetry, "rag.embed", {"chunkCount": len(chunks)}) as step:
        vectors = encode(job, library, chunks, metrics=embed_metrics)
        em = embed_metrics or {}
        step.set(
            embeddingBatches=em.get("embedding_batches", 0),
            cachedChunks=em.get("cached_chunks", 0),
            embeddingMs=_round_ms((em.get("embedding_ms") or 0) / 1000),
            checkpointMs=_round_ms((em.get("checkpoint_ms") or 0) / 1000),
        )
    embed_ms = _round_ms(perf_counter() - embed_started)
    if telemetry is not None:
        em = embed_metrics or {}
        telemetry.set(
            embedMs=embed_ms,
            embeddingBatches=em.get("embedding_batches", 0),
            cachedChunks=em.get("cached_chunks", 0),
            checkpointMs=_round_ms((em.get("checkpoint_ms") or 0) / 1000),
        )

    index_started = perf_counter()
    with _worker_step(telemetry, "rag.index", {"chunkCount": len(chunks)}) as step:
        # A delete always leaves a durable tombstone. PG refuses publication if
        # the generation was replaced, including during the final remote RPC.
        job["indexed"] = True
        idx.upsert_document(owner, doc, file_type, chunks, vectors)
        step.set(chunkCount=len(chunks))
    index_ms = _round_ms(perf_counter() - index_started)
    if telemetry is not None:
        telemetry.set(indexMs=index_ms, upsertMs=index_ms)

    save_started = perf_counter()
    with _worker_step(telemetry, "rag.save", {"chunkCount": len(chunks)}) as step:
        status = library.save_processed(
            owner, doc, parsed["text"], chunks, generation=job["generation"]
        )
        step.set(chunkCount=len(chunks))
    save_ms = _round_ms(perf_counter() - save_started)
    if telemetry is not None:
        telemetry.set(pgSaveMs=save_ms)
        created = row.get("created_at")
        indexed = status.get("indexed_at") if isinstance(status, dict) else None
        if isinstance(created, datetime) and isinstance(indexed, datetime):
            try:
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if indexed.tzinfo is None:
                    indexed = indexed.replace(tzinfo=timezone.utc)
                telemetry.set(
                    uploadToReadyMs=max(
                        0, round((indexed - created).total_seconds() * 1000)
                    )
                )
            except (TypeError, ValueError):
                pass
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
            return "retry_scheduled"
        if job["action"] == "delete":
            changed = db.execute(
                text("""UPDATE por_app.rag_jobs SET due='infinity'
              WHERE document_id=:document_id AND generation=:generation"""),
                job,
            ).rowcount
            log.error("Cleanup exhausted; use retry-cleanup")
            return "failed" if changed else "cancelled"
        changed = db.execute(
            text("""UPDATE por_app.rag_jobs SET action='delete',attempts=0,
                due=now(),digest=null,vectors=null,parse_id=null,file_id=null
                WHERE document_id=:document_id AND generation=:generation"""),
            job,
        ).rowcount
        if changed:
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
    return "failed" if changed else "cancelled"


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
        claim_started = perf_counter()
        job = claim(library)
        claim_ms = _round_ms(perf_counter() - claim_started)
        if not job:
            return False
        telemetry = observability.start_worker_task(
            library.settings,
            document_id=job["document_id"],
            attempt_key=f"{job['document_id']}:{job.get('generation')}",
        )
        outcome = "failed"
        error_type = None
        process_started = perf_counter()
        try:
            if telemetry is not None:
                attempts = job.get("attempts")
                telemetry.set(
                    action=job.get("action"),
                    attemptNumber=attempts if isinstance(attempts, int) else None,
                    retryCount=(
                        max(0, attempts - 1) if isinstance(attempts, int) else None
                    ),
                    claimMs=claim_ms,
                )
                due = job.get("due")
                if isinstance(due, datetime):
                    if due.tzinfo is None:
                        due = due.replace(tzinfo=timezone.utc)
                    wait = max(
                        0,
                        round((datetime.now(timezone.utc) - due).total_seconds() * 1000),
                    )
                    telemetry.set(queueWaitMs=wait)
            try:
                if job["attempts"] > library.settings.rag_retries + 1:
                    if telemetry is not None:
                        telemetry.failure_stage = "attempt_guard"
                    raise TimeoutError()
                process(library, job, telemetry=telemetry)
                outcome = "completed"
            except Exception as exc:
                error_type = type(exc).__name__
                outcome = fail(library, job, exc)
        finally:
            if telemetry is not None:
                telemetry.set(processMs=_round_ms(perf_counter() - process_started))
            observability.finish_worker_task(
                telemetry, status=outcome, error_type=error_type
            )
        return True


def _run_task_child(library, collector, stop: threading.Event) -> None:
    """Run one isolated task child while streaming metadata to the supervisor.

    The child never imports Langfuse: it emits sanitised JSON lines on stdout,
    the long-lived supervisor owns the single SDK client and builds real spans
    from child-reported stage durations.  Non-telemetry stdout is forwarded.
    """
    cmd = [sys.executable, "-m", "por.rag.worker", "once"]
    env = os.environ.copy()
    session = None
    if collector is not None:
        env[observability.WORKER_STREAM_ENV] = "1"
        session = collector.session()
    elif bool(getattr(library.settings, "observability_enabled", False)):
        # Supervisor decided observability could not start; stop each child
        # from re-attempting SDK import/initialisation on the hot path.
        env[observability.WORKER_OBS_DISABLED_ENV] = "1"
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    lines: queue.Queue[str | None] = queue.Queue()

    def reader() -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line)
        except Exception:
            pass
        finally:
            lines.put(None)

    threading.Thread(
        target=reader, name="worker-child-stdout", daemon=True
    ).start()
    timeout = float(library.settings.rag_task_timeout)
    deadline = time.monotonic() + timeout
    timed_out = False
    stopped = False
    saw_eof = False

    def handle_line(line: str) -> None:
        if session is not None and session.feed_line(line):
            return
        if line:
            try:
                sys.stdout.write(line)
                sys.stdout.flush()
            except Exception:
                pass

    try:
        while True:
            if stop.is_set():
                stopped = True
                proc.kill()
                break
            if timed_out is False and time.monotonic() >= deadline:
                timed_out = True
                proc.kill()
            try:
                line = lines.get(timeout=0.05)
            except queue.Empty:
                if saw_eof and proc.poll() is not None:
                    break
                if timed_out and proc.poll() is not None:
                    break
                continue
            if line is None:
                saw_eof = True
                if proc.poll() is not None:
                    break
                continue
            handle_line(line)
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        # Drain anything the reader already buffered.
        drain_deadline = time.monotonic() + 1.0
        while time.monotonic() < drain_deadline:
            try:
                line = lines.get(timeout=0.05)
            except queue.Empty:
                if saw_eof:
                    break
                continue
            if line is None:
                saw_eof = True
                break
            handle_line(line)
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
        if session is not None:
            if stopped:
                session.close(status="cancelled", error_type="WorkerStopping")
            elif timed_out:
                session.close(status="failed", error_type="TimeoutExpired")
            else:
                # If the child finished without its own finish event (crash or
                # kill), close whatever spans were already opened as incomplete.
                session.close(status="failed", error_type="WorkerProcessExited")
    if stopped:
        return
    if timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout)
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd)


def serve(library):
    # Drop all PDF, chunker and SDK allocations after each document. The small
    # supervisor bounds native-code hangs and survives a child failure.
    stop = threading.Event()

    def request_stop(_signum, _frame):
        stop.set()

    try:
        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
    except (ValueError, OSError):
        pass
    heartbeat = heartbeat_path()
    write_heartbeat(heartbeat)
    threading.Thread(
        target=heartbeat_loop, args=(heartbeat,), daemon=True, name="worker-heartbeat"
    ).start()
    # One persistent observability client lives in this supervisor only; each
    # task child emits lightweight metadata events and remains SDK-free.
    collector = observability.start_worker_collector(library.settings)
    try:
        while not stop.is_set():
            try:
                sweep_temp_files(library)
            except Exception:
                log.warning("ParseX temporary file sweep failed", exc_info=False)
            try:
                with library.engine.connect() as db:
                    due = db.scalar(text(DUE), {"version": library.cloud_version})
                if due:
                    _run_task_child(library, collector, stop)
            except Exception as exc:
                log.error("Worker interrupted (%s)", type(exc).__name__)
            stop.wait(3.0)
    finally:
        observability.shutdown_sync(
            timeout=float(library.settings.observability_shutdown_timeout_seconds)
        )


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
    if args.command == "health":
        # Compatibility entrypoint; Compose calls the stdlib-only module instead.
        if not health_check():
            raise SystemExit(1)
        print("ok")
        return
    s = Settings.from_env()
    if not s.cloud or not s.rag_enabled:
        parser.error("Enable cloud RAG first")
    lib = KnowledgeDocuments.from_env(s)
    lib.prepare()
    if args.command == "serve":
        serve(lib)
    elif args.command == "once":
        try:
            once(lib)
        finally:
            observability.shutdown_sync(
                timeout=float(s.observability_shutdown_timeout_seconds)
            )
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
