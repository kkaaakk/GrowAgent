"""Milvus shared-collection hybrid index with server-side owner filtering.

The collection stores chunk text, BGE-M3 dense vectors and a Milvus-native
BM25 sparse vector generated from the same text field. Dense and BM25 recall
are fused with RRF. Every filter is built from the authenticated user identity;
a model-supplied filter expression is never accepted.
"""

from __future__ import annotations

import json
import logging
import threading
from time import perf_counter
from typing import Any

import numpy as np

from por.config import Settings

log = logging.getLogger(__name__)


class MilvusIndexError(RuntimeError):
    """Milvus index operation failed."""


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return value
    return value


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _normalize_hits(hits: list[Any]) -> list[dict]:
    rows: list[dict] = []
    for rank, hit in enumerate(hits, start=1):
        entity = hit.get("entity") if isinstance(hit, dict) else None
        if not isinstance(entity, dict):
            entity = hit if isinstance(hit, dict) else {}
        score = hit.get("distance", hit.get("score")) if isinstance(hit, dict) else None
        if score is None:
            score = entity.get("score", 0.0)
        rows.append(
            {
                "rank": rank,
                "chunk_id": str(entity.get("chunk_id", "")),
                "document_id": str(entity.get("document_id", "")),
                "text": str(entity.get("text", "")),
                "score": float(score),
                "chunk_index": int(entity.get("chunk_index", -1)),
                "file_type": str(entity.get("file_type", "")),
                "locator": _json_value(entity.get("locator", {})),
                "metadata": _json_value(entity.get("metadata", {})),
            }
        )
    return rows


class KnowledgeIndex:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.timeout = settings.rag_timeout if settings.cloud else 30
        self.auto = settings.rag_index_type == "AUTOINDEX"
        self.uri = settings.rag_milvus_uri
        self.token = settings.rag_milvus_token
        self.collection = settings.rag_collection
        self.analyzer = settings.rag_analyzer
        self.candidate_k = settings.rag_candidate_k
        self.rrf_k = settings.rag_rrf_k
        self.client: Any = None
        self.lock = threading.RLock()
        self._loaded = False

    def connect(self) -> Any:
        from pymilvus import MilvusClient

        if self.settings.cloud:
            # SDK RPC tracebacks may include raw text/filter parameters.
            logging.getLogger("pymilvus.decorators").disabled = True

        with self.lock:
            if self.client is None:
                if self.settings.cloud and not (
                    (self.uri.startswith("https://") and self.token)
                    or (
                        not self.token
                        and self.uri
                        in {"http://milvus:19530", "http://127.0.0.1:19530"}
                    )
                ):
                    raise MilvusIndexError("Zilliz HTTPS endpoint and token required")
                kwargs = {"uri": self.uri, "timeout": self.timeout}
                if self.token:
                    kwargs["token"] = self.token
                self.client = MilvusClient(**kwargs)
            return self.client

    def close(self) -> None:
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None
            self._loaded = False

    def _schema(self) -> Any:
        from pymilvus import DataType, Function, FunctionType, MilvusClient

        schema = MilvusClient.create_schema(
            auto_id=False,
            enable_dynamic_field=False,
            description=self.settings.rag_version if self.settings.cloud else "",
        )
        schema.add_field("chunk_id", DataType.VARCHAR, is_primary=True, max_length=128)
        schema.add_field("document_id", DataType.VARCHAR, max_length=128)
        schema.add_field("user_id", DataType.VARCHAR, max_length=128)
        schema.add_field(
            "text",
            DataType.VARCHAR,
            max_length=65535,
            enable_analyzer=True,
            analyzer_params={"type": self.analyzer},
        )
        schema.add_field("dense_vector", DataType.FLOAT_VECTOR, dim=1024)
        schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR)
        schema.add_field("chunk_index", DataType.INT64)
        schema.add_field("file_type", DataType.VARCHAR, max_length=16)
        schema.add_field("locator", DataType.JSON)
        schema.add_field("metadata", DataType.JSON)
        schema.add_function(
            Function(
                name="text_bm25",
                function_type=FunctionType.BM25,
                input_field_names=["text"],
                output_field_names=["sparse"],
            )
        )
        return schema

    def ensure_collection(self, *, create=True) -> Any:
        with self.lock:
            client = self.connect()
            if self._loaded:
                return client
            exists = client.has_collection(self.collection, timeout=self.timeout)
            if not exists and not create:
                raise MilvusIndexError("Collection not provisioned")
            if not exists:
                client.create_collection(
                    collection_name=self.collection,
                    schema=self._schema(),
                    consistency_level="Strong",
                    timeout=self.timeout,
                )
            if self.settings.cloud:
                info = client.describe_collection(self.collection, timeout=self.timeout)
                if info.get("description") != self.settings.rag_version:
                    raise MilvusIndexError(
                        "Collection version mismatch; use a new collection"
                    )
            if not exists or self.settings.cloud:
                params = client.prepare_index_params()
                current = (
                    set(client.list_indexes(self.collection, timeout=self.timeout))
                    if exists
                    else set()
                )
                desired = {"dense_vector", "sparse"}
                if "dense_vector" not in current:
                    params.add_index(
                        field_name="dense_vector",
                        index_type="AUTOINDEX" if self.auto else "HNSW",
                        metric_type="COSINE",
                        params={} if self.auto else {"M": 16, "efConstruction": 200},
                    )
                if "sparse" not in current:
                    params.add_index(
                        field_name="sparse",
                        index_type="AUTOINDEX"
                        if self.auto
                        else "SPARSE_INVERTED_INDEX",
                        metric_type="BM25",
                        params={}
                        if self.auto
                        else {"inverted_index_algo": "DAAT_MAXSCORE"},
                    )
                if not self.auto:
                    for field in ("user_id", "document_id"):
                        desired.add(field)
                        if field not in current:
                            params.add_index(field_name=field, index_type="INVERTED")
                if desired - current and not create:
                    raise MilvusIndexError("Missing vector indexes")
                if desired - current:
                    client.create_index(
                        collection_name=self.collection,
                        index_params=params,
                        timeout=self.timeout,
                    )
            client.load_collection(self.collection, timeout=self.timeout)
            self._loaded = True
            return client

    def upsert_document(
        self,
        user_id: str,
        document_id: str,
        file_type: str,
        chunks: list[dict],
        vectors: np.ndarray,
    ) -> dict:
        if len(chunks) != int(vectors.shape[0]):
            raise MilvusIndexError("Chunk and vector counts differ.")
        if vectors.ndim != 2 or vectors.shape[1] != 1024:
            raise MilvusIndexError("Unexpected dense vector matrix shape.")
        client = self.ensure_collection()
        started = perf_counter()
        # Removing first makes reprocessing idempotent: no visible duplicate chunk.
        self.delete_document(user_id, document_id)
        rows = []
        for chunk, vector in zip(chunks, vectors, strict=True):
            rows.append(
                {
                    "chunk_id": chunk["chunk_id"],
                    "document_id": document_id,
                    "user_id": user_id,
                    "text": chunk["text"],
                    "dense_vector": [float(value) for value in vector],
                    "chunk_index": int(chunk["chunk_index"]),
                    "file_type": file_type,
                    "locator": chunk["locator"],
                    "metadata": {
                        "token_count": int(chunk.get("token_count", 0)),
                        "span_quality": chunk.get("span_quality", []),
                    },
                }
            )
        try:
            for offset in range(0, len(rows), 128):
                client.insert(
                    collection_name=self.collection,
                    data=rows[offset : offset + 128],
                    timeout=self.timeout,
                )
            if not self.settings.cloud and hasattr(client, "flush"):
                client.flush(self.collection)
                client.load_collection(self.collection)
            if self.settings.cloud and self.count_document(user_id, document_id) != len(
                rows
            ):
                raise MilvusIndexError("Incomplete index write")
        except Exception as exc:
            try:
                self.delete_document(user_id, document_id)
            except Exception:
                pass
            raise MilvusIndexError(
                f"Milvus insert failed: {type(exc).__name__}"
            ) from exc
        return {
            "chunk_count": len(rows),
            "elapsed_ms": round((perf_counter() - started) * 1000, 3),
            "collection": self.collection,
        }

    def delete_document(self, user_id: str, document_id: str) -> None:
        client = self.connect()
        if not self._loaded and not client.has_collection(
            self.collection, timeout=self.timeout
        ):
            return
        expr = (
            f'document_id == "{_escape(document_id)}" and '
            f'user_id == "{_escape(user_id)}"'
        )
        if self.settings.cloud:
            self.ensure_collection(create=False)
        client.delete(
            collection_name=self.collection, filter=expr, timeout=self.timeout
        )
        if self.settings.cloud and self.count_document(user_id, document_id):
            raise MilvusIndexError("Delete not visible yet")

    OUTPUT_FIELDS = [
        "chunk_id",
        "document_id",
        "text",
        "chunk_index",
        "file_type",
        "locator",
        "metadata",
    ]

    def search_dense(
        self,
        user_id: str,
        query_vector: np.ndarray,
        *,
        candidate_k: int | None = None,
    ) -> dict:
        """Dense-only recall for evaluation; uses the same owner filter."""
        client = self.ensure_collection(create=not self.settings.cloud)
        limit = int(candidate_k or self.candidate_k)
        started = perf_counter()
        expr = f'user_id == "{_escape(user_id)}"'
        vector = np.asarray(query_vector, dtype=np.float32)
        result = client.search(
            collection_name=self.collection,
            data=[[float(value) for value in vector]],
            anns_field="dense_vector",
            search_params={
                "metric_type": "COSINE",
                "params": {} if self.auto else {"ef": 128},
            },
            limit=limit,
            filter=expr,
            output_fields=self.OUTPUT_FIELDS,
            timeout=self.timeout,
        )
        hits = _normalize_hits(result[0] if result else [])
        return {
            "results": hits,
            "candidate_count": limit,
            "search_ms": round((perf_counter() - started) * 1000, 3),
            "filter": expr,
        }

    def search_bm25(
        self,
        user_id: str,
        query_text: str,
        *,
        candidate_k: int | None = None,
    ) -> dict:
        """BM25-only recall for evaluation; uses the same owner filter."""
        client = self.ensure_collection(create=not self.settings.cloud)
        limit = int(candidate_k or self.candidate_k)
        started = perf_counter()
        expr = f'user_id == "{_escape(user_id)}"'
        result = client.search(
            collection_name=self.collection,
            data=[query_text],
            anns_field="sparse",
            search_params={"metric_type": "BM25", "params": {}},
            limit=limit,
            filter=expr,
            output_fields=self.OUTPUT_FIELDS,
            timeout=self.timeout,
        )
        hits = _normalize_hits(result[0] if result else [])
        return {
            "results": hits,
            "candidate_count": limit,
            "search_ms": round((perf_counter() - started) * 1000, 3),
            "filter": expr,
        }

    def search(
        self,
        user_id: str,
        query_vector: np.ndarray,
        query_text: str,
        *,
        candidate_k: int | None = None,
        rrf_k: int | None = None,
        document_ids: list[str] | None = None,
    ) -> dict:
        from pymilvus import AnnSearchRequest, RRFRanker

        client = self.ensure_collection(create=not self.settings.cloud)
        limit = int(candidate_k or self.candidate_k)
        started = perf_counter()
        expr = f'user_id == "{_escape(user_id)}"'
        vector = np.asarray(query_vector, dtype=np.float32)
        if document_ids is not None:
            if not document_ids:
                raise MilvusIndexError("Empty attachment scope")
            expr += " and document_id in " + json.dumps(
                document_ids, ensure_ascii=False
            )
        dense = AnnSearchRequest(
            data=[[float(value) for value in vector]],
            anns_field="dense_vector",
            param={"metric_type": "COSINE", "params": {} if self.auto else {"ef": 128}},
            limit=limit,
            filter=expr,
        )
        sparse = AnnSearchRequest(
            data=[query_text],
            anns_field="sparse",
            param={"metric_type": "BM25", "params": {}},
            limit=limit,
            filter=expr,
        )
        result = client.hybrid_search(
            collection_name=self.collection,
            reqs=[dense, sparse],
            ranker=RRFRanker(k=int(rrf_k or self.rrf_k)),
            limit=limit,
            output_fields=self.OUTPUT_FIELDS,
            timeout=self.timeout,
        )
        hits = _normalize_hits(result[0] if result else [])
        return {
            "results": hits,
            "candidate_count": limit,
            "search_ms": round((perf_counter() - started) * 1000, 3),
            "filter": expr,
        }

    def count_document(self, user_id: str, document_id: str) -> int:
        client = self.ensure_collection()
        expr = (
            f'document_id == "{_escape(document_id)}" and '
            f'user_id == "{_escape(user_id)}"'
        )
        rows = client.query(
            collection_name=self.collection,
            filter=expr,
            output_fields=["count(*)"],
            timeout=self.timeout,
            consistency_level="Strong",
        )
        if rows and isinstance(rows[0], dict):
            value = rows[0].get("count(*)", rows[0].get("count"))
            if value is not None:
                return int(value)
        return 0

    def chunk_ids(self, user_id: str) -> list[str]:
        client = self.ensure_collection()
        it = client.query_iterator(
            collection_name=self.collection,
            batch_size=500,
            filter=f'user_id == "{_escape(user_id)}"',
            output_fields=["chunk_id"],
            timeout=self.timeout,
        )
        ids = []
        try:
            while batch := it.next():
                ids.extend(str(row["chunk_id"]) for row in batch)
        finally:
            it.close()
        return ids

    def delete_chunks(self, chunk_ids: list[str]) -> None:
        if not chunk_ids:
            return
        client = self.ensure_collection()
        for offset in range(0, len(chunk_ids), 500):
            client.delete(
                collection_name=self.collection,
                ids=chunk_ids[offset : offset + 500],
                timeout=self.timeout,
            )

    def drop_collection(self) -> None:
        client = self.connect()
        if client.has_collection(self.collection):
            client.drop_collection(self.collection)
        self._loaded = False


_INDEX: KnowledgeIndex | None = None
_INDEX_KEY: tuple | None = None
_INDEX_LOCK = threading.Lock()


def index(settings: Settings) -> KnowledgeIndex:
    global _INDEX, _INDEX_KEY
    key = (
        settings.rag_version,
        settings.rag_timeout,
        settings.rag_milvus_uri,
        settings.rag_milvus_token,
        settings.rag_collection,
        settings.rag_analyzer,
        settings.rag_candidate_k,
        settings.rag_rrf_k,
    )
    with _INDEX_LOCK:
        if _INDEX is None or _INDEX_KEY != key:
            _INDEX = KnowledgeIndex(settings)
            _INDEX_KEY = key
        return _INDEX
