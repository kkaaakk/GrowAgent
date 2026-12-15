"""Token-window chunking, embedding and local NumPy index storage."""

from __future__ import annotations

import hashlib
import json
import logging
from bisect import bisect_right
from pathlib import Path
from typing import Any

import numpy as np

CHUNKER_VERSION = 1
_TOKENIZER_LOGGER = logging.getLogger("transformers.tokenization_utils_base")


class TokenLimitExceeded(ValueError):
    """Raised when a chunk plus special tokens exceeds the model input limit."""


def resolve_model_snapshot(model_name: str) -> tuple[str, str]:
    """Resolve the model snapshot locally first, then fall back to the Hub."""
    from huggingface_hub import snapshot_download

    try:
        snapshot = snapshot_download(model_name, local_files_only=True)
        return snapshot, "local_cache"
    except Exception:
        snapshot = snapshot_download(model_name)
        return snapshot, "hub_download"


def _read_json_if_exists(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def load_tokenizer_and_model_info(config: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Load the model tokenizer and record verified model limits."""
    from transformers import AutoTokenizer

    model_name = str(config["embedding"]["model_name"])
    snapshot, source = resolve_model_snapshot(model_name)
    snapshot_path = Path(snapshot)
    tokenizer = AutoTokenizer.from_pretrained(snapshot)
    raw_config = _read_json_if_exists(snapshot_path / "config.json")
    sentence_bert_config = _read_json_if_exists(snapshot_path / "sentence_bert_config.json")
    pooling_config = _read_json_if_exists(snapshot_path / "1_Pooling" / "config.json")

    max_position_embeddings = int(raw_config.get("max_position_embeddings", 512))
    sentence_max_seq_length = int(
        sentence_bert_config.get("max_seq_length", max_position_embeddings)
    )
    tokenizer_model_max_length = int(getattr(tokenizer, "model_max_length", sentence_max_seq_length))
    if tokenizer_model_max_length > 1_000_000:
        tokenizer_model_max_length = sentence_max_seq_length
    effective_limit = min(
        sentence_max_seq_length,
        max_position_embeddings,
        tokenizer_model_max_length,
    )
    special_ids = tokenizer("", add_special_tokens=True)["input_ids"]
    special_count = len(special_ids)
    dimension = int(
        pooling_config.get(
            "word_embedding_dimension",
            raw_config.get("hidden_size", 0),
        )
    )
    model_info: dict[str, Any] = {
        "model_name": model_name,
        "revision": snapshot_path.name,
        "snapshot_path": Path(snapshot).as_posix(),
        "snapshot_source": source,
        "model_type": raw_config.get("model_type"),
        "max_position_embeddings": max_position_embeddings,
        "sentence_max_seq_length": sentence_max_seq_length,
        "tokenizer_model_max_length": tokenizer_model_max_length,
        "effective_max_input_tokens": effective_limit,
        "special_tokens_count": special_count,
        "special_token_ids": special_ids,
        "dimension": dimension,
        "tokenizer_class": type(tokenizer).__name__,
        "vocab_size": int(getattr(tokenizer, "vocab_size", 0) or len(tokenizer)),
    }
    return tokenizer, model_info


def load_embedding_model(
    config: dict[str, Any],
    model_info: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Load the SentenceTransformer model from the resolved snapshot."""
    import torch
    from sentence_transformers import SentenceTransformer

    if model_info is None:
        _, model_info = load_tokenizer_and_model_info(config)
    device = config["embedding"].get("device")
    if not device:
        device = "cuda" if torch.cuda.is_available() else "cpu"
    model = SentenceTransformer(model_info["snapshot_path"], device=str(device))
    actual_max_seq_length = int(model.max_seq_length)
    get_dim = getattr(model, "get_embedding_dimension", None)
    if get_dim is None:
        get_dim = model.get_sentence_embedding_dimension
    actual_dimension = int(get_dim())
    if actual_max_seq_length != int(model_info["sentence_max_seq_length"]):
        raise ValueError(
            "Model max_seq_length mismatch: "
            f"{actual_max_seq_length} != {model_info['sentence_max_seq_length']}"
        )
    if actual_dimension != int(model_info["dimension"]):
        raise ValueError(
            f"Model dimension mismatch: {actual_dimension} != {model_info['dimension']}"
        )
    updated = dict(model_info)
    updated["device"] = str(device)
    updated["max_seq_length"] = actual_max_seq_length
    updated["effective_max_input_tokens"] = min(
        actual_max_seq_length,
        int(model_info["max_position_embeddings"]),
        int(model_info["tokenizer_model_max_length"]),
    )
    return model, updated


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for index, char in enumerate(text):
        if char == "\n":
            starts.append(index + 1)
    return starts


def _build_chunk_spans(
    document: dict[str, Any],
    line_starts: list[int],
    char_start: int,
    char_end: int,
) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    for segment in document["segments"]:
        seg_start = int(segment["char_start"])
        seg_end = int(segment["char_end"])
        start = max(char_start, seg_start)
        end = min(char_end, seg_end)
        if end <= start:
            continue
        span = {
            **segment["locator"],
            "char_start": start,
            "char_end": end,
            "line_start": bisect_right(line_starts, start),
            "line_end": bisect_right(line_starts, end - 1),
        }
        spans.append(span)
    return spans


def _chunk_metadata(meta: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "title",
        "file_path",
        "file_type",
        "category",
        "organization",
        "data_origin",
        "source_group",
        "source_status",
        "version",
        "language",
        "event_tags",
    )
    return {key: meta.get(key) for key in keys}


def chunk_document(
    document: dict[str, Any],
    tokenizer: Any,
    model_info: dict[str, Any],
    *,
    chunk_size: int,
    chunk_overlap: int,
) -> list[dict[str, Any]]:
    """Split one parsed document into fixed token windows (never across docs)."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise ValueError("chunk_overlap must be in [0, chunk_size)")
    special_tokens_count = int(model_info["special_tokens_count"])
    max_input_tokens = int(model_info["effective_max_input_tokens"])
    if chunk_size + special_tokens_count > max_input_tokens:
        raise TokenLimitExceeded(
            f"chunk_size={chunk_size} + {special_tokens_count} special tokens "
            f"exceeds model input limit {max_input_tokens}"
        )

    text = document["text"]
    if not text.strip() or not document["segments"]:
        return []
    # The whole document is tokenized only to obtain character offsets; the
    # model itself never receives it. Silence the tokenizer's length warning.
    previous_log_level = _TOKENIZER_LOGGER.level
    _TOKENIZER_LOGGER.setLevel(logging.ERROR)
    try:
        encoding = tokenizer(
            text,
            add_special_tokens=False,
            return_offsets_mapping=True,
        )
    finally:
        _TOKENIZER_LOGGER.setLevel(previous_log_level)
    offsets = encoding["offset_mapping"]
    n_tokens = len(offsets)
    if n_tokens == 0:
        return []

    stride = chunk_size - chunk_overlap
    line_starts = _line_starts(text)
    meta = document["metadata"]
    doc_id = document["doc_id"]
    chunks: list[dict[str, Any]] = []
    start_idx = 0
    chunk_index = 0

    while start_idx < n_tokens:
        end_idx = min(start_idx + chunk_size, n_tokens)
        chunk_text = ""
        content_tokens = 0
        while True:
            char_start = int(offsets[start_idx][0])
            char_end = int(offsets[end_idx - 1][1])
            chunk_text = text[char_start:char_end] if char_end > char_start else ""
            if not chunk_text.strip():
                if end_idx < n_tokens:
                    end_idx += 1
                    continue
                content_tokens = 0
                break
            retokenized_ids = tokenizer(chunk_text, add_special_tokens=False)["input_ids"]
            content_tokens = len(retokenized_ids)
            if content_tokens <= chunk_size or end_idx <= start_idx + 1:
                break
            end_idx -= 1

        if chunk_text.strip():
            if content_tokens > chunk_size:
                raise TokenLimitExceeded(
                    f"{doc_id}: retokenized chunk has {content_tokens} tokens > {chunk_size}"
                )
            input_tokens = len(
                tokenizer(chunk_text, add_special_tokens=True)["input_ids"]
            )
            if input_tokens > max_input_tokens:
                raise TokenLimitExceeded(
                    f"{doc_id} chunk {chunk_index}: {input_tokens} tokens with special "
                    f"tokens exceeds model input limit {max_input_tokens}"
                )
            spans = _build_chunk_spans(document, line_starts, char_start, char_end)
            if not spans:
                raise ValueError(f"{doc_id}: chunk has no source spans")
            text_hash = hashlib.sha256(chunk_text.encode("utf-8")).hexdigest()
            chunk_id = f"{doc_id}-{chunk_index:04d}-{text_hash[:12]}"
            chunks.append(
                {
                    "chunk_id": chunk_id,
                    "doc_id": doc_id,
                    "chunk_index": chunk_index,
                    "text": chunk_text,
                    "token_count": content_tokens,
                    "input_token_count": input_tokens,
                    "char_start": char_start,
                    "char_end": char_end,
                    "locator": {
                        "file_path": meta["file_path"],
                        "file_type": document["file_type"],
                        "spans": spans,
                    },
                    "metadata": _chunk_metadata(meta),
                    "overlap_chars_with_previous": 0,
                    "overlap_tokens_with_previous": 0,
                }
            )
            chunk_index += 1
        if end_idx >= n_tokens:
            break
        start_idx += stride

    for index in range(1, len(chunks)):
        previous = chunks[index - 1]
        current = chunks[index]
        overlap_end = min(int(previous["char_end"]), int(current["char_end"]))
        overlap_start = int(current["char_start"])
        if overlap_end > overlap_start:
            overlap_text = text[overlap_start:overlap_end]
            current["overlap_chars_with_previous"] = overlap_end - overlap_start
            current["overlap_tokens_with_previous"] = len(
                tokenizer(overlap_text, add_special_tokens=False)["input_ids"]
            )
    return chunks


def chunk_documents(
    parsed_documents: list[dict[str, Any]],
    tokenizer: Any,
    model_info: dict[str, Any],
    config: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    chunk_cfg = config["chunking"]
    chunk_size = int(chunk_cfg["chunk_size"])
    chunk_overlap = int(chunk_cfg["chunk_overlap"])
    all_chunks: list[dict[str, Any]] = []
    documents_without_chunks: list[dict[str, Any]] = []
    for document in parsed_documents:
        if document["status"] != "ok":
            documents_without_chunks.append(
                {
                    "doc_id": document["doc_id"],
                    "status": document["status"],
                    "error": document["error"],
                }
            )
            continue
        chunks = chunk_document(
            document,
            tokenizer,
            model_info,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
        if not chunks:
            documents_without_chunks.append(
                {
                    "doc_id": document["doc_id"],
                    "status": "no_chunks",
                    "error": "no token-bearing text",
                }
            )
            continue
        all_chunks.extend(chunks)
    summary = summarize_chunks(all_chunks)
    summary["documents_total"] = len(parsed_documents)
    summary["documents_with_chunks"] = len(
        {chunk["doc_id"] for chunk in all_chunks}
    )
    summary["documents_without_chunks"] = documents_without_chunks
    return all_chunks, summary


def percentile(values: list[float], quantile: float) -> float:
    """Linear-interpolation percentile on a non-empty sequence."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * quantile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return float(ordered[lower] * (1 - fraction) + ordered[upper] * fraction)


def summarize_chunks(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    token_counts = [int(chunk["token_count"]) for chunk in chunks]
    input_tokens = [int(chunk["input_token_count"]) for chunk in chunks]
    text_chars = [len(chunk["text"]) for chunk in chunks]
    overlap_chars = sum(int(chunk["overlap_chars_with_previous"]) for chunk in chunks)
    overlap_tokens = sum(int(chunk["overlap_tokens_with_previous"]) for chunk in chunks)
    total_chars = sum(text_chars)
    total_tokens = sum(token_counts)
    by_file_type: dict[str, int] = {}
    for chunk in chunks:
        file_type = str(chunk["metadata"].get("file_type"))
        by_file_type[file_type] = by_file_type.get(file_type, 0) + 1
    return {
        "chunk_count": len(chunks),
        "documents_with_chunks": len({chunk["doc_id"] for chunk in chunks}),
        "by_file_type": dict(sorted(by_file_type.items())),
        "token_count_min": min(token_counts) if token_counts else 0,
        "token_count_mean": round(total_tokens / len(chunks), 3) if chunks else 0.0,
        "token_count_p50": round(percentile(token_counts, 0.50), 3) if chunks else 0.0,
        "token_count_p95": round(percentile(token_counts, 0.95), 3) if chunks else 0.0,
        "token_count_max": max(token_counts) if token_counts else 0,
        "input_token_count_max": max(input_tokens) if input_tokens else 0,
        "chunk_text_chars_total": total_chars,
        "chunk_text_chars_mean": round(total_chars / len(chunks), 3) if chunks else 0.0,
        "overlap_extra_chars": overlap_chars,
        "overlap_extra_tokens": overlap_tokens,
        "overlap_extra_char_ratio": round(overlap_chars / total_chars, 4)
        if total_chars
        else 0.0,
        "overlap_extra_token_ratio": round(overlap_tokens / total_tokens, 4)
        if total_tokens
        else 0.0,
    }


def write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_chunks(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def embed_chunks(
    chunks: list[dict[str, Any]],
    model: Any,
    model_info: dict[str, Any],
    config: dict[str, Any],
) -> tuple[np.ndarray, dict[str, Any]]:
    """Embed chunk texts in batches, normalize, validate and return float32 rows."""
    import time

    if not chunks:
        raise ValueError("cannot embed an empty chunk list")
    batch_size = int(config["embedding"].get("batch_size", 64))
    normalize = bool(config["embedding"].get("normalize", True))
    texts = [chunk["text"] for chunk in chunks]
    started = time.perf_counter()
    vectors = model.encode(
        texts,
        batch_size=batch_size,
        normalize_embeddings=normalize,
        convert_to_numpy=True,
        show_progress_bar=False,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000
    array = np.asarray(vectors, dtype=np.float32)
    expected_dimension = int(model_info["dimension"])
    if array.ndim != 2 or array.shape[0] != len(chunks):
        raise ValueError(
            f"embedding shape {array.shape} does not match {len(chunks)} chunks"
        )
    if array.shape[1] != expected_dimension:
        raise ValueError(
            f"embedding dimension {array.shape[1]} != model dimension {expected_dimension}"
        )
    finite_mask = np.isfinite(array)
    nonfinite_count = int((~finite_mask).sum())
    norms = np.linalg.norm(array, axis=1)
    zero_vector_count = int((norms <= 1e-12).sum())
    abs_deviation = np.abs(norms - 1.0)
    norm_outlier_count = (
        int((abs_deviation > 1e-3).sum()) if normalize else 0
    )
    anomaly_count = nonfinite_count + zero_vector_count + norm_outlier_count
    stats: dict[str, Any] = {
        "vector_count": int(array.shape[0]),
        "dimension": int(array.shape[1]),
        "dtype": str(array.dtype),
        "normalized": normalize,
        "batch_size": batch_size,
        "device": model_info.get("device"),
        "norms_min": round(float(norms.min()), 6) if norms.size else None,
        "norms_max": round(float(norms.max()), 6) if norms.size else None,
        "norms_mean": round(float(norms.mean()), 6) if norms.size else None,
        "norms_std": round(float(norms.std()), 8) if norms.size else None,
        "max_abs_norm_deviation": round(float(abs_deviation.max()), 8)
        if norms.size
        else None,
        "nonfinite_count": nonfinite_count,
        "zero_vector_count": zero_vector_count,
        "norm_outlier_count": norm_outlier_count,
        "anomaly_count": anomaly_count,
        "elapsed_ms": round(elapsed_ms, 3),
    }
    if anomaly_count:
        raise ValueError(f"embedding validation failed: {stats}")
    return np.ascontiguousarray(array, dtype=np.float32), stats


def save_embeddings(path: Path, embeddings: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    np.save(path, np.asarray(embeddings, dtype=np.float32))


def load_embeddings(path: Path, expected_rows: int) -> np.ndarray:
    array = np.load(path)
    array = np.asarray(array, dtype=np.float32)
    if array.ndim != 2:
        raise ValueError(f"embeddings must be 2-D, got shape {array.shape}")
    if array.shape[0] != expected_rows:
        raise ValueError(
            f"embeddings rows {array.shape[0]} != chunk count {expected_rows}"
        )
    return array
