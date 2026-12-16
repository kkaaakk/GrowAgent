"""Phase 04.2.2 mature RAG component chain entry point.

Stages (each stage reuses upstream artifacts via fingerprints unless --force):

    parse  -> chunks -> embeddings -> Milvus index -> 30-question evaluation

Minimal baseline (experiments.rag.run / .tmp/rag_experiments/baseline) is left
untouched so both chains remain independently runnable.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from experiments.rag import evaluation
from experiments.rag.components_chunking import (
    CHUNKER_SCHEMA_VERSION,
    chunk_documents,
    load_tokenizer,
)
from experiments.rag.components_embedding import (
    BgeM3Embedder,
    BgeReranker,
    embed_chunks,
)
from experiments.rag.components_embedding import (
    version_info as embedding_version_info,
)
from experiments.rag.components_milvus import (
    ComponentSearchOutcome,
    MilvusIndex,
    MilvusRetriever,
    build_retriever,
)
from experiments.rag.components_parsing import (
    PARSER_SCHEMA_VERSION,
    docling_versions,
    parse_all_documents,
    summarize_parsing,
)
from experiments.rag.components_report import render_components_report
from experiments.rag.indexing import (
    load_chunks,
    load_embeddings,
    save_embeddings,
    write_jsonl,
)
from experiments.rag.parsing import (
    load_metadata,
    read_jsonl,
    resolve_repo_path,
)
from experiments.rag.run import (
    _git_info,
    _package_version,
    canonical_sha256,
    compute_data_info,
    file_sha256,
    write_json,
)

STAGE_COMMANDS = ("parse", "chunk", "embed", "index", "search", "evaluate", "all")


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    config_path = (
        Path(path) if path else Path(__file__).with_name("components_config.yaml")
    )
    if not config_path.is_absolute():
        config_path = Path.cwd() / config_path
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("components_config.yaml must define a mapping")
    return config


def _file_info(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return {"bytes": path.stat().st_size, "sha256": file_sha256(path)}


def _read_manifest(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _parsed_records_valid(path: Path, metadata_rows: list[dict[str, Any]]) -> bool:
    try:
        records = read_jsonl(path)
    except Exception:
        return False
    expected = [str(row["doc_id"]) for row in metadata_rows]
    return [str(record.get("doc_id")) for record in records] == expected


def _docling_docs_valid(path: Path) -> bool:
    try:
        records = read_jsonl(path)
    except Exception:
        return False
    ids = [str(record.get("doc_id")) for record in records]
    return len(ids) == len(set(ids))


def _load_docling_docs(path: Path) -> dict[str, dict[str, Any]]:
    docs: dict[str, dict[str, Any]] = {}
    for record in read_jsonl(path):
        docs[str(record["doc_id"])] = record["document"]
    return docs


def _environment_info() -> dict[str, Any]:
    packages = {
        name: _package_version(name)
        for name in (
            "numpy",
            "pillow",
            "pymupdf",
            "PyYAML",
            "pytest",
            "pydantic",
            "docling",
            "docling-slim",
            "docling-core",
            "docling-ibm-models",
            "docling-parse",
            "rapidocr",
            "onnxruntime",
            "FlagEmbedding",
            "pymilvus",
            "langchain-text-splitters",
            "langchain-core",
            "torch",
            "transformers",
            "tokenizers",
            "sentence-transformers",
            "huggingface-hub",
        )
    }
    try:
        import psutil

        ram_gb = round(psutil.virtual_memory().total / (1024**3), 2)
        cpu_count = int(os.cpu_count() or 0)
    except Exception:
        ram_gb = None
        cpu_count = int(os.cpu_count() or 0)
    try:
        import torch

        cuda_available = bool(torch.cuda.is_available())
        cuda_version = torch.version.cuda
    except Exception:
        cuda_available = False
        cuda_version = None
    gpu_name = None
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            gpu_name = result.stdout.strip().splitlines()[0]
    except Exception:
        pass
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "packages": packages,
        "docling_versions": docling_versions(),
        "embedding_versions": embedding_version_info(),
        "hardware": {
            "cpu_count": cpu_count,
            "ram_total_gb": ram_gb,
            "nvidia_gpu": gpu_name,
            "torch_cuda_available": cuda_available,
            "torch_cuda_version": cuda_version,
        },
    }


def _model_dirs_valid(config: dict[str, Any]) -> None:
    for key in ("embedding", "reranker"):
        if key not in config:
            continue
        path = resolve_repo_path(config[key]["local_path"])
        if not path.is_dir():
            raise FileNotFoundError(f"{key} model directory missing: {path}")


def compute_parse_fingerprint(
    config: dict[str, Any],
    doc_entries: list[dict[str, Any]],
) -> str:
    parsing_cfg = config.get("parsing", {})
    return canonical_sha256(
        {
            "parser_schema_version": parsing_cfg.get("schema_version", PARSER_SCHEMA_VERSION),
            "code_parser_schema_version": PARSER_SCHEMA_VERSION,
            "docling_config": parsing_cfg.get("docling", {}),
            "docling_versions": docling_versions(),
            "documents": sorted(
                [
                    entry["doc_id"],
                    entry["file_path"],
                    entry["file_type"],
                    entry["sha256"],
                ]
                for entry in doc_entries
            ),
        }
    )


def compute_chunk_fingerprint(
    config: dict[str, Any],
    strategy: str,
    parse_fingerprint: str,
) -> str:
    chunk_cfg = config["chunking"]
    tokenizer_cfg = chunk_cfg.get("tokenizer", {})
    return canonical_sha256(
        {
            "chunker_schema_version": chunk_cfg.get("schema_version", CHUNKER_SCHEMA_VERSION),
            "code_chunker_schema_version": CHUNKER_SCHEMA_VERSION,
            "strategy": strategy,
            "hybrid": chunk_cfg.get("hybrid", {}),
            "recursive": chunk_cfg.get("recursive", {}),
            "tokenizer_model": tokenizer_cfg.get("model_name"),
            "parse_fingerprint": parse_fingerprint,
            "docling_core_version": _package_version("docling-core"),
            "langchain_text_splitters_version": _package_version(
                "langchain-text-splitters"
            ),
            "tokenizers_version": _package_version("tokenizers"),
            "transformers_version": _package_version("transformers"),
        }
    )


def compute_embedding_fingerprint(
    config: dict[str, Any],
    chunk_fingerprint: str,
) -> str:
    emb_cfg = config["embedding"]
    return canonical_sha256(
        {
            "chunk_fingerprint": chunk_fingerprint,
            "model_name": emb_cfg.get("model_name"),
            "revision": emb_cfg.get("revision"),
            "max_length": emb_cfg.get("max_length"),
            "normalize": emb_cfg.get("normalize", True),
            "use_fp16": emb_cfg.get("use_fp16", False),
            "flagembedding_version": _package_version("FlagEmbedding"),
            "torch_version": _package_version("torch"),
            "transformers_version": _package_version("transformers"),
            "tokenizers_version": _package_version("tokenizers"),
        }
    )


def compute_index_fingerprint(
    config: dict[str, Any],
    strategy: str,
    embedding_fingerprint: str,
) -> str:
    milvus_cfg = dict(config["milvus"])
    milvus_cfg.pop("timeout_seconds", None)
    milvus_cfg.pop("uri", None)
    milvus_cfg.pop("token", None)
    return canonical_sha256(
        {
            "embedding_fingerprint": embedding_fingerprint,
            "strategy": strategy,
            "milvus_config": milvus_cfg,
            "pymilvus_version": _package_version("pymilvus"),
        }
    )


def stage_parse(
    config: dict[str, Any],
    metadata_rows: list[dict[str, Any]],
    doc_entries: list[dict[str, Any]],
    manifest: dict[str, Any],
    previous_manifest: dict[str, Any],
    *,
    force: bool,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    output_dir = resolve_repo_path(config["experiment"]["output_dir"])
    parsed_path = output_dir / "parsed.jsonl"
    docling_path = output_dir / "docling_docs.jsonl"
    fingerprint = compute_parse_fingerprint(config, doc_entries)
    prev = previous_manifest.get("parsing", {})
    reusable = (
        not force
        and parsed_path.is_file()
        and docling_path.is_file()
        and prev.get("fingerprint") == fingerprint
        and (prev.get("stage") or {}).get("status") in {"completed", "reused"}
        and _parsed_records_valid(parsed_path, metadata_rows)
        and _docling_docs_valid(docling_path)
    )
    if reusable:
        records = read_jsonl(parsed_path)
        docling_docs = _load_docling_docs(docling_path)
        stats = prev["stage"].get("stats") or summarize_parsing(records)
        stage = {
            "status": "reused",
            "cache_hit": True,
            "elapsed_seconds": 0.0,
            "build_elapsed_seconds": float(
                (prev.get("stage") or {}).get(
                    "build_elapsed_seconds",
                    (prev.get("stage") or {}).get("elapsed_seconds", 0.0),
                )
            ),
            "stats": stats,
        }
    else:
        started = time.perf_counter()
        records, docling_rows, stats = parse_all_documents(config, metadata_rows)
        elapsed = time.perf_counter() - started
        write_jsonl(parsed_path, records)
        write_jsonl(docling_path, docling_rows)
        docling_docs = {
            str(row["doc_id"]): row["document"] for row in docling_rows
        }
        stage = {
            "status": "completed",
            "cache_hit": False,
            "elapsed_seconds": round(elapsed, 3),
            "build_elapsed_seconds": round(elapsed, 3),
            "stats": stats,
        }
    manifest["parsing"] = {
        "fingerprint": fingerprint,
        "stage": stage,
        "versions": docling_versions(),
        "artifacts": {
            "parsed": "parsed.jsonl",
            "docling_documents": "docling_docs.jsonl",
        },
    }
    overall = stage["stats"]["overall"]
    print(
        "parse: "
        f"total={overall['total']} ok={overall['ok']} empty={overall['empty']} "
        f"failed={overall['failed']} cache_hit={stage['cache_hit']} "
        f"elapsed={stage['elapsed_seconds']}s"
    )
    return records, docling_docs


def stage_chunk(
    config: dict[str, Any],
    strategy: str,
    parsed_records: list[dict[str, Any]],
    docling_docs: dict[str, dict[str, Any]],
    manifest: dict[str, Any],
    previous_manifest: dict[str, Any],
    parse_fingerprint: str,
    *,
    force: bool,
) -> list[dict[str, Any]]:
    output_dir = resolve_repo_path(config["experiment"]["output_dir"])
    chunks_path = output_dir / f"chunks_{strategy}.jsonl"
    fingerprint = compute_chunk_fingerprint(config, strategy, parse_fingerprint)
    tokenizer, tokenizer_info = load_tokenizer(config)
    prev = previous_manifest.get("strategies", {}).get(strategy, {})
    prev_chunk = prev.get("chunking", {})
    reusable = (
        not force
        and chunks_path.is_file()
        and prev_chunk.get("fingerprint") == fingerprint
        and (prev_chunk.get("stage") or {}).get("status") in {"completed", "reused"}
        and (prev_chunk.get("stage") or {}).get("stats") is not None
    )
    if reusable:
        try:
            chunks = load_chunks(chunks_path)
            if not chunks:
                reusable = False
        except Exception:
            reusable = False
            chunks = []
    if reusable:
        stats = prev_chunk["stage"]["stats"]
        stage = {
            "status": "reused",
            "cache_hit": True,
            "elapsed_seconds": 0.0,
            "build_elapsed_seconds": float(
                prev_chunk["stage"].get(
                    "build_elapsed_seconds",
                    prev_chunk["stage"].get("elapsed_seconds", 0.0),
                )
            ),
            "stats": stats,
        }
    else:
        started = time.perf_counter()
        chunks, stats = chunk_documents(
            parsed_records,
            docling_docs,
            tokenizer,
            config,
            strategy=strategy,
        )
        elapsed = time.perf_counter() - started
        write_jsonl(chunks_path, chunks)
        stage = {
            "status": "completed",
            "cache_hit": False,
            "elapsed_seconds": round(elapsed, 3),
            "build_elapsed_seconds": round(elapsed, 3),
            "stats": stats,
        }
    strategy_entry = manifest.setdefault("strategies", {}).setdefault(strategy, {})
    strategy_entry["chunking"] = {
        "fingerprint": fingerprint,
        "tokenizer": tokenizer_info,
        "component": (
            "Docling HybridChunker"
            if strategy == "hybrid"
            else "LangChain RecursiveCharacterTextSplitter"
        ),
        "stage": stage,
        "artifacts": {"chunks": f"chunks_{strategy}.jsonl"},
    }
    print(
        f"chunk[{strategy}]: chunks={stage['stats']['chunk_count']} "
        f"documents={stage['stats']['documents_with_chunks']} "
        f"cache_hit={stage['cache_hit']} elapsed={stage['elapsed_seconds']}s "
        f"anomalies={stage['stats'].get('anomaly_counts')}"
    )
    return chunks


def stage_embed(
    config: dict[str, Any],
    strategy: str,
    chunks: list[dict[str, Any]],
    manifest: dict[str, Any],
    previous_manifest: dict[str, Any],
    chunk_fingerprint: str,
    *,
    force: bool,
    embedder: BgeM3Embedder | None = None,
) -> tuple[np.ndarray, BgeM3Embedder | None]:
    output_dir = resolve_repo_path(config["experiment"]["output_dir"])
    embeddings_path = output_dir / f"embeddings_{strategy}.npy"
    fingerprint = compute_embedding_fingerprint(config, chunk_fingerprint)
    prev_strategy = previous_manifest.get("strategies", {}).get(strategy, {})
    prev_embed = prev_strategy.get("embedding", {})
    reusable = (
        not force
        and embeddings_path.is_file()
        and prev_embed.get("fingerprint") == fingerprint
        and prev_embed.get("chunk_fingerprint") == chunk_fingerprint
        and (prev_embed.get("stage") or {}).get("status") in {"completed", "reused"}
        and (prev_embed.get("stage") or {}).get("stats") is not None
    )
    embeddings: np.ndarray | None = None
    if reusable:
        try:
            embeddings = load_embeddings(embeddings_path, len(chunks))
            if embeddings.shape[1] != 1024 or not np.all(np.isfinite(embeddings)):
                reusable = False
                embeddings = None
        except Exception:
            reusable = False
            embeddings = None
    if reusable and embeddings is not None:
        stats = dict(prev_embed["stage"]["stats"])
        stats["file_bytes"] = embeddings_path.stat().st_size
        stage = {
            "status": "reused",
            "cache_hit": True,
            "elapsed_seconds": 0.0,
            "build_elapsed_seconds": float(
                prev_embed["stage"].get(
                    "build_elapsed_seconds",
                    prev_embed["stage"].get("elapsed_seconds", 0.0),
                )
            ),
            "stats": stats,
        }
        embed_model_info = prev_embed.get("model", {})
    else:
        started = time.perf_counter()
        if embedder is None:
            embedder = BgeM3Embedder(config)
        embeddings, stats = embed_chunks(chunks, embedder, config)
        save_embeddings(embeddings_path, embeddings)
        elapsed = time.perf_counter() - started
        stats["file_bytes"] = embeddings_path.stat().st_size
        stats["model_load_seconds"] = round(embedder.load_seconds, 3)
        stats["model_name"] = embedder.info["model_name"]
        stats["revision"] = embedder.info.get("revision")
        stage = {
            "status": "completed",
            "cache_hit": False,
            "elapsed_seconds": round(elapsed, 3),
            "build_elapsed_seconds": round(elapsed, 3),
            "stats": stats,
        }
        embed_model_info = embedder.info
    strategy_entry = manifest.setdefault("strategies", {}).setdefault(strategy, {})
    strategy_entry["embedding"] = {
        "fingerprint": fingerprint,
        "chunk_fingerprint": chunk_fingerprint,
        "model": embed_model_info,
        "stage": stage,
        "artifacts": {"embeddings": f"embeddings_{strategy}.npy"},
    }
    print(
        f"embed[{strategy}]: vectors={stage['stats'].get('vector_count')} "
        f"dim={stage['stats'].get('dimension')} "
        f"cache_hit={stage['cache_hit']} elapsed={stage['elapsed_seconds']}s "
        f"encode_ms={stage['stats'].get('encode_elapsed_ms')} "
        f"truncated={stage['stats'].get('truncated_chunk_count', 0)}"
    )
    return embeddings, embedder


def stage_index(
    config: dict[str, Any],
    strategy: str,
    chunks: list[dict[str, Any]],
    embeddings: np.ndarray,
    manifest: dict[str, Any],
    previous_manifest: dict[str, Any],
    embedding_fingerprint: str,
    *,
    force: bool,
) -> dict[str, Any]:
    fingerprint = compute_index_fingerprint(config, strategy, embedding_fingerprint)
    index = MilvusIndex(config, strategy, dim=int(embeddings.shape[1]))
    prev_strategy = previous_manifest.get("strategies", {}).get(strategy, {})
    prev_index = prev_strategy.get("index", {})
    index.connect()
    try:
        reusable = False
        if (
            not force
            and prev_index.get("fingerprint") == fingerprint
            and (prev_index.get("stage") or {}).get("status") in {"completed", "reused"}
            and (prev_index.get("stage") or {}).get("stats") is not None
        ):
            try:
                if index.has_collection() and index.count_rows() == len(chunks):
                    reusable = True
            except Exception:
                reusable = False
        if reusable:
            stats = dict(prev_index["stage"]["stats"])
            stats["collection"] = index.describe()
            stats["row_count"] = index.count_rows()
            stage = {
                "status": "reused",
                "cache_hit": True,
                "elapsed_seconds": 0.0,
                "build_elapsed_seconds": float(
                    prev_index["stage"].get(
                        "build_elapsed_seconds",
                        prev_index["stage"].get("elapsed_seconds", 0.0),
                    )
                ),
                "stats": stats,
            }
        else:
            started = time.perf_counter()
            stats = index.build(chunks, embeddings)
            elapsed = time.perf_counter() - started
            stats["file_bytes_embeddings"] = None
            stage = {
                "status": "completed",
                "cache_hit": False,
                "elapsed_seconds": round(elapsed, 3),
                "build_elapsed_seconds": round(elapsed, 3),
                "stats": stats,
            }
        strategy_entry = manifest.setdefault("strategies", {}).setdefault(strategy, {})
        strategy_entry["index"] = {
            "fingerprint": fingerprint,
            "embedding_fingerprint": embedding_fingerprint,
            "stage": stage,
            "collection": index.collection_name,
        }
        timings = stage["stats"].get("timings_ms", {})
        print(
            f"index[{strategy}]: collection={index.collection_name} "
            f"rows={stage['stats'].get('row_count')} "
            f"cache_hit={stage['cache_hit']} elapsed={stage['elapsed_seconds']}s "
            f"timings_ms={timings}"
        )
        return stage["stats"]
    finally:
        index.close()


def _customize_metrics(
    metrics: dict[str, Any],
    *,
    mode: str,
    strategy: str,
    config: dict[str, Any],
    collection_name: str,
    reranker_info: dict[str, Any] | None,
) -> None:
    ks = list(metrics["ks"])
    retrieval_cfg = config["retrieval"]
    score_kinds = {
        "dense": "Milvus dense COSINE similarity",
        "bm25": "Milvus BM25 score with Chinese analyzer",
        "hybrid": "Milvus Hybrid Search RRFRanker score (dense + BM25)",
        "hybrid_rerank": "BAAI/bge-reranker-v2-m3 rerank score",
    }
    definitions = metrics.setdefault("metric_definitions", {})
    definitions["document_ranking"] = (
        "All chunks are ranked by descending retrieval score "
        f"({score_kinds[mode]}), then deduplicated by doc_id keeping the "
        "first (best-ranked) chunk per document."
    )
    definitions["evidence_ranking"] = (
        "Evidence-level metrics use the raw chunk ranking returned by the "
        f"{mode} retriever. A gold evidence item is matched by a chunk only "
        "under the frozen Phase 04.2.1 rules (doc_id equality, compatible "
        "locator span, and complete evidence text inside the compatible span "
        "slice of the parsed text); no rule was relaxed."
    )
    definitions["ks_evaluated"] = ks
    definitions["latency"] = (
        "Retrieval-only wall-clock latency per query (ms), excluding model "
        "loading, index loading and evaluation matching; P50/P95 by linear "
        "interpolation over the 30 queries."
    )
    definitions["unanswerable"] = (
        "4 unanswerable questions are excluded from Recall/Hit denominators; "
        "only retrieval results and score distributions "
        f"({score_kinds[mode]}) are recorded (no refusal threshold)."
    )
    metrics["retrieval_configuration"] = {
        "strategy": strategy,
        "mode": mode,
        "candidate_k": int(retrieval_cfg.get("candidate_k", 20)),
        "rrf_k": int(retrieval_cfg.get("rrf_k", 60)),
        "top_k_evaluated": max(ks),
        "score_kind": score_kinds[mode],
        "milvus_collection": collection_name,
        "filter_expr": retrieval_cfg.get("filter_expr"),
        "reranker": reranker_info if mode == "hybrid_rerank" else None,
    }
    latency = metrics["overall"]["latency_ms"]
    scope_map = {
        "dense": "query embedding (FlagEmbedding BGE-M3 dense, L2 normalized) + Milvus dense search + Top-K assembly",
        "bm25": "Milvus BM25 full-text search (Chinese analyzer) + Top-K assembly; no query embedding",
        "hybrid": "query embedding + Milvus hybrid search (dense COSINE + BM25, RRFRanker) + Top-K assembly",
        "hybrid_rerank": "query embedding + Milvus hybrid search + BGE-reranker-v2-m3 candidate scoring + Top-K assembly",
    }
    latency["timer_scope"] = (
        f"per query: {scope_map[mode]}; excludes model loading, collection "
        "loading, document-ranking deduplication and evaluation matching"
    )


class PrecomputedQueryEmbedder:
    """Replay query vectors measured while the embedder was loaded alone."""

    def __init__(
        self,
        vectors: dict[str, np.ndarray],
        embedding_ms_by_query: dict[str, float],
    ) -> None:
        self.vectors = vectors
        self.embedding_ms_by_query = embedding_ms_by_query

    def encode_query(self, query: str) -> np.ndarray:
        if query not in self.vectors:
            raise KeyError(f"query embedding not precomputed: {query[:40]}")
        return self.vectors[query]


def run_evaluations(
    config: dict[str, Any],
    strategy: str,
    parsed_records: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    manifest: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    output_dir = resolve_repo_path(config["experiment"]["output_dir"])
    eval_root = output_dir / f"eval_{strategy}"
    questions = evaluation.load_dev_questions(config)
    modes = list(config["retrieval"].get("configs", []))
    for mode in modes:
        if mode not in MilvusRetriever.MODES:
            raise ValueError(f"unsupported retrieval mode in config: {mode}")
    embed_modes = {"dense", "hybrid", "hybrid_rerank"}
    needs_embedder = any(mode in embed_modes for mode in modes)
    pre_rerank_modes = [mode for mode in modes if mode != "hybrid_rerank"]
    rerank_modes = [mode for mode in modes if mode == "hybrid_rerank"]

    embedder: BgeM3Embedder | None = None
    if needs_embedder:
        embedder = BgeM3Embedder(config)
        manifest.setdefault("models", {})["embedding"] = embedder.info
    index = MilvusIndex(config, strategy)
    index.connect()
    metrics_by_mode: dict[str, dict[str, Any]] = {}
    try:
        strategy_entry = manifest.setdefault("strategies", {}).setdefault(strategy, {})
        evaluations_entry = strategy_entry.setdefault("evaluations", {})

        def evaluate_mode(mode: str, mode_embedder: Any, mode_reranker: Any) -> None:
            retriever = build_retriever(
                mode,
                config,
                index,
                embedder=mode_embedder,
                reranker=mode_reranker,
            )
            started = time.perf_counter()
            records, metrics = evaluation.evaluate_questions(
                questions,
                parsed_records,
                chunks,
                retriever,
                config,
            )
            elapsed = time.perf_counter() - started
            logs = retriever.query_logs
            if len(logs) != len(records):
                raise RuntimeError(
                    f"query log count {len(logs)} != evaluation record count {len(records)}"
                )
            for record, log in zip(records, logs, strict=True):
                record["retrieval"]["retrieval_mode"] = mode
                record["retrieval"]["candidate_count"] = int(log["candidate_count"])
                record["retrieval"]["rerank_ms"] = round(float(log["rerank_ms"]), 3)
            rerank_times = [float(log["rerank_ms"]) for log in logs]
            latency = metrics["overall"]["latency_ms"]
            latency["rerank_mean_ms"] = (
                round(float(np.mean(rerank_times)), 3) if rerank_times else 0.0
            )
            latency["rerank_p50_ms"] = (
                round(float(np.percentile(rerank_times, 50)), 3)
                if rerank_times
                else 0.0
            )
            latency["rerank_p95_ms"] = (
                round(float(np.percentile(rerank_times, 95)), 3)
                if rerank_times
                else 0.0
            )
            reranker_info = (
                mode_reranker.info
                if mode == "hybrid_rerank" and mode_reranker is not None
                else None
            )
            _customize_metrics(
                metrics,
                mode=mode,
                strategy=strategy,
                config=config,
                collection_name=index.collection_name,
                reranker_info=reranker_info,
            )
            if mode == "hybrid_rerank":
                metrics["retrieval_configuration"]["query_embedding_timing_note"] = (
                    "BGE-M3 query vectors and per-query embedding latency were "
                    "measured with only the embedder loaded, then replayed for "
                    "rerank retrieval to avoid holding both models in memory; "
                    "the measured embedding_ms is included in total latency."
                )
            mode_dir = eval_root / mode
            mode_dir.mkdir(parents=True, exist_ok=True)
            results_path = mode_dir / "results.jsonl"
            metrics_path = mode_dir / "metrics.json"
            write_jsonl(results_path, records)
            write_json(metrics_path, metrics)
            metrics_by_mode[mode] = metrics
            overall = metrics["overall"]
            doc = overall["document_metrics"]
            ev = overall["evidence_metrics"]
            other = overall["other_metrics"]
            evaluations_entry[mode] = {
                "status": "completed",
                "cache_hit": False,
                "elapsed_seconds": round(elapsed, 3),
                "retrieval": metrics["retrieval_configuration"],
                "metrics_path": f"eval_{strategy}/{mode}/metrics.json",
                "results_path": f"eval_{strategy}/{mode}/results.jsonl",
                "summary": {
                    "hit@5": doc.get("hit@5"),
                    "hit@20": doc.get("hit@20"),
                    "recall@20": doc.get("recall@20"),
                    "mrr@10": doc.get("mrr@10"),
                    "evidence_recall@20": ev.get("evidence_recall@20"),
                    "all_evidence_hit@20": ev.get("all_evidence_hit@20"),
                    "excluded_source_rate@20": other.get("excluded_source_rate@20"),
                    "duplicate_document_rate@20": other.get("duplicate_document_rate@20"),
                    "latency_mean_ms": overall["latency_ms"].get("mean"),
                    "rerank_mean_ms": overall["latency_ms"].get("rerank_mean_ms"),
                    "missed_evidence_top20": metrics["failure_analysis"][
                        "missed_evidence_total"
                    ],
                },
            }
            print(
                f"evaluate[{strategy}/{mode}]: "
                f"Hit@5={doc.get('hit@5')} Hit@20={doc.get('hit@20')} "
                f"EvRecall@20={ev.get('evidence_recall@20')} "
                f"AllEvHit@20={ev.get('all_evidence_hit@20')} "
                f"latency_mean_ms={overall['latency_ms'].get('mean')} "
                f"rerank_mean_ms={overall['latency_ms'].get('rerank_mean_ms')}"
            )

        for mode in pre_rerank_modes:
            evaluate_mode(mode, embedder if mode in embed_modes else None, None)

        if rerank_modes:
            assert embedder is not None
            query_vectors: dict[str, np.ndarray] = {}
            query_timings: dict[str, float] = {}
            for question in questions:
                query_text = str(question["question"])
                if query_text in query_vectors:
                    continue
                embed_started = time.perf_counter()
                vector = embedder.encode_query(query_text)
                query_timings[query_text] = (
                    time.perf_counter() - embed_started
                ) * 1000
                query_vectors[query_text] = vector
            # Release BGE-M3 before loading the reranker (CPU memory limits).
            del embedder
            embedder = None
            gc.collect()
            reranker = BgeReranker(config)
            manifest.setdefault("models", {})["reranker"] = reranker.info
            replay_embedder = PrecomputedQueryEmbedder(
                query_vectors, query_timings
            )
            for mode in rerank_modes:
                evaluate_mode(mode, replay_embedder, reranker)
            del reranker, replay_embedder, query_vectors, query_timings
            reranker = None
            gc.collect()
    finally:
        index.close()
        gc.collect()
    return metrics_by_mode


def load_baseline_metrics(config: dict[str, Any]) -> dict[str, Any] | None:
    baseline_dir = resolve_repo_path(".tmp/rag_experiments/baseline")
    path = baseline_dir / "metrics.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _collect_outputs(output_dir: Path, strategy: str) -> dict[str, Any]:
    names = [
        "parsed.jsonl",
        "docling_docs.jsonl",
        f"chunks_{strategy}.jsonl",
        f"embeddings_{strategy}.npy",
        f"report_{strategy}.md",
    ]
    outputs: dict[str, Any] = {}
    for name in names:
        info = _file_info(output_dir / name)
        if info:
            outputs[name] = info
    eval_root = output_dir / f"eval_{strategy}"
    if eval_root.is_dir():
        for mode_dir in sorted(path for path in eval_root.iterdir() if path.is_dir()):
            for name in ("results.jsonl", "metrics.json"):
                path = mode_dir / name
                info = _file_info(path)
                if info:
                    outputs[f"eval_{strategy}/{mode_dir.name}/{name}"] = info
    return outputs


def execute(
    config: dict[str, Any],
    command: str = "all",
    *,
    strategy: str | None = None,
    force: bool = False,
    query: str | None = None,
    mode: str | None = None,
    k: int | None = None,
) -> dict[str, Any]:
    if command not in STAGE_COMMANDS:
        raise ValueError(f"unsupported command: {command}")
    if command == "search" and not query:
        raise ValueError("--query is required for search")
    selected_strategy = strategy or str(
        config.get("chunking", {}).get("strategy", "hybrid")
    )
    if selected_strategy not in {"hybrid", "recursive"}:
        raise ValueError(f"unsupported chunking strategy: {selected_strategy}")
    _model_dirs_valid(config)
    output_dir = resolve_repo_path(config["experiment"]["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / "manifest.json"
    previous_manifest = _read_manifest(manifest_path)
    metadata_rows = load_metadata(config)
    data_info, doc_entries = compute_data_info(config, metadata_rows)

    manifest: dict[str, Any] = {
        "experiment": config["experiment"].get("name", "components"),
        "phase": "04.2.2",
        "command": command,
        "strategy": selected_strategy,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "git": _git_info(),
        "config": config,
        "data": data_info,
        "environment": _environment_info(),
        "parsing": previous_manifest.get("parsing", {}),
        "models": previous_manifest.get("models", {}),
        "strategies": previous_manifest.get("strategies", {}),
    }

    parsed_records: list[dict[str, Any]] | None = None
    docling_docs: dict[str, dict[str, Any]] | None = None
    chunks: list[dict[str, Any]] | None = None
    embeddings: np.ndarray | None = None
    embedder: BgeM3Embedder | None = None
    parse_fp: str | None = None
    chunk_fp: str | None = None
    embedding_fp: str | None = None

    if command in {
        "parse",
        "chunk",
        "embed",
        "index",
        "evaluate",
        "all",
    }:
        parsed_records, docling_docs = stage_parse(
            config,
            metadata_rows,
            doc_entries,
            manifest,
            previous_manifest,
            force=force,
        )
        parse_fp = manifest["parsing"]["fingerprint"]
    else:
        # search reuses existing parse manifest fingerprint without reparsing.
        parse_fp = manifest.get("parsing", {}).get("fingerprint")

        if not parse_fp:
            raise RuntimeError("parse stage has not been run; run `parse` first")

    if command in {"chunk", "embed", "index", "evaluate", "all"}:
        assert parsed_records is not None and docling_docs is not None and parse_fp
        chunks = stage_chunk(
            config,
            selected_strategy,
            parsed_records,
            docling_docs,
            manifest,
            previous_manifest,
            parse_fp,
            force=force,
        )
        chunk_fp = manifest["strategies"][selected_strategy]["chunking"][
            "fingerprint"
        ]

    if command in {"embed", "index", "evaluate", "all"}:
        assert chunks is not None and chunk_fp
        embeddings, embedder = stage_embed(
            config,
            selected_strategy,
            chunks,
            manifest,
            previous_manifest,
            chunk_fp,
            force=force,
        )
        embedding_fp = manifest["strategies"][selected_strategy]["embedding"][
            "fingerprint"
        ]

    if command in {"index", "search", "evaluate", "all"}:
        if chunks is None:
            chunks_path = output_dir / f"chunks_{selected_strategy}.jsonl"
            if not chunks_path.is_file():
                raise RuntimeError(
                    f"chunks not found: {chunks_path}; run `chunk` first"
                )
            chunks = load_chunks(chunks_path)
        if embeddings is None:
            embeddings_path = output_dir / f"embeddings_{selected_strategy}.npy"
            if not embeddings_path.is_file():
                raise RuntimeError(
                    f"embeddings not found: {embeddings_path}; run `embed` first"
                )
            embeddings = load_embeddings(embeddings_path, len(chunks))
        strategy_entry = manifest["strategies"].get(selected_strategy, {})
        embedding_fp = embedding_fp or strategy_entry.get("embedding", {}).get(
            "fingerprint"
        )
        chunk_fp = chunk_fp or strategy_entry.get("chunking", {}).get("fingerprint")
        if not embedding_fp:
            embedding_fp = compute_embedding_fingerprint(config, chunk_fp or "")
        if command != "search":
            stage_index(
                config,
                selected_strategy,
                chunks,
                embeddings,
                manifest,
                previous_manifest,
                embedding_fp,
                force=force,
            )
        elif not (
            manifest.get("strategies", {})
            .get(selected_strategy, {})
            .get("index", {})
        ):
            index = MilvusIndex(config, selected_strategy)
            try:
                index.connect()
                if not index.has_collection() or index.count_rows() != len(chunks):
                    raise RuntimeError(
                        f"Milvus collection {index.collection_name} is not ready; run `index` first"
                    )
            finally:
                index.close()

    if command == "search":
        assert chunks is not None and embeddings is not None
        selected_mode = mode or "dense"
        if selected_mode not in MilvusRetriever.MODES:
            raise ValueError(f"unsupported retrieval mode: {selected_mode}")
        local_embedder = None
        if selected_mode in {"dense", "hybrid", "hybrid_rerank"}:
            local_embedder = embedder or BgeM3Embedder(config)
        local_reranker = BgeReranker(config) if selected_mode == "hybrid_rerank" else None
        index = MilvusIndex(config, selected_strategy)
        index.connect()
        try:
            retriever = build_retriever(
                selected_mode,
                config,
                index,
                embedder=local_embedder,
                reranker=local_reranker,
            )
            top_k = int(k if k is not None else config["retrieval"].get("top_k", 10))
            outcome: ComponentSearchOutcome = retriever.search(query or "", k=top_k)
            payload = {
                "query": query,
                "mode": selected_mode,
                "strategy": selected_strategy,
                "k": top_k,
                "candidate_count": outcome.candidate_count,
                "latency_ms": round(outcome.latency_ms, 3),
                "embedding_ms": round(outcome.embedding_ms, 3),
                "search_ms": round(outcome.search_ms, 3),
                "rerank_ms": round(outcome.rerank_ms, 3),
                "results": outcome.results,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        finally:
            index.close()
        manifest["generated_at"] = datetime.now().astimezone().isoformat(
            timespec="seconds"
        )
        write_json(manifest_path, manifest)
        return manifest

    metrics_by_mode: dict[str, dict[str, Any]] | None = None
    if command in {"evaluate", "all"}:
        assert parsed_records is not None and chunks is not None
        # Drop any embedder kept from the embedding stage so evaluation can
        # manage CPU model lifetime itself.
        embedder = None
        gc.collect()
        metrics_by_mode = run_evaluations(
            config,
            selected_strategy,
            parsed_records,
            chunks,
            manifest,
        )
        baseline_metrics = load_baseline_metrics(config)
        manifest["generated_at"] = datetime.now().astimezone().isoformat(
            timespec="seconds"
        )
        report = render_components_report(
            manifest,
            selected_strategy,
            metrics_by_mode,
            baseline_metrics,
        )
        report_path = output_dir / f"report_{selected_strategy}.md"
        report_path.write_text(report, encoding="utf-8")
        print(f"report: {report_path}")

    manifest["generated_at"] = datetime.now().astimezone().isoformat(
        timespec="seconds"
    )
    manifest.setdefault("outputs", {})[selected_strategy] = _collect_outputs(
        output_dir, selected_strategy
    )
    write_json(manifest_path, manifest)
    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Phase 04.2.2 mature RAG component experiments"
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="all",
        choices=list(STAGE_COMMANDS),
        help="stage to run (default: all)",
    )
    parser.add_argument(
        "--strategy",
        choices=["hybrid", "recursive"],
        default=None,
        help="chunking strategy override (default: config chunking.strategy)",
    )
    parser.add_argument("--config", default=None, help="path to components config yaml")
    parser.add_argument("--force", action="store_true", help="ignore cached artifacts")
    parser.add_argument("--query", default=None, help="query text for search")
    parser.add_argument(
        "--mode",
        choices=["dense", "bm25", "hybrid", "hybrid_rerank"],
        default=None,
        help="retrieval mode for search",
    )
    parser.add_argument("--k", type=int, default=None, help="Top-K for search")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "search" and not args.query:
        parser.error("search requires --query")
    config = load_config(args.config)
    execute(
        config,
        args.command,
        strategy=args.strategy,
        force=args.force,
        query=args.query,
        mode=args.mode,
        k=args.k,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
