"""Token-aware chunking with Docling HybridChunker and LangChain splitters.

Two switchable strategies produce the same unified chunk record schema:

* ``hybrid``    - Docling ``HybridChunker`` over the DoclingDocument structure
                  (Markdown/PDF/PNG). JSON/TXT are wrapped in a plain
                  DoclingDocument built from their native segments.
* ``recursive`` - LangChain ``RecursiveCharacterTextSplitter`` using the
                  embedding model's own tokenizer and character separators.

Chunk lengths are counted with the BAAI/bge-m3 tokenizer.  Every chunk keeps
character offsets and source locators compatible with the existing evaluator.
"""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from collections import Counter
from difflib import SequenceMatcher
from typing import Any

from experiments.rag.indexing import percentile
from experiments.rag.parsing import resolve_repo_path

CHUNKER_SCHEMA_VERSION = 1


def load_tokenizer(config: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    from transformers import AutoTokenizer

    tokenizer_cfg = config["chunking"]["tokenizer"]
    local_path = resolve_repo_path(tokenizer_cfg["local_path"])
    if not local_path.is_dir():
        raise FileNotFoundError(f"tokenizer local_path not found: {local_path}")
    tokenizer = AutoTokenizer.from_pretrained(local_path, local_files_only=True)
    special_ids = tokenizer("", add_special_tokens=True)["input_ids"]
    info = {
        "model_name": tokenizer_cfg["model_name"],
        "local_path": local_path.as_posix(),
        "tokenizer_class": type(tokenizer).__name__,
        "vocab_size": int(getattr(tokenizer, "vocab_size", 0) or len(tokenizer)),
        "model_max_length": int(getattr(tokenizer, "model_max_length", 0)),
        "special_tokens_count": len(special_ids),
        "special_token_ids": special_ids,
    }
    return tokenizer, info


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for index, char in enumerate(text):
        if char == "\n":
            starts.append(index + 1)
    return starts


def _token_count(tokenizer: Any, text: str) -> int:
    return len(tokenizer(text, add_special_tokens=False)["input_ids"])


def _make_span(
    segment: dict[str, Any],
    char_start: int,
    char_end: int,
    line_starts: list[int],
) -> dict[str, Any]:
    span = {
        **segment["locator"],
        "char_start": int(char_start),
        "char_end": int(char_end),
        "line_start": bisect_right(line_starts, int(char_start)),
        "line_end": bisect_right(line_starts, max(int(char_start), int(char_end) - 1)),
    }
    return span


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


def _build_spans_from_range(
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
        spans.append(_make_span(segment, start, end, line_starts))
    return spans


def _find_piece_range(
    segment: dict[str, Any],
    body: str,
) -> tuple[int, int, bool] | None:
    """Locate the part of a chunk body inside a segment's stored text.

    Returns ``(relative_start, relative_end, exact)``.
    """
    seg_text = str(segment["text"])
    if not body:
        return None
    if seg_text in body:
        return 0, len(seg_text), True
    if body in seg_text:
        index = seg_text.find(body)
        return index, index + len(body), True
    stripped = body.strip()
    if stripped and stripped in seg_text:
        index = seg_text.find(stripped)
        return index, index + len(stripped), True
    matcher = SequenceMatcher(None, seg_text, body, autojunk=False)
    blocks = [block for block in matcher.get_matching_blocks() if block.size >= 4]
    if not blocks:
        return None
    blocks.sort(key=lambda block: block.size, reverse=True)
    significant = [block for block in blocks if block.size >= min(8, len(seg_text))]
    if not significant:
        significant = [blocks[0]]
    start = min(block.a for block in significant)
    end = max(block.a + block.size for block in significant)
    return start, end, end - start == len(seg_text)


def _synthetic_docling_document(
    document: dict[str, Any],
) -> tuple[Any, dict[str, dict[str, Any]]]:
    from docling_core.types.doc import DoclingDocument
    from docling_core.types.doc.labels import DocItemLabel

    synthetic = DoclingDocument(name=str(document["doc_id"]))
    refs: dict[str, dict[str, Any]] = {}
    for segment in document["segments"]:
        text = str(segment["text"])
        if not text:
            continue
        item = synthetic.add_text(label=DocItemLabel.TEXT, text=text)
        refs[str(item.self_ref)] = segment
    return synthetic, refs


class _TraversingChunkingProvider:
    """Serializer provider that includes PictureItem children (OCR text)."""

    def __new__(cls) -> Any:
        from docling_core.transforms.chunker.hybrid_chunker import (
            ChunkingSerializerProvider,
        )

        class _Provider(ChunkingSerializerProvider):
            def get_serializer(self, doc: Any) -> Any:
                from docling_core.transforms.chunker.hybrid_chunker import (
                    ChunkingDocSerializer,
                )
                from docling_core.transforms.serializer.markdown import MarkdownParams

                return ChunkingDocSerializer(
                    doc=doc,
                    params=MarkdownParams(
                        traverse_pictures=True,
                        image_placeholder="",
                        escape_underscores=False,
                    ),
                )

        return _Provider()


def _chunk_record(
    *,
    doc_id: str,
    chunk_index: int,
    strategy: str,
    text: str,
    body_text: str,
    token_count: int,
    input_token_count: int,
    spans: list[dict[str, Any]],
    document: dict[str, Any],
    headings: list[str],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    meta = document["metadata"]
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    chunk_id = f"{doc_id}-{chunk_index:04d}-{text_hash[:12]}"
    char_starts = [int(span["char_start"]) for span in spans]
    char_ends = [int(span["char_end"]) for span in spans]
    record: dict[str, Any] = {
        "chunk_id": chunk_id,
        "doc_id": doc_id,
        "chunk_index": chunk_index,
        "strategy": strategy,
        "text": text,
        "body_text": body_text,
        "token_count": int(token_count),
        "input_token_count": int(input_token_count),
        "char_start": min(char_starts) if char_starts else 0,
        "char_end": max(char_ends) if char_ends else 0,
        "headings": list(headings),
        "locator": {
            "file_path": meta["file_path"],
            "file_type": document["file_type"],
            "spans": spans,
            "headings": list(headings),
        },
        "metadata": _chunk_metadata(meta),
        "overlap_chars_with_previous": 0,
        "overlap_tokens_with_previous": 0,
    }
    if extra:
        record.update(extra)
    return record


def chunk_document_hybrid(
    document: dict[str, Any],
    docling_doc: Any,
    chunker: Any,
    tokenizer: Any,
    *,
    max_tokens: int,
    model_input_limit: int | None,
    anomalies: list[dict[str, str]],
    segments_by_ref: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Chunk one DoclingDocument (or synthetic native wrapper) with HybridChunker."""
    from docling_core.types.doc import DoclingDocument

    doc_id = str(document["doc_id"])
    text = str(document["text"])
    if not text.strip() or not document["segments"]:
        return []
    if isinstance(docling_doc, dict):
        docling_doc = DoclingDocument.model_validate(docling_doc)
    line_starts = _line_starts(text)
    segments = document["segments"]
    if segments_by_ref is None:
        segments_by_ref = {}
        for segment in segments:
            ref = segment.get("item_ref")
            if ref:
                segments_by_ref[str(ref)] = segment

    chunks: list[dict[str, Any]] = []
    chunk_index = 0
    table_ref_use: Counter[str] = Counter()
    for raw_chunk in chunker.chunk(docling_doc):
        body = str(raw_chunk.text)
        if not body.strip():
            continue
        contextual = str(chunker.contextualize(raw_chunk))
        headings = [str(h) for h in (raw_chunk.meta.headings or [])]
        token_count = _token_count(tokenizer, contextual)
        input_token_count = len(
            tokenizer(contextual, add_special_tokens=True)["input_ids"]
        )
        refs = [
            str(getattr(item, "self_ref", "") or "")
            for item in raw_chunk.meta.doc_items
            if str(getattr(item, "self_ref", "") or "")
        ]
        spans: list[dict[str, Any]] = []
        span_quality: list[str] = []
        for ref in refs:
            segment = segments_by_ref.get(ref)
            if segment is None:
                if ref.startswith("#/pictures/"):
                    # Picture container without text; OCR children carry refs.
                    continue
                anomalies.append(
                    {
                        "kind": "chunk_item_ref_missing",
                        "detail": f"{doc_id} {ref} not present in parsed segments",
                    }
                )
                continue
            if segment.get("item_type") == "TableItem":
                start = int(segment["char_start"])
                end = int(segment["char_end"])
                span = _make_span(segment, start, end, line_starts)
                span_quality.append("table_item")
                table_ref_use[ref] += 1
                if not spans or spans[-1] != span:
                    spans.append(span)
                continue
            located = _find_piece_range(segment, body)
            if located is None:
                start = int(segment["char_start"])
                end = int(segment["char_end"])
                span = _make_span(segment, start, end, line_starts)
                if segment.get("item_type") == "TableItem":
                    span_quality.append("table_item")
                    table_ref_use[ref] += 1
                else:
                    span_quality.append("approx")
                    anomalies.append(
                        {
                            "kind": "approximate_span",
                            "detail": f"{doc_id} {ref}: chunk body not found inside item text",
                        }
                    )
            else:
                rel_start, rel_end, exact = located
                start = int(segment["char_start"]) + rel_start
                end = int(segment["char_start"]) + rel_end
                span = _make_span(segment, start, end, line_starts)
                span_quality.append("exact" if exact else "partial")
            if spans and spans[-1] == span:
                continue
            spans.append(span)
        if not spans:
            anomalies.append(
                {
                    "kind": "chunk_without_source_span",
                    "detail": f"{doc_id} chunk {chunk_index} lost all source spans",
                }
            )
            continue

        record = _chunk_record(
            doc_id=doc_id,
            chunk_index=chunk_index,
            strategy="hybrid",
            text=contextual,
            body_text=body,
            token_count=token_count,
            input_token_count=input_token_count,
            spans=spans,
            document=document,
            headings=headings,
            extra={
                "source_refs": refs,
                "span_quality": span_quality,
            },
        )
        if token_count > max_tokens:
            anomalies.append(
                {
                    "kind": "chunk_over_token_limit",
                    "detail": f"{doc_id} chunk {chunk_index}: {token_count} > {max_tokens}",
                }
            )
        if model_input_limit and input_token_count > model_input_limit:
            anomalies.append(
                {
                    "kind": "model_input_truncation_risk",
                    "detail": (
                        f"{doc_id} chunk {chunk_index}: {input_token_count} input tokens "
                        f"> embedding max_length {model_input_limit}"
                    ),
                }
            )
        chunks.append(record)
        chunk_index += 1
    for ref, count in table_ref_use.items():
        if count > 1:
            anomalies.append(
                {
                    "kind": "table_item_split_across_chunks",
                    "detail": f"{doc_id} {ref} appears in {count} chunks; table locator covers whole table",
                }
            )
    return chunks


def _chunk_document_recursive(
    document: dict[str, Any],
    splitter: Any,
    tokenizer: Any,
    *,
    max_tokens: int,
    model_input_limit: int | None,
    anomalies: list[dict[str, str]],
) -> list[dict[str, Any]]:
    doc_id = str(document["doc_id"])
    text = str(document["text"])
    if not text.strip() or not document["segments"]:
        return []
    line_starts = _line_starts(text)
    documents = splitter.create_documents([text])
    chunks: list[dict[str, Any]] = []
    chunk_index = 0
    for piece_doc in documents:
        piece = str(piece_doc.page_content)
        if not piece.strip():
            continue
        start_index = int(piece_doc.metadata.get("start_index", 0))
        char_start = start_index
        if text[char_start : char_start + len(piece)] != piece:
            found = text.find(piece, max(0, start_index - 8))
            if found < 0:
                found = text.find(piece)
            if found < 0:
                anomalies.append(
                    {
                        "kind": "recursive_span_not_found",
                        "detail": f"{doc_id} chunk {chunk_index} text not found in parsed text",
                    }
                )
                continue
            char_start = found
        char_end = char_start + len(piece)
        spans = _build_spans_from_range(document, line_starts, char_start, char_end)
        if not spans:
            anomalies.append(
                {
                    "kind": "chunk_without_source_span",
                    "detail": f"{doc_id} chunk {chunk_index} has no overlapping source segment",
                }
            )
            continue
        token_count = _token_count(tokenizer, piece)
        input_token_count = len(tokenizer(piece, add_special_tokens=True)["input_ids"])
        headings: list[str] = []
        for span in spans:
            heading_path = span.get("heading_path")
            if heading_path:
                headings = [str(item) for item in heading_path]
                break
        if token_count > max_tokens:
            anomalies.append(
                {
                    "kind": "chunk_over_token_limit",
                    "detail": f"{doc_id} chunk {chunk_index}: {token_count} > {max_tokens}",
                }
            )
        if model_input_limit and input_token_count > model_input_limit:
            anomalies.append(
                {
                    "kind": "model_input_truncation_risk",
                    "detail": (
                        f"{doc_id} chunk {chunk_index}: {input_token_count} input tokens "
                        f"> embedding max_length {model_input_limit}"
                    ),
                }
            )
        chunks.append(
            _chunk_record(
                doc_id=doc_id,
                chunk_index=chunk_index,
                strategy="recursive",
                text=piece,
                body_text=piece,
                token_count=token_count,
                input_token_count=input_token_count,
                spans=spans,
                document=document,
                headings=headings,
                extra={"source_refs": [], "span_quality": ["exact"] * len(spans)},
            )
        )
        chunk_index += 1
    for index in range(1, len(chunks)):
        previous = chunks[index - 1]
        current = chunks[index]
        overlap_start = max(int(previous["char_start"]), int(current["char_start"]))
        overlap_end = min(int(previous["char_end"]), int(current["char_end"]))
        if overlap_end > overlap_start:
            overlap_text = text[overlap_start:overlap_end]
            current["overlap_chars_with_previous"] = overlap_end - overlap_start
            current["overlap_tokens_with_previous"] = _token_count(tokenizer, overlap_text)
    return chunks


def chunk_documents(
    parsed_documents: list[dict[str, Any]],
    docling_docs: dict[str, dict[str, Any]],
    tokenizer: Any,
    config: dict[str, Any],
    *,
    strategy: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    chunk_cfg = config["chunking"]
    selected = strategy or str(chunk_cfg.get("strategy", "hybrid"))
    if selected not in {"hybrid", "recursive"}:
        raise ValueError(f"unsupported chunking strategy: {selected}")
    model_input_limit = int(config["embedding"].get("max_length", 512))
    anomalies: list[dict[str, str]] = []
    all_chunks: list[dict[str, Any]] = []
    documents_without_chunks: list[dict[str, Any]] = []

    chunker = None
    splitter = None
    if selected == "hybrid":
        from docling.chunking import HybridChunker
        from docling_core.transforms.chunker.tokenizer.huggingface import (
            HuggingFaceTokenizer,
        )

        hybrid_cfg = chunk_cfg.get("hybrid", {})
        max_tokens = int(hybrid_cfg.get("max_tokens", 480))
        hf_tokenizer = HuggingFaceTokenizer(tokenizer=tokenizer, max_tokens=max_tokens)
        chunker = HybridChunker(
            tokenizer=hf_tokenizer,
            serializer_provider=_TraversingChunkingProvider(),
            merge_peers=bool(hybrid_cfg.get("merge_peers", True)),
            repeat_table_header=bool(hybrid_cfg.get("repeat_table_header", True)),
        )
    else:
        from langchain_text_splitters import RecursiveCharacterTextSplitter

        recursive_cfg = chunk_cfg.get("recursive", {})
        max_tokens = int(recursive_cfg.get("chunk_size", 480))
        splitter = RecursiveCharacterTextSplitter.from_huggingface_tokenizer(
            tokenizer,
            chunk_size=max_tokens,
            chunk_overlap=int(recursive_cfg.get("chunk_overlap", 64)),
            add_start_index=True,
            separators=list(
                recursive_cfg.get(
                    "separators",
                    ["\n\n", "\n", "。", "；", "，", ",", ".", " ", ""],
                )
            ),
        )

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
        doc_id = str(document["doc_id"])
        doc_anomalies: list[dict[str, str]] = []
        if selected == "hybrid":
            docling_doc = docling_docs.get(doc_id)
            native_refs: dict[str, dict[str, Any]] | None = None
            if docling_doc is None:
                # JSON/TXT native documents have no Docling parse payload.
                docling_doc, native_refs = _synthetic_docling_document(document)
            chunks = chunk_document_hybrid(
                document,
                docling_doc,
                chunker,
                tokenizer,
                max_tokens=max_tokens,
                model_input_limit=model_input_limit,
                anomalies=doc_anomalies,
                segments_by_ref=native_refs,
            )
        else:
            chunks = _chunk_document_recursive(
                document,
                splitter,
                tokenizer,
                max_tokens=max_tokens,
                model_input_limit=model_input_limit,
                anomalies=doc_anomalies,
            )
        for anomaly in doc_anomalies:
            anomalies.append({"doc_id": doc_id, **anomaly})
        if not chunks:
            documents_without_chunks.append(
                {
                    "doc_id": doc_id,
                    "status": "no_chunks",
                    "error": "no token-bearing text",
                }
            )
            continue
        all_chunks.extend(chunks)

    summary = summarize_chunks(
        all_chunks,
        parsed_total=len(parsed_documents),
        documents_without_chunks=documents_without_chunks,
        anomalies=anomalies,
        strategy=selected,
    )
    return all_chunks, summary


def summarize_chunks(
    chunks: list[dict[str, Any]],
    *,
    parsed_total: int | None = None,
    documents_without_chunks: list[dict[str, Any]] | None = None,
    anomalies: list[dict[str, str]] | None = None,
    strategy: str = "hybrid",
) -> dict[str, Any]:
    token_counts = [int(chunk["token_count"]) for chunk in chunks]
    input_tokens = [int(chunk["input_token_count"]) for chunk in chunks]
    text_chars = [len(chunk["text"]) for chunk in chunks]
    overlap_chars = sum(int(chunk["overlap_chars_with_previous"]) for chunk in chunks)
    overlap_tokens = sum(
        int(chunk["overlap_tokens_with_previous"]) for chunk in chunks
    )
    total_chars = sum(text_chars)
    total_tokens = sum(token_counts)
    by_file_type: dict[str, int] = {}
    for chunk in chunks:
        file_type = str(chunk["metadata"].get("file_type"))
        by_file_type[file_type] = by_file_type.get(file_type, 0) + 1
    anomaly_counts = Counter(item["kind"] for item in (anomalies or []))
    summary: dict[str, Any] = {
        "strategy": strategy,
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
        "anomaly_counts": dict(sorted(anomaly_counts.items())),
        "anomalies": list(anomalies or []),
    }
    if parsed_total is not None:
        summary["documents_total"] = parsed_total
    if documents_without_chunks is not None:
        summary["documents_without_chunks"] = documents_without_chunks
    return summary
