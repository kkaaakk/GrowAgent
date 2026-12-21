"""BGE-M3 embedding and optional BGE reranker for the production RAG chain."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from time import perf_counter

import numpy as np

from por.config import Settings

log = logging.getLogger(__name__)


class EmbeddingError(ValueError):
    pass


def _resolve(path_value: str, label: str) -> Path:
    path = Path(path_value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.is_dir():
        raise EmbeddingError(
            f"{label} path not found: {path}. "
            "Run `python -m experiments.rag.download_models --models bge-m3`."
        )
    return path


class BgeM3Embedder:
    def __init__(self, settings: Settings):
        from FlagEmbedding import BGEM3FlagModel

        local_path = _resolve(settings.rag_embedding_path, "Embedding model")
        self.model = BGEM3FlagModel(
            local_path.as_posix(),
            normalize_embeddings=True,
            use_fp16=False,
            devices=settings.rag_embedding_device,
        )
        self.batch_size = settings.rag_embedding_batch_size
        self.max_length = settings.rag_embedding_max_length
        self.lock = threading.Lock()
        self.info = {
            "model": settings.rag_embedding_model,
            "path": local_path.as_posix(),
            "device": settings.rag_embedding_device,
            "max_length": self.max_length,
            "dimension": 1024,
        }

    def encode_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            raise EmbeddingError("Cannot embed an empty chunk list.")
        with self.lock:
            output = self.model.encode(
                texts,
                batch_size=self.batch_size,
                max_length=self.max_length,
                return_dense=True,
                return_sparse=False,
                return_colbert_vecs=False,
            )
        vectors = np.asarray(output["dense_vecs"], dtype=np.float32)
        if vectors.ndim != 2 or vectors.shape[0] != len(texts):
            raise EmbeddingError(
                f"Embedding shape {vectors.shape} does not match {len(texts)} chunks."
            )
        if vectors.shape[1] != 1024:
            raise EmbeddingError(f"Unexpected BGE-M3 dimension: {vectors.shape[1]}")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if np.any(~np.isfinite(norms)) or np.any(norms <= 1e-12):
            raise EmbeddingError("Embedding norms are invalid.")
        return np.ascontiguousarray(vectors / norms, dtype=np.float32)

    def encode_query(self, query: str) -> np.ndarray:
        with self.lock:
            output = self.model.encode(
                [query],
                batch_size=1,
                max_length=self.max_length,
                return_dense=True,
                return_sparse=False,
                return_colbert_vecs=False,
            )
        vector = np.asarray(output["dense_vecs"], dtype=np.float32)
        if vector.ndim != 2 or vector.shape != (1, 1024):
            raise EmbeddingError(f"Unexpected query embedding shape: {vector.shape}")
        result = vector[0]
        norm = float(np.linalg.norm(result))
        if not np.all(np.isfinite(result)) or norm <= 1e-12:
            raise EmbeddingError("Query embedding is invalid.")
        return (result / norm).astype(np.float32, copy=False)


class BgeReranker:
    def __init__(self, settings: Settings):
        from FlagEmbedding import FlagReranker

        local_path = _resolve(settings.rag_reranker_path, "Reranker model")
        self.model = FlagReranker(
            local_path.as_posix(),
            use_fp16=False,
            devices=settings.rag_embedding_device,
            max_length=512,
            normalize=True,
        )
        self.lock = threading.Lock()

    def score(self, query: str, passages: list[str]) -> list[float]:
        if not passages:
            return []
        import torch

        pairs = [[query, passage] for passage in passages]
        with self.lock, torch.inference_mode():
            scores = self.model.compute_score(
                pairs, batch_size=4, max_length=512, normalize=True
            )
        if isinstance(scores, (int, float)):
            return [float(scores)]
        return [float(score) for score in scores]


_EMBEDDER: BgeM3Embedder | None = None
_EMBEDDER_KEY: tuple | None = None
_RERANKER: BgeReranker | None = None
_RERANKER_KEY: tuple | None = None
_LOAD_LOCK = threading.Lock()


def embedder(settings: Settings):
    global _EMBEDDER, _EMBEDDER_KEY
    if settings.cloud:
        from por.rag.bailian import cloud_embedder

        return cloud_embedder(settings)
    key = (
        settings.rag_embedding_path,
        settings.rag_embedding_device,
        settings.rag_embedding_batch_size,
        settings.rag_embedding_max_length,
    )
    with _LOAD_LOCK:
        if _EMBEDDER is None or _EMBEDDER_KEY != key:
            started = perf_counter()
            _EMBEDDER = BgeM3Embedder(settings)
            _EMBEDDER_KEY = key
            log.info(
                "Loaded BGE-M3 in %.1fs path=%s",
                perf_counter() - started,
                settings.rag_embedding_path,
            )
        return _EMBEDDER


def reranker(settings: Settings) -> BgeReranker:
    global _RERANKER, _RERANKER_KEY
    key = (settings.rag_reranker_path, settings.rag_embedding_device)
    with _LOAD_LOCK:
        if _RERANKER is None or _RERANKER_KEY != key:
            _RERANKER = BgeReranker(settings)
            _RERANKER_KEY = key
        return _RERANKER


def embed_chunks(settings: Settings, texts: list[str]) -> np.ndarray:
    return embedder(settings).encode_documents(texts)
