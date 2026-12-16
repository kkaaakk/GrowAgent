"""BGE-M3 embedding and reranker loading through FlagEmbedding."""

from __future__ import annotations

import importlib.metadata
import time
from pathlib import Path
from typing import Any

import numpy as np

from experiments.rag.parsing import resolve_repo_path


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _resolve_local_model(path_value: str, label: str) -> Path:
    local_path = resolve_repo_path(path_value)
    if not local_path.is_dir():
        raise FileNotFoundError(
            f"{label} local path not found: {local_path}; "
            "run `python -m experiments.rag.download_models --dest .tmp/rag_models`"
        )
    return local_path


def version_info() -> dict[str, str | None]:
    return {
        name: _package_version(name)
        for name in (
            "FlagEmbedding",
            "torch",
            "transformers",
            "tokenizers",
            "sentence-transformers",
            "numpy",
            "huggingface-hub",
        )
    }


class BgeM3Embedder:
    """Thin wrapper around FlagEmbedding ``BGEM3FlagModel`` (dense vectors)."""

    def __init__(self, config: dict[str, Any]) -> None:
        from FlagEmbedding import BGEM3FlagModel

        emb_cfg = config["embedding"]
        local_path = _resolve_local_model(str(emb_cfg["local_path"]), "embedding model")
        device = str(emb_cfg.get("device", "cpu"))
        started = time.perf_counter()
        self.model = BGEM3FlagModel(
            local_path.as_posix(),
            normalize_embeddings=bool(emb_cfg.get("normalize", True)),
            use_fp16=bool(emb_cfg.get("use_fp16", False)),
            devices=device,
        )
        load_seconds = time.perf_counter() - started
        self.config = config
        self.local_path = local_path
        self.device = device
        self.load_seconds = load_seconds
        self.batch_size = int(emb_cfg.get("batch_size", 8))
        self.max_length = int(emb_cfg.get("max_length", 512))
        self.normalize = bool(emb_cfg.get("normalize", True))
        self.info: dict[str, Any] = {
            "backend": "FlagEmbedding.BGEM3FlagModel",
            "model_name": emb_cfg["model_name"],
            "revision": emb_cfg.get("revision"),
            "local_path": local_path.as_posix(),
            "device": device,
            "use_fp16": bool(emb_cfg.get("use_fp16", False)),
            "batch_size": self.batch_size,
            "max_length": self.max_length,
            "normalize": self.normalize,
            "load_seconds": round(load_seconds, 3),
            "dimension": 1024,
        }

    def encode_documents(self, texts: list[str]) -> tuple[np.ndarray, float]:
        started = time.perf_counter()
        output = self.model.encode(
            texts,
            batch_size=self.batch_size,
            max_length=self.max_length,
            return_dense=True,
            return_sparse=False,
            return_colbert_vecs=False,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        vectors = np.asarray(output["dense_vecs"], dtype=np.float32)
        if vectors.ndim != 2 or vectors.shape[0] != len(texts):
            raise ValueError(
                f"embedding shape {vectors.shape} does not match {len(texts)} chunks"
            )
        if vectors.shape[1] != 1024:
            raise ValueError(f"unexpected BGE-M3 dimension: {vectors.shape[1]}")
        if self.normalize:
            norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            if np.any(~np.isfinite(norms)) or np.any(norms <= 1e-12):
                raise ValueError("embedding norms are invalid")
            vectors = (vectors / norms).astype(np.float32, copy=False)
        return np.ascontiguousarray(vectors, dtype=np.float32), elapsed_ms

    def encode_query(self, query: str) -> np.ndarray:
        output = self.model.encode(
            [query],
            batch_size=1,
            max_length=self.max_length,
            return_dense=True,
            return_sparse=False,
            return_colbert_vecs=False,
        )
        vector = np.asarray(output["dense_vecs"], dtype=np.float32)
        if vector.ndim != 2 or vector.shape[0] != 1 or vector.shape[1] != 1024:
            raise ValueError(f"unexpected query embedding shape: {vector.shape}")
        result = vector[0]
        if not np.all(np.isfinite(result)):
            raise ValueError("query embedding contains non-finite values")
        norm = float(np.linalg.norm(result))
        if norm <= 1e-12:
            raise ValueError("query embedding is a zero vector")
        if self.normalize:
            result = result / norm
        return result.astype(np.float32, copy=False)


def embed_chunks(
    chunks: list[dict[str, Any]],
    embedder: BgeM3Embedder,
    config: dict[str, Any],
) -> tuple[np.ndarray, dict[str, Any]]:
    if not chunks:
        raise ValueError("cannot embed an empty chunk list")
    texts = [str(chunk["text"]) for chunk in chunks]
    truncated = [
        chunk["chunk_id"]
        for chunk in chunks
        if int(chunk.get("input_token_count", 0)) > embedder.max_length
    ]
    vectors, elapsed_ms = embedder.encode_documents(texts)
    finite_mask = np.isfinite(vectors)
    nonfinite_count = int((~finite_mask).sum())
    norms = np.linalg.norm(vectors, axis=1)
    zero_vector_count = int((norms <= 1e-12).sum())
    norm_outlier_count = (
        int((np.abs(norms - 1.0) > 1e-3).sum()) if embedder.normalize else 0
    )
    anomaly_count = nonfinite_count + zero_vector_count + norm_outlier_count
    stats: dict[str, Any] = {
        "vector_count": int(vectors.shape[0]),
        "dimension": int(vectors.shape[1]),
        "dtype": str(vectors.dtype),
        "normalized": embedder.normalize,
        "batch_size": embedder.batch_size,
        "max_length": embedder.max_length,
        "device": embedder.device,
        "norms_min": round(float(norms.min()), 6) if norms.size else None,
        "norms_max": round(float(norms.max()), 6) if norms.size else None,
        "norms_mean": round(float(norms.mean()), 6) if norms.size else None,
        "max_abs_norm_deviation": round(float(np.abs(norms - 1.0).max()), 8)
        if norms.size
        else None,
        "nonfinite_count": nonfinite_count,
        "zero_vector_count": zero_vector_count,
        "norm_outlier_count": norm_outlier_count,
        "anomaly_count": anomaly_count,
        "truncated_chunk_count": len(truncated),
        "truncated_chunk_ids": truncated[:20],
        "input_token_count_max": max(
            (int(chunk.get("input_token_count", 0)) for chunk in chunks),
            default=0,
        ),
        "encode_elapsed_ms": round(elapsed_ms, 3),
    }
    if anomaly_count:
        raise ValueError(f"embedding validation failed: {stats}")
    if truncated:
        # FlagEmbedding silently truncates inputs beyond max_length. The pipeline
        # records the affected chunks explicitly instead of hiding truncation.
        stats["truncation_recorded"] = True
    return vectors, stats


class BgeReranker:
    """Thin wrapper around FlagEmbedding ``FlagReranker``."""

    def __init__(self, config: dict[str, Any]) -> None:
        from FlagEmbedding import FlagReranker

        rerank_cfg = config["reranker"]
        local_path = _resolve_local_model(
            str(rerank_cfg["local_path"]), "reranker model"
        )
        device = str(rerank_cfg.get("device", "cpu"))
        started = time.perf_counter()
        self.model = FlagReranker(
            local_path.as_posix(),
            use_fp16=bool(rerank_cfg.get("use_fp16", False)),
            devices=device,
            max_length=int(rerank_cfg.get("max_length", 1024)),
            normalize=bool(rerank_cfg.get("normalize", True)),
        )
        load_seconds = time.perf_counter() - started
        self.config = config
        self.local_path = local_path
        self.device = device
        self.batch_size = int(rerank_cfg.get("batch_size", 16))
        self.max_length = int(rerank_cfg.get("max_length", 1024))
        self.normalize = bool(rerank_cfg.get("normalize", True))
        self.info: dict[str, Any] = {
            "backend": "FlagEmbedding.FlagReranker",
            "model_name": rerank_cfg["model_name"],
            "revision": rerank_cfg.get("revision"),
            "local_path": local_path.as_posix(),
            "device": device,
            "use_fp16": bool(rerank_cfg.get("use_fp16", False)),
            "batch_size": self.batch_size,
            "max_length": self.max_length,
            "normalize": self.normalize,
            "load_seconds": round(load_seconds, 3),
        }

    def score(self, query: str, passages: list[str]) -> tuple[list[float], float]:
        if not passages:
            return [], 0.0
        import torch

        pairs = [[query, passage] for passage in passages]
        started = time.perf_counter()
        with torch.inference_mode():
            scores = self.model.compute_score(
                pairs,
                batch_size=self.batch_size,
                max_length=self.max_length,
                normalize=self.normalize,
            )
        elapsed_ms = (time.perf_counter() - started) * 1000
        if isinstance(scores, (int, float)):
            score_list = [float(scores)]
        else:
            score_list = [float(score) for score in scores]
        if len(score_list) != len(passages):
            raise ValueError(
                f"reranker returned {len(score_list)} scores for {len(passages)} passages"
            )
        return score_list, elapsed_ms
