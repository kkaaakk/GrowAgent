"""Engineering tests for the Phase 04.2.2 RAG component chain.

Requires the experiment-only virtual environment (`.venv-rag`).  In the
production runtime environment the module is skipped so existing tests are
unaffected.  Tests that need large local models or a running Milvus skip
individually when those resources are unavailable.
"""

from __future__ import annotations

import copy
import importlib.util
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

_REQUIRED_FOR_TESTS = (
    "numpy",
    "yaml",
    "docling",
    "docling_core",
    "transformers",
    "FlagEmbedding",
    "pymilvus",
    "langchain_text_splitters",
)
if any(importlib.util.find_spec(name) is None for name in _REQUIRED_FOR_TESTS):
    pytest.skip(
        "RAG component experiment dependencies are not installed; use .venv-rag",
        allow_module_level=True,
    )

import numpy as np  # noqa: E402

from experiments.rag import evaluation  # noqa: E402
from experiments.rag.components_chunking import (  # noqa: E402
    chunk_documents,
    load_tokenizer,
)
from experiments.rag.components_embedding import embed_chunks  # noqa: E402
from experiments.rag.components_milvus import (  # noqa: E402
    MilvusIndex,
    MilvusRetriever,
    build_retriever,
)
from experiments.rag.components_parsing import (  # noqa: E402
    DoclingParser,
    parse_document_docling,
    parse_document_native,
)
from experiments.rag.components_run import load_config  # noqa: E402
from experiments.rag.parsing import resolve_repo_path  # noqa: E402


@pytest.fixture(scope="session")
def components_config() -> dict[str, Any]:
    return load_config()


def _artifacts_available(config: dict[str, Any]) -> bool:
    path = resolve_repo_path(config["parsing"]["docling"]["artifacts_path"])
    return path.is_dir()


def _tokenizer_available(config: dict[str, Any]) -> bool:
    return resolve_repo_path(config["chunking"]["tokenizer"]["local_path"]).is_dir()


def _milvus_available(config: dict[str, Any]) -> bool:
    from pymilvus import MilvusClient

    try:
        client = MilvusClient(uri=config["milvus"]["uri"], timeout=3)
        client.get_server_version()
        client.close()
        return True
    except Exception:
        return False


def _meta(doc_id: str, file_path: str, file_type: str) -> dict[str, Any]:
    return {
        "doc_id": doc_id,
        "file_path": file_path,
        "file_type": file_type,
        "title": doc_id,
        "category": "test",
        "organization": "test-org",
        "data_origin": "synthetic",
        "source_group": "TEST",
        "source_status": "authoritative",
        "version": "1.0",
        "language": "zh",
        "sha256": "unused",
    }


def test_docling_markdown_preserves_heading_path_and_offsets(
    components_config: dict[str, Any], tmp_path: Path
) -> None:
    if not _artifacts_available(components_config):
        pytest.skip("Docling artifacts directory is unavailable")
    knowledge_dir = tmp_path / "knowledge"
    knowledge_dir.mkdir()
    markdown = (
        "# 测试制度\n\n总则内容。\n\n## 工单检查\n\n"
        "线下交接签名时间为 09:06。\n\n### 补充\n\n补充说明文本。\n"
    )
    (knowledge_dir / "doc.md").write_text(markdown, encoding="utf-8")
    config = copy.deepcopy(components_config)
    config["data"]["knowledge_dir"] = str(knowledge_dir)
    parser = DoclingParser(config)
    record, docling_doc = parse_document_docling(
        _meta("T001", "doc.md", "md"), config, parser
    )
    assert record["status"] == "ok"
    assert docling_doc is not None
    by_text = {segment["text"]: segment for segment in record["segments"]}
    target = next(
        segment
        for text, segment in by_text.items()
        if "线下交接签名时间" in text
    )
    assert target["locator"] == {
        "file_type": "md",
        "heading_path": ["测试制度", "工单检查"],
    }
    assert record["text"][target["char_start"] : target["char_end"]] == target["text"]
    nested = by_text["补充说明文本。"]
    assert nested["locator"]["heading_path"] == [
        "测试制度",
        "工单检查",
        "补充",
    ]


def test_docling_pdf_table_cells_keep_locator_and_text(
    components_config: dict[str, Any],
) -> None:
    if not _artifacts_available(components_config):
        pytest.skip("Docling artifacts directory is unavailable")
    pdf = (
        resolve_repo_path(components_config["data"]["knowledge_dir"])
        / "compliance/lz-delivery-remedy-matrix.pdf"
    )
    if not pdf.is_file():
        pytest.skip("sample PDF not in repository")
    parser = DoclingParser(components_config)
    record, _ = parse_document_docling(
        _meta("T002", "compliance/lz-delivery-remedy-matrix.pdf", "pdf"),
        components_config,
        parser,
    )
    assert record["status"] == "ok"
    table_segments = [
        segment
        for segment in record["segments"]
        if segment.get("item_type") == "TableItem"
    ]
    assert table_segments
    table_text = table_segments[0]["text"]
    assert "有书面承诺且已超期 免费改约 交付专员" in table_text.replace("\n", " ")
    assert "|" not in table_text
    locator = table_segments[0]["locator"]
    assert locator["file_type"] == "pdf"
    assert locator["page"] == 1
    assert locator["coordinate_system"] == "pdf_points_top_left"
    region = locator["region"]
    assert 0 <= region[0] < region[2]
    assert 0 <= region[1] < region[3]


def test_native_json_parser_is_reused(components_config: dict[str, Any]) -> None:
    record = parse_document_native(
        _meta("T003", "product_docs/epa-bolt-ev-2023.json", "json"),
        components_config,
    )
    assert record["engine"] == "native"
    assert record["status"] == "ok"
    assert record["parse_method"] == "json_pointer_lines"
    assert any("json_pointer" in segment["locator"] for segment in record["segments"])


def test_hybrid_and_recursive_chunking_switch_with_evidence_match(
    components_config: dict[str, Any], tmp_path: Path
) -> None:
    if not _artifacts_available(components_config):
        pytest.skip("Docling artifacts directory is unavailable")
    if not _tokenizer_available(components_config):
        pytest.skip("BGE-M3 tokenizer snapshot unavailable")
    knowledge_dir = tmp_path / "knowledge"
    knowledge_dir.mkdir()
    (knowledge_dir / "doc.md").write_text(
        "# 测试制度\n\n总则内容。\n\n## 工单检查\n\n"
        "线下交接签名时间为 09:06，报价审批页没有确认记录。\n",
        encoding="utf-8",
    )
    config = copy.deepcopy(components_config)
    config["data"]["knowledge_dir"] = str(knowledge_dir)
    meta = _meta("T004", "doc.md", "md")
    record, docling_doc = parse_document_docling(
        meta, config, DoclingParser(config)
    )
    tokenizer, _ = load_tokenizer(config)
    evidence = {
        "doc_id": "T004",
        "heading_path": ["测试制度", "工单检查"],
        "evidence_text": "线下交接签名时间为 09:06",
    }
    results: dict[str, list[dict[str, Any]]] = {}
    for strategy in ("hybrid", "recursive"):
        chunks, stats = chunk_documents(
            [record], {"T004": docling_doc}, tokenizer, config, strategy=strategy
        )
        assert stats["strategy"] == strategy
        assert stats["chunk_count"] == len(chunks)
        assert chunks, strategy
        assert all(chunk["strategy"] == strategy for chunk in chunks)
        for chunk in chunks:
            assert chunk["chunk_id"].startswith("T004-")
            for span in chunk["locator"]["spans"]:
                assert 0 <= span["char_start"] < span["char_end"] <= len(record["text"])
                if strategy == "recursive":
                    assert record["text"][span["char_start"] : span["char_end"]]
        assert any(
            evaluation.chunk_matches_evidence(evidence, chunk, record["text"])
            for chunk in chunks
        ), strategy
        results[strategy] = chunks
    hybrid_text = "".join(chunk["text"] for chunk in results["hybrid"])
    assert "测试制度" in hybrid_text
    assert any(chunk["locator"]["headings"] for chunk in results["hybrid"])


class _FakeEmbedder:
    def __init__(self, dim: int = 1024, zero: bool = False) -> None:
        self.dim = dim
        self.zero = zero
        self.max_length = 512
        self.normalize = True
        self.batch_size = 2
        self.device = "cpu"

    def encode_documents(self, texts: list[str]):
        if self.zero:
            vectors = np.zeros((len(texts), self.dim), dtype=np.float32)
        else:
            base = np.ones((len(texts), self.dim), dtype=np.float32)
            vectors = base / np.linalg.norm(base, axis=1, keepdims=True)
        return vectors, 1.0


def test_embed_chunks_records_truncation_and_rejects_zero_vectors() -> None:
    chunks = [
        {
            "chunk_id": "c1",
            "text": "文本",
            "input_token_count": 10,
            "token_count": 8,
        },
        {
            "chunk_id": "c2",
            "text": "长文本",
            "input_token_count": 600,
            "token_count": 598,
        },
    ]
    vectors, stats = embed_chunks(chunks, _FakeEmbedder(), {})
    assert vectors.shape == (2, 1024)
    assert stats["truncated_chunk_count"] == 1
    assert stats["truncated_chunk_ids"] == ["c2"]
    assert stats["anomaly_count"] == 0
    with pytest.raises(ValueError, match="embedding validation failed"):
        embed_chunks(chunks, _FakeEmbedder(zero=True), {})


def _chunk(chunk_id: str, doc_id: str, text: str, index: int) -> dict[str, Any]:
    return {
        "chunk_id": chunk_id,
        "doc_id": doc_id,
        "chunk_index": index,
        "strategy": "hybrid",
        "text": text,
        "body_text": text,
        "token_count": len(text),
        "input_token_count": len(text) + 2,
        "char_start": 0,
        "char_end": len(text),
        "headings": [],
        "locator": {
            "file_path": f"{doc_id}.md",
            "file_type": "md",
            "spans": [
                {
                    "file_type": "md",
                    "heading_path": ["测试"],
                    "char_start": 0,
                    "char_end": len(text),
                    "line_start": 1,
                    "line_end": 1,
                }
            ],
        },
        "metadata": {"file_type": "md", "file_path": f"{doc_id}.md"},
    }


def test_milvus_dense_bm25_hybrid_roundtrip(
    components_config: dict[str, Any],
) -> None:
    if not _milvus_available(components_config):
        pytest.skip("Milvus Standalone is not reachable")
    config = copy.deepcopy(components_config)
    strategy = f"unit_{uuid.uuid4().hex[:8]}"
    chunks = [
        _chunk("c1", "d1", "北岸店工单收费退款首检费", 0),
        _chunk("c2", "d2", "理想汽车冷却液召回电池", 1),
        _chunk("c3", "d3", "交付节点滞留等待转运", 2),
    ]
    embeddings = np.asarray(
        [
            [1.0, 0.0, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
        ],
        dtype=np.float32,
    )
    index = MilvusIndex(config, strategy, dim=4)
    try:
        stats = index.build(chunks, embeddings)
        assert stats["row_count"] == 3
        assert index.count_rows() == 3
        description = index.describe()
        text_field = next(
            field
            for field in description["schema_fields"]
            if field["name"] == "text"
        )
        analyzer = text_field.get("analyzer_params") or (
            text_field.get("params") or {}
        ).get("analyzer_params")
        if isinstance(analyzer, str):
            import json

            analyzer = json.loads(analyzer)
        assert analyzer == {"type": "chinese"}
        assert {item["field_name"] for item in description["indexes"]} >= {
            "dense_vector",
            "sparse",
        }
        dense = index.search_dense(embeddings[0], 3)
        assert dense[0]["chunk_id"] == "c1"
        assert dense[0]["locator"]["spans"][0]["heading_path"] == ["测试"]
        bm25 = index.search_bm25("工单 首检费 退款", 3)
        assert bm25 and bm25[0]["chunk_id"] == "c1"
        hybrid = index.search_hybrid(
            embeddings[0], "工单 首检费 退款", 3, 60
        )
        assert hybrid
        assert hybrid[0]["retrieval_mode"] == "hybrid"
        assert hybrid[0]["score_kind"] == "rrf"
    finally:
        index.drop_collection()
        index.close()


class _FakeIndex:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def search_dense(
        self, query_vector: Any, limit: int, filter_expr: str | None = None
    ) -> list[dict[str, Any]]:
        return copy.deepcopy(self.rows[:limit])

    def search_bm25(
        self, query_text: str, limit: int, filter_expr: str | None = None
    ) -> list[dict[str, Any]]:
        return copy.deepcopy(self.rows[:limit])

    def search_hybrid(
        self,
        query_vector: Any,
        query_text: str,
        limit: int,
        rrf_k: int,
        filter_expr: str | None = None,
    ) -> list[dict[str, Any]]:
        return copy.deepcopy(self.rows[:limit])


class _FakeRetrieveEmbedder:
    def encode_query(self, query: str) -> np.ndarray:
        return np.ones(4, dtype=np.float32)


class _FakeReranker:
    def score(self, query: str, passages: list[str]) -> tuple[list[float], float]:
        time.sleep(0.01)
        scores = [0.1 + 0.3 * index for index in range(len(passages))]
        return scores, 10.0


def _retrieval_row(chunk_id: str, doc_id: str, index: int) -> dict[str, Any]:
    return {
        "rank": index + 1,
        "chunk_id": chunk_id,
        "doc_id": doc_id,
        "text": f"文本 {chunk_id}",
        "score": 0.9 - index * 0.1,
        "score_kind": "rrf",
        "token_count": 5,
        "chunk_index": index,
        "strategy": "hybrid",
        "file_type": "md",
        "locator": {"file_type": "md", "spans": []},
        "metadata": {"file_type": "md"},
        "retrieval_mode": "hybrid",
    }


def test_hybrid_rerank_retriever_orders_by_reranker_score() -> None:
    config = load_config()
    config = copy.deepcopy(config)
    config["retrieval"]["candidate_k"] = 3
    rows = [
        _retrieval_row("c1", "d1", 0),
        _retrieval_row("c2", "d2", 1),
        _retrieval_row("c3", "d3", 2),
    ]
    retriever = build_retriever(
        "hybrid_rerank",
        config,
        _FakeIndex(rows),
        embedder=_FakeRetrieveEmbedder(),
        reranker=_FakeReranker(),
    )
    outcome = retriever.search("查询", k=3, include_document_ranking=True)
    assert [row["chunk_id"] for row in outcome.results] == ["c3", "c2", "c1"]
    assert outcome.results[0]["score_kind"] == "reranker"
    assert outcome.results[0]["hybrid_rank"] == 3
    assert outcome.rerank_ms > 0
    assert outcome.latency_ms >= outcome.embedding_ms
    assert outcome.doc_ranking == ["d3", "d2", "d1"]
    assert outcome.ordered_chunk_ids == ["c3", "c2", "c1"]
    assert len(retriever.query_logs) == 1
    assert retriever.query_logs[0]["rerank_ms"] == outcome.rerank_ms


def test_bm25_retriever_skips_query_embedding() -> None:
    config = copy.deepcopy(load_config())
    config["retrieval"]["candidate_k"] = 2
    rows = [_retrieval_row("c1", "d1", 0), _retrieval_row("c2", "d2", 1)]
    retriever = MilvusRetriever(config, _FakeIndex(rows), "bm25")
    outcome = retriever.search("工单", k=2)
    assert outcome.embedding_ms == 0.0
    assert outcome.rerank_ms == 0.0
    assert outcome.results[0]["chunk_id"] == "c1"
