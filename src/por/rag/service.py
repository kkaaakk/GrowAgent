"""Production ingest and retrieval orchestration for personal documents."""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from pathlib import Path
from time import perf_counter

from por.config import Settings
from por.data_platform.documents import (
    STATUS_READY,
    DocumentNotFound,
    KnowledgeDocuments,
)
from por.rag.chunking import chunk_document
from por.rag.embedding import embedder, reranker
from por.rag.milvus import index
from por.rag.parsing import ParseError, parse_document

log = logging.getLogger(__name__)
# Docling converters and the embedding model are reused by one process. A
# single ingest lock keeps memory bounded and makes duplicate uploads
# deterministic; search remains available while a document is being parsed.
INGEST_LOCK = threading.Lock()


class DocumentProcessingError(RuntimeError):
    pass


class RagError(RuntimeError):
    pass


def _documents(
    settings: Settings, library: KnowledgeDocuments | None
) -> KnowledgeDocuments:
    return library or KnowledgeDocuments.from_env(settings)


def process_document(
    settings: Settings,
    user_id: str,
    document_id: str,
    *,
    library: KnowledgeDocuments | None = None,
) -> dict:
    if settings.cloud:
        raise DocumentProcessingError("Use the cloud worker for indexing.")
    with INGEST_LOCK:
        return _process_document(settings, user_id, document_id, library=library)


def _process_document(
    settings: Settings,
    user_id: str,
    document_id: str,
    *,
    library: KnowledgeDocuments | None = None,
) -> dict:
    """Parse, chunk, embed and index one owned document.

    PostgreSQL is authoritative: the document becomes ``ready`` only after
    parsing, chunking, embedding and the Milvus write all succeed.
    """
    documents = _documents(settings, library)
    row = documents.get(user_id, document_id)
    if row["is_seed"]:
        raise DocumentProcessingError("Seed documents cannot be processed.")
    if not settings.rag_enabled:
        documents.mark_failed(user_id, document_id, "RAG is disabled.")
        raise DocumentProcessingError("RAG is disabled.")
    documents.mark_processing(user_id, document_id)
    temporary = ""
    try:
        row, content = documents.read_file(user_id, document_id)
        file_type = row["file_type"]
        started = perf_counter()
        handle, temporary = tempfile.mkstemp(
            prefix="grow-rag-", suffix=f".{file_type}", dir=tempfile.gettempdir()
        )
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        parsed = parse_document(Path(temporary), file_type, settings)
        document = {
            "document_id": document_id,
            "text": parsed["text"],
            "segments": parsed["segments"],
            "docling": parsed["docling"],
        }
        chunks = chunk_document(document, settings)
        if not chunks:
            raise ParseError("No token-bearing chunks were produced.")
        vectors = embedder(settings).encode_documents(
            [chunk["text"] for chunk in chunks]
        )
        index_info = index(settings).upsert_document(
            user_id, document_id, file_type, chunks, vectors
        )
        status = documents.save_processed(user_id, document_id, parsed["text"], chunks)
        return {
            "status": status,
            "parse_method": parsed["method"],
            "segments": len(parsed["segments"]),
            "chunks": len(chunks),
            "anomalies": parsed["anomalies"],
            "index": index_info,
            "processing_ms": round((perf_counter() - started) * 1000, 3),
        }
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        log.warning(
            "Document processing failed user=%s document=%s error=%s",
            user_id,
            document_id,
            message,
        )
        try:
            documents.mark_failed(user_id, document_id, message)
        except Exception:
            log.exception("Could not mark document failed user=%s", user_id)
        raise DocumentProcessingError(message) from exc
    finally:
        if temporary:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                log.warning("Could not remove temporary file %s", temporary)


def delete_document_index(settings: Settings, user_id: str, document_id: str) -> None:
    index(settings).delete_document(user_id, document_id)


def reindex_document(
    settings: Settings,
    user_id: str,
    document_id: str,
    *,
    library: KnowledgeDocuments | None = None,
) -> dict:
    """Rebuild one document's vectors from PostgreSQL without reparsing."""
    if settings.cloud:
        raise DocumentProcessingError("Use the cloud worker for indexing.")
    documents = _documents(settings, library)
    row = documents.get(user_id, document_id)
    if row["processing_status"] != STATUS_READY:
        raise DocumentProcessingError("Only ready documents can be re-indexed.")
    chunks = documents.chunks_for(user_id, document_id)
    if not chunks:
        raise DocumentProcessingError("The document has no stored chunks.")
    vectors = embedder(settings).encode_documents([chunk["text"] for chunk in chunks])
    return index(settings).upsert_document(
        user_id, document_id, row["file_type"], chunks, vectors
    )


def search_documents(
    settings: Settings,
    user_id: str,
    query: str,
    *,
    top_k: int | None = None,
    candidate_k: int | None = None,
    document_ids: list[str] | None = None,
    library: KnowledgeDocuments | None = None,
    metrics: dict | None = None,
) -> dict:
    """Search personal chunks; ``metrics`` is an optional observability sink."""

    def stage(name: str) -> None:
        if metrics is not None:
            metrics["stage"] = name

    stage("setup")
    documents = _documents(settings, library)
    if not settings.rag_enabled:
        raise RagError("Personal retrieval disabled")
    started = perf_counter()
    check_started = perf_counter()
    if settings.cloud:
        # Validate availability before sending the question to a metered service.
        stage("collection_check")
        index(settings).ensure_collection(create=False)
    if metrics is not None:
        metrics["collection_check_ms"] = round(
            (perf_counter() - check_started) * 1000, 3
        )
    stage("embedding")
    embed_started = perf_counter()
    query_vector = embedder(settings).encode_query(query)
    embedding_ms = round((perf_counter() - embed_started) * 1000, 3)
    stage("search")
    outcome = index(settings).search(
        user_id,
        query_vector,
        query,
        candidate_k=candidate_k,
        rrf_k=settings.rag_rrf_k,
        document_ids=document_ids,
    )
    stage("validation")
    validate_started = perf_counter()
    hits = outcome["results"]
    ready = documents.ready_documents(
        user_id, sorted({hit["document_id"] for hit in hits})
    )
    chunk_rows = documents.chunk_rows(sorted({hit["chunk_id"] for hit in hits}))
    results = []
    for hit in hits:
        if document_ids is not None and hit["document_id"] not in document_ids:
            continue
        document = ready.get(hit["document_id"])
        chunk = chunk_rows.get(hit["chunk_id"])
        if document is None or chunk is None:
            continue
        if chunk["document_id"] != document["document_id"]:
            continue
        if chunk["user_id"] != user_id:
            continue
        results.append(
            {
                "rank": len(results) + 1,
                "chunk_id": chunk["chunk_id"],
                "document_id": document["document_id"],
                "document_title": document["title"],
                "file_type": document["file_type"],
                "chunk_index": chunk["chunk_index"],
                "text": chunk["text"],
                "locator": chunk["locator"],
                "score": hit["score"],
                "retrieval": "hybrid_rrf",
                "token_count": chunk["token_count"],
            }
        )
    validated_count = len(results)
    validation_ms = round((perf_counter() - validate_started) * 1000, 3)
    rerank_ms = 0.0
    rerank_degraded = False
    if settings.rag_reranker_enabled and results:
        stage("rerank")
        rerank_started = perf_counter()
        try:
            scores = reranker(settings).score(query, [row["text"] for row in results])
            if len(scores) != len(results):
                raise RagError("Reranker returned an unexpected score count.")
            for row, score in zip(results, scores, strict=True):
                row["rrf_score"] = row["score"]
                row["score"] = float(score)
                row["retrieval"] = "hybrid_rrf_rerank"
            results.sort(key=lambda row: (-row["score"], row["rank"]))
            rerank_ms = round((perf_counter() - rerank_started) * 1000, 3)
        except Exception as exc:
            # Optional component: keep the validated hybrid ordering.
            log.warning("Reranker failed: %s", type(exc).__name__)
            rerank_ms = round((perf_counter() - rerank_started) * 1000, 3)
            rerank_degraded = True
    limit = int(top_k or settings.rag_top_k)
    results = results[:limit]
    for number, row in enumerate(results, start=1):
        row["rank"] = number
    if metrics is not None:
        metrics.update(
            mode=(
                "hybrid_rrf_rerank"
                if results and results[0].get("retrieval") == "hybrid_rrf_rerank"
                else "hybrid_rrf"
            ),
            top_k=limit,
            candidate_k=int(candidate_k or settings.rag_candidate_k),
            rrf_k=settings.rag_rrf_k,
            candidate_count=len(hits),
            validated_count=validated_count,
            filtered_count=max(0, len(hits) - validated_count),
            returned_count=len(results),
            embedding_ms=embedding_ms,
            search_ms=outcome["search_ms"],
            validation_ms=validation_ms,
            rerank_ms=rerank_ms,
            empty_recall=len(hits) == 0,
            empty_result=len(results) == 0,
            rerank_degraded=rerank_degraded,
            latency_ms=round((perf_counter() - started) * 1000, 3),
            stage="complete",
        )
    return {
        "query": query,
        "results": results,
        "candidate_k": outcome["candidate_count"],
        "returned": len(results),
        "embedding_ms": embedding_ms,
        "search_ms": outcome["search_ms"],
        "validation_ms": validation_ms,
        "rerank_ms": rerank_ms,
        "latency_ms": round((perf_counter() - started) * 1000, 3),
        "owner_scoped": True,
        "collection": settings.rag_collection,
    }


def read_document(
    settings: Settings,
    user_id: str,
    document_id: str,
    *,
    chunk_id: str | None = None,
    offset: int = 0,
    limit: int = 1200,
    library: KnowledgeDocuments | None = None,
) -> dict:
    documents = _documents(settings, library)
    row = documents.get(user_id, document_id)
    if row["processing_status"] != STATUS_READY:
        raise DocumentNotFound("The document is not available for reading yet.")
    if chunk_id:
        chunk = documents.chunk(user_id, document_id, chunk_id)
        text = chunk["text"]
        return {
            "document": row,
            "chunk_id": chunk["chunk_id"],
            "locator": chunk["locator"],
            "text": text,
            "offset": 0,
            "total_chars": len(text),
            "next_offset": None,
        }
    row, page = documents.read_text(user_id, document_id, offset, limit)
    chunks = documents.chunks_for(user_id, document_id)
    overlapping = []
    for chunk in chunks:
        for span in (chunk["locator"] or {}).get("spans", []):
            start = int(span.get("char_start", 0))
            end = int(span.get("char_end", 0))
            if end > offset and start < offset + len(page["text"]):
                overlapping.append(
                    {
                        "chunk_id": chunk["chunk_id"],
                        "chunk_index": chunk["chunk_index"],
                        "locator": chunk["locator"],
                    }
                )
                break
        if len(overlapping) >= 5:
            break
    return {
        "document": row,
        "chunk_id": None,
        "locator": {
            "file_type": row["file_type"],
            "offset": page["offset"],
            "end": page["offset"] + len(page["text"]),
            "chunks": overlapping,
        },
        "sources": overlapping,
        **page,
    }


def cleanup_user_index(
    settings: Settings, user_id: str, *, library: KnowledgeDocuments | None = None
) -> dict:
    """Remove Milvus chunks that PostgreSQL no longer authorises.

    Safe to run repeatedly; used after failed deletes or interrupted reprocesses.
    """
    documents = _documents(settings, library)
    idx = index(settings)
    stored = set(idx.chunk_ids(user_id))
    if not stored:
        return {"scanned": 0, "removed": 0}
    valid = documents.all_chunk_ids(user_id)
    stale = sorted(stored - valid)
    if stale:
        idx.delete_chunks(stale)
    return {"scanned": len(stored), "removed": len(stale)}


def stats(
    settings: Settings, user_id: str, *, library: KnowledgeDocuments | None = None
) -> dict:
    documents = _documents(settings, library)
    return {"ready_documents": documents.count_ready(user_id)}
