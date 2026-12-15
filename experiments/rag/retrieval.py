"""Exact cosine-similarity dense retrieval over the local NumPy matrix."""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter
from typing import Any

import numpy as np


@dataclass
class SearchOutcome:
    results: list[dict[str, Any]]
    latency_ms: float
    embedding_ms: float
    search_ms: float
    doc_ranking: list[str] | None = None
    ordered_chunk_ids: list[str] | None = None


class DenseRetriever:
    """Normalized-vector dot-product retrieval with no filtering or reranking."""

    def __init__(
        self,
        chunks: list[dict[str, Any]],
        embeddings: np.ndarray,
        model: Any,
    ) -> None:
        self.chunks = chunks
        self.embeddings = np.ascontiguousarray(embeddings, dtype=np.float32)
        self.model = model
        if self.embeddings.ndim != 2:
            raise ValueError("embeddings must be a 2-D matrix")
        if self.embeddings.shape[0] != len(self.chunks):
            raise ValueError(
                f"index rows {self.embeddings.shape[0]} != chunks {len(self.chunks)}"
            )
        if self.chunks:
            norms = np.linalg.norm(self.embeddings, axis=1)
            if not np.all(np.isfinite(norms)) or np.any(np.abs(norms - 1.0) > 1e-3):
                raise ValueError("stored embeddings are not L2-normalized")

    def embed_query(self, query: str) -> np.ndarray:
        raw = self.model.encode(
            [query],
            batch_size=1,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        vector = np.asarray(raw, dtype=np.float32)
        if vector.ndim != 2 or vector.shape[0] != 1:
            raise ValueError(f"unexpected query embedding shape: {vector.shape}")
        vector = vector[0]
        if not np.all(np.isfinite(vector)):
            raise ValueError("query embedding contains non-finite values")
        norm = float(np.linalg.norm(vector))
        if norm <= 1e-12:
            raise ValueError("query embedding is a zero vector")
        return vector / norm

    def search(
        self,
        query: str,
        k: int = 10,
        *,
        include_document_ranking: bool = False,
    ) -> SearchOutcome:
        if k <= 0:
            raise ValueError("k must be positive")
        started = perf_counter()
        query_vector = self.embed_query(query)
        embedded = perf_counter()
        scores = self.embeddings @ query_vector
        order = np.argsort(-scores, kind="stable")
        limit = min(k, len(self.chunks))
        results: list[dict[str, Any]] = []
        for rank, index in enumerate(order[:limit], start=1):
            chunk = self.chunks[int(index)]
            results.append(
                {
                    "rank": rank,
                    "chunk_id": chunk["chunk_id"],
                    "doc_id": chunk["doc_id"],
                    "text": chunk["text"],
                    "score": float(scores[index]),
                    "token_count": int(chunk["token_count"]),
                    "locator": chunk["locator"],
                    "metadata": chunk["metadata"],
                }
            )
        searched = perf_counter()
        doc_ranking: list[str] | None = None
        ordered_chunk_ids: list[str] | None = None
        if include_document_ranking:
            seen: set[str] = set()
            doc_ranking = []
            for index in order:
                doc_id = self.chunks[int(index)]["doc_id"]
                if doc_id not in seen:
                    seen.add(doc_id)
                    doc_ranking.append(doc_id)
            ordered_chunk_ids = [
                self.chunks[int(index)]["chunk_id"] for index in order
            ]
        return SearchOutcome(
            results=results,
            latency_ms=(searched - started) * 1000,
            embedding_ms=(embedded - started) * 1000,
            search_ms=(searched - embedded) * 1000,
            doc_ranking=doc_ranking,
            ordered_chunk_ids=ordered_chunk_ids,
        )
