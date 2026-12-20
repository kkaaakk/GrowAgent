"""Engineering tests for the Phase 04.2.1 minimal RAG baseline.

These tests require the experiment-only virtual environment (`.venv-rag`).
In the production runtime environment the module is skipped so the existing
production test suite is unaffected.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path

import pytest

_REQUIRED_FOR_TESTS = ("numpy", "pymupdf", "pytesseract", "PIL", "yaml")
if any(importlib.util.find_spec(name) is None for name in _REQUIRED_FOR_TESTS):
    pytest.skip(
        "RAG experiment dependencies are not installed; use .venv-rag",
        allow_module_level=True,
    )

import numpy as np  # noqa: E402
import pymupdf  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

from experiments.rag import evaluation, indexing, parsing, retrieval, run  # noqa: E402


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_config(root: Path, languages: str = "eng", zoom: float = 2.0) -> dict:
    return {
        "data": {"knowledge_dir": str(root)},
        "parsing": {
            "schema_version": 1,
            "pdf_ocr_when_text_chars_lte": 0,
            "ocr": {
                "languages": languages,
                "pdf_zoom": zoom,
                "tesseract_cmd": None,
                "tessdata_dir": None,
            },
        },
    }


def _meta(doc_id: str, file_path: str, file_type: str) -> dict:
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


def _font(size: int) -> ImageFont.FreeTypeFont | None:
    for candidate in (
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, size)
    return None


def _require_ocr(config: dict) -> None:
    info = parsing.tesseract_environment(config["parsing"]["ocr"])
    if not info.get("version") or "eng" not in info.get("languages", []):
        pytest.skip(f"Tesseract with eng language data unavailable: {info}")


@pytest.fixture(scope="session")
def baseline_config() -> dict:
    return run.load_config()


@pytest.fixture(scope="session")
def tokenizer_bundle(baseline_config: dict):
    try:
        tokenizer, model_info = indexing.load_tokenizer_and_model_info(baseline_config)
    except Exception as exc:  # pragma: no cover - depends on local model cache
        pytest.skip(f"embedding tokenizer/model unavailable: {exc}")
    return tokenizer, model_info


class FakeTokenizer:
    """Whitespace tokenizer with character offsets for pure chunking boundary tests."""

    def __init__(self) -> None:
        self.model_max_length = 128

    def __call__(self, text: str, **kwargs):
        if kwargs.get("return_offsets_mapping"):
            ids = []
            offsets = []
            position = 0
            for word in text.split():
                start = text.index(word, position)
                end = start + len(word)
                position = end
                ids.append(1)
                offsets.append((start, end))
            return {"input_ids": ids, "offset_mapping": offsets}
        words = text.split()
        ids = [1 for _ in words]
        if kwargs.get("add_special_tokens"):
            ids = [0, *ids, 2]
        return {"input_ids": ids}


# ---------------------------------------------------------------------------
# 1. Parsing: five formats and unified output structure
# ---------------------------------------------------------------------------


def test_parse_markdown_txt_json(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    md_text = (
        "# 标题\n\n"
        "导语\n\n"
        "## 第一节\n\n"
        "正文甲。\n\n"
        "```\n# 不是标题\n```\n\n"
        "### 子节\n\n"
        "正文乙。\n"
    )
    (root / "a.md").write_text(md_text, encoding="utf-8")
    config = _parse_config(root)
    md = parsing.parse_document(_meta("M1", "a.md", "md"), config)
    assert md["status"] == "ok"
    assert md["error"] is None
    assert md["parse_method"] == "markdown_sections"
    assert md["text"] == md_text
    assert [s["locator"]["heading_path"] for s in md["segments"]] == [
        ["标题"],
        ["标题", "第一节"],
        ["标题", "第一节", "子节"],
    ]
    for segment in md["segments"]:
        assert md_text[segment["char_start"] : segment["char_end"]] == segment["text"]
    assert "".join(s["text"] for s in md["segments"]) == md_text
    assert md["locator"] == {"file_path": "a.md", "file_type": "md"}
    assert md["metadata"]["doc_id"] == "M1"

    txt_text = "第一行\n第二行\n第三行\n"
    (root / "b.txt").write_text(txt_text, encoding="utf-8")
    txt = parsing.parse_document(_meta("T1", "b.txt", "txt"), config)
    assert txt["status"] == "ok"
    assert txt["text"] == txt_text
    assert txt["parse_method"] == "txt_lines"
    assert txt["segments"][0]["locator"] == {
        "file_type": "txt",
        "line_start": 1,
        "line_end": 3,
    }

    json_data = {
        "title": "示例",
        "meta": {"count": 0, "flag": True},
        "items": [{"name": "A"}, {"name": "B"}],
        "empty": {},
        "multi": "line1\nline2",
    }
    (root / "c.json").write_text(
        json.dumps(json_data, ensure_ascii=False),
        encoding="utf-8",
    )
    parsed_json = parsing.parse_document(_meta("J1", "c.json", "json"), config)
    assert parsed_json["status"] == "ok"
    assert parsed_json["parse_method"] == "json_pointer_lines"
    lines = parsed_json["text"].splitlines()
    assert "/title | title: 示例" in lines
    assert "/meta/count | count: 0" in lines
    assert "/meta/flag | flag: true" in lines
    assert "/items/1/name | name: B" in lines
    assert "/empty | empty: {}" in lines
    assert "/multi | multi: line1 line2" in lines
    pointers = [s["locator"]["json_pointer"] for s in parsed_json["segments"]]
    assert pointers == [
        "/title",
        "/meta/count",
        "/meta/flag",
        "/items/0/name",
        "/items/1/name",
        "/empty",
        "/multi",
    ]
    for segment in parsed_json["segments"]:
        assert parsed_json["text"][segment["char_start"] : segment["char_end"]] == segment["text"]


def test_parse_pdf_and_scanned_pdf(tmp_path: Path) -> None:
    font = _font(64)
    if font is None:
        pytest.skip("no TrueType font available for OCR fixture")
    root = tmp_path / "docs"
    root.mkdir()
    config = _parse_config(root, languages="eng", zoom=2.0)
    _require_ocr(config)
    pdf_path = root / "mixed.pdf"
    document = pymupdf.open()
    page1 = document.new_page(width=595, height=842)
    page1.insert_text((72, 90), "GrowAgent PDF Page One", fontsize=18)
    page1.insert_text((72, 120), "Recall baseline 2025", fontsize=14)
    page2 = document.new_page(width=595, height=842)
    image = Image.new("RGB", (1000, 240), "white")
    draw = ImageDraw.Draw(image)
    draw.text((30, 60), "SCAN PAGE 42", fill="black", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    page2.insert_image(pymupdf.Rect(50, 100, 545, 220), stream=buffer.getvalue())
    document.save(pdf_path)
    document.close()

    parsed = parsing.parse_document(_meta("P1", "mixed.pdf", "pdf"), config)
    assert parsed["status"] == "ok"
    assert parsed["parse_method"] == "pdf_text+ocr"
    assert parsed["ocr_pages"] == [2]
    by_page = {}
    for segment in parsed["segments"]:
        by_page.setdefault(segment["locator"]["page"], []).append(segment)
    page1_segments = by_page[1]
    assert page1_segments[0]["locator"]["extraction"] == "text"
    assert "GrowAgent PDF Page One" in page1_segments[0]["text"]
    page2_segments = by_page[2]
    assert all(
        segment["locator"]["extraction"] == "ocr" for segment in page2_segments
    )
    ocr_text = " ".join(segment["text"] for segment in page2_segments)
    assert "42" in ocr_text or "SCAN" in ocr_text.upper()
    region = page2_segments[0]["locator"]["region"]
    assert len(region) == 4
    assert 0 <= region[0] < region[2] <= 595
    assert 0 <= region[1] < region[3] <= 842
    assert page2_segments[0]["locator"]["coordinate_system"] == "pdf_points_top_left"


def test_parse_png_ocr_with_region(tmp_path: Path) -> None:
    font = _font(64)
    if font is None:
        pytest.skip("no TrueType font available for OCR fixture")
    root = tmp_path / "docs"
    root.mkdir()
    config = _parse_config(root, languages="eng")
    _require_ocr(config)
    image = Image.new("RGB", (900, 220), "white")
    draw = ImageDraw.Draw(image)
    draw.text((40, 60), "HELLO GrowAgent 2026", fill="black", font=font)
    image.save(root / "sample.png")

    parsed = parsing.parse_document(_meta("G1", "sample.png", "png"), config)
    assert parsed["status"] == "ok"
    assert parsed["parse_method"] == "png_ocr"
    assert "2026" in parsed["text"]
    assert parsed["segments"]
    locator = parsed["segments"][0]["locator"]
    assert locator["file_type"] == "png"
    assert locator["page"] == 1
    assert locator["coordinate_system"] == "image_pixels_top_left"
    region = locator["region"]
    assert len(region) == 4
    assert 0 <= region[0] < region[2] <= 900
    assert 0 <= region[1] < region[3] <= 220
    assert locator["image_width"] == 900
    assert locator["image_height"] == 220


# ---------------------------------------------------------------------------
# 2. Locator-aware evidence matching
# ---------------------------------------------------------------------------


def _manual_chunk(doc_id: str, chunk_id: str, text: str, span: dict) -> dict:
    return {
        "chunk_id": chunk_id,
        "doc_id": doc_id,
        "text": text,
        "token_count": 1,
        "locator": {"file_path": f"{doc_id}.md", "file_type": span["file_type"], "spans": [span]},
        "metadata": {},
    }


def test_evidence_matching_requires_doc_text_and_locator() -> None:
    parsed_text = "Alpha target text and more."
    chunk = _manual_chunk(
        "D1",
        "c1",
        parsed_text,
        {
            "file_type": "md",
            "heading_path": ["Doc", "Section A"],
            "char_start": 0,
            "char_end": len(parsed_text),
            "line_start": 1,
            "line_end": 1,
        },
    )
    good = {
        "doc_id": "D1",
        "heading_path": ["Doc", "Section A"],
        "evidence_text": "Alpha target text",
    }
    assert evaluation.chunk_matches_evidence(good, chunk, parsed_text)
    wrong_heading = {**good, "heading_path": ["Doc", "Section B"]}
    assert not evaluation.chunk_matches_evidence(wrong_heading, chunk, parsed_text)
    wrong_doc = {**good, "doc_id": "D2"}
    assert not evaluation.chunk_matches_evidence(wrong_doc, chunk, parsed_text)
    wrong_text = {**good, "evidence_text": "Beta target text"}
    assert not evaluation.chunk_matches_evidence(wrong_text, chunk, parsed_text)

    pdf_text = "QF-218 in cell"
    pdf_chunk = _manual_chunk(
        "D2",
        "c2",
        pdf_text,
        {
            "file_type": "pdf",
            "page": 1,
            "extraction": "ocr",
            "region": [40, 240, 340, 270],
            "coordinate_system": "pdf_points_top_left",
            "char_start": 0,
            "char_end": len(pdf_text),
        },
    )
    pdf_good = {
        "doc_id": "D2",
        "page": 1,
        "region": [297.5, 243, 557.0, 271],
        "coordinate_system": "pdf_points_top_left",
        "evidence_text": "QF-218",
    }
    assert evaluation.chunk_matches_evidence(pdf_good, pdf_chunk, pdf_text)
    assert not evaluation.chunk_matches_evidence(
        {**pdf_good, "region": [400, 300, 500, 350]}, pdf_chunk, pdf_text
    )
    assert not evaluation.chunk_matches_evidence(
        {**pdf_good, "page": 2}, pdf_chunk, pdf_text
    )
    assert not evaluation.chunk_matches_evidence(
        {**pdf_good, "coordinate_system": "image_pixels_top_left"},
        pdf_chunk,
        pdf_text,
    )

    png_text = "Row A 39"
    png_chunk = _manual_chunk(
        "D3",
        "c3",
        png_text,
        {
            "file_type": "png",
            "page": 1,
            "region": [100, 400, 300, 450],
            "coordinate_system": "image_pixels_top_left",
            "char_start": 0,
            "char_end": len(png_text),
        },
    )
    png_good = {
        "doc_id": "D3",
        "page": None,
        "region": [62, 407, 800, 476],
        "coordinate_system": "image_pixels_top_left",
        "evidence_text": "Row A 39",
    }
    assert evaluation.chunk_matches_evidence(png_good, png_chunk, png_text)
    assert not evaluation.chunk_matches_evidence(
        {**png_good, "region": [0, 0, 50, 50]}, png_chunk, png_text
    )
    assert not evaluation.chunk_matches_evidence(
        {**png_good, "coordinate_system": "pdf_points_top_left"},
        png_chunk,
        png_text,
    )

    json_text = "/controls/1/failed | failed: 0"
    json_chunk = _manual_chunk(
        "D4",
        "c4",
        json_text,
        {
            "file_type": "json",
            "json_pointer": "/controls/1/failed",
            "field_name": "failed",
            "char_start": 0,
            "char_end": len(json_text),
        },
    )
    json_good = {
        "doc_id": "D4",
        "json_pointer": "/controls/1/failed",
        "evidence_text": "0",
    }
    assert evaluation.chunk_matches_evidence(json_good, json_chunk, json_text)
    assert not evaluation.chunk_matches_evidence(
        {**json_good, "json_pointer": "/controls/1/requires"}, json_chunk, json_text
    )
    assert not evaluation.chunk_matches_evidence(
        {**json_good, "evidence_text": "10"}, json_chunk, json_text
    )
    assert not evaluation.contains(evaluation.fold("0"), "failed: 10")
    assert evaluation.contains(evaluation.fold("0"), "failed: 0")

    txt_text = "line1\nline2\nline3\nline4"
    txt_chunk = _manual_chunk(
        "D5",
        "c5",
        txt_text,
        {
            "file_type": "txt",
            "line_start": 3,
            "line_end": 4,
            "char_start": 0,
            "char_end": len(txt_text),
        },
    )
    txt_good = {
        "doc_id": "D5",
        "line_start": 4,
        "line_end": 4,
        "evidence_text": "line4",
    }
    assert evaluation.chunk_matches_evidence(txt_good, txt_chunk, txt_text)
    assert not evaluation.chunk_matches_evidence(
        {**txt_good, "line_start": 1, "line_end": 2}, txt_chunk, txt_text
    )


# ---------------------------------------------------------------------------
# 3. Chunking: token windows, overlap, boundaries, token-limit guard
# ---------------------------------------------------------------------------


def _long_markdown_document() -> tuple[dict, str]:
    heading = "# 长文档\n\n## 段落\n\n"
    sentences = [
        f"第{i}句描述虚构砾舟车型在碰撞预警与售后诊断流程中的记录，包含编号 R-{i:03d} 和说明。"
        for i in range(30)
    ]
    text = heading + "".join(sentences) + "\n"
    metadata = _meta("DOK", "long.md", "md")
    segment = {
        "index": 0,
        "text": text,
        "char_start": 0,
        "char_end": len(text),
        "locator": {"file_type": "md", "heading_path": ["长文档", "段落"]},
    }
    document = {
        "doc_id": "DOK",
        "status": "ok",
        "error": None,
        "file_type": "md",
        "parse_method": "markdown_sections",
        "elapsed_ms": 0.0,
        "text": text,
        "text_chars": len(text),
        "locator": {"file_path": "long.md", "file_type": "md"},
        "segments": [segment],
        "metadata": metadata,
    }
    return document, text


def test_chunking_token_windows_and_overlap(tokenizer_bundle) -> None:
    tokenizer, model_info = tokenizer_bundle
    document, text = _long_markdown_document()
    chunks = indexing.chunk_document(
        document,
        tokenizer,
        model_info,
        chunk_size=96,
        chunk_overlap=16,
    )
    assert len(chunks) >= 3
    assert [chunk["chunk_index"] for chunk in chunks] == list(range(len(chunks)))
    assert len({chunk["chunk_id"] for chunk in chunks}) == len(chunks)
    assert chunks[0]["char_start"] == 0
    assert chunks[-1]["char_end"] >= len(text.rstrip()) - 2

    for chunk in chunks:
        assert chunk["text"] == text[chunk["char_start"] : chunk["char_end"]]
        assert 0 < chunk["token_count"] <= 96
        assert chunk["input_token_count"] <= model_info["effective_max_input_tokens"]
        actual_content = tokenizer(
            chunk["text"], add_special_tokens=False
        )["input_ids"]
        actual_with_special = tokenizer(
            chunk["text"], add_special_tokens=True
        )["input_ids"]
        assert chunk["token_count"] == len(actual_content)
        assert chunk["input_token_count"] == len(actual_with_special)
        assert chunk["input_token_count"] == chunk["token_count"] + model_info[
            "special_tokens_count"
        ]
        spans = chunk["locator"]["spans"]
        assert spans
        assert spans[0]["heading_path"] == ["长文档", "段落"]

    for previous, current in zip(chunks, chunks[1:]):
        assert current["char_start"] < previous["char_end"]
        expected_overlap_end = min(previous["char_end"], current["char_end"])
        assert current["overlap_chars_with_previous"] == (
            expected_overlap_end - current["char_start"]
        )
        assert current["overlap_tokens_with_previous"] > 0
        assert 10 <= current["overlap_tokens_with_previous"] <= 20

    rerun = indexing.chunk_document(
        document,
        tokenizer,
        model_info,
        chunk_size=96,
        chunk_overlap=16,
    )
    assert [chunk["chunk_id"] for chunk in rerun] == [
        chunk["chunk_id"] for chunk in chunks
    ]


def test_chunking_never_crosses_documents(tokenizer_bundle) -> None:
    tokenizer, model_info = tokenizer_bundle
    config = run.load_config()
    doc_a, _ = _long_markdown_document()
    doc_b = copy.deepcopy(doc_a)
    doc_b["doc_id"] = "DOTHER"
    doc_b["metadata"] = _meta("DOTHER", "other.md", "md")
    doc_b["segments"][0]["locator"]["heading_path"] = ["另一文档", "段落"]
    doc_b["text"] = "# 另一文档\n\n## 段落\n\n" + doc_b["text"].split("## 段落\n\n", 1)[1]
    doc_b["segments"][0]["text"] = doc_b["text"]
    doc_b["segments"][0]["char_start"] = 0
    doc_b["segments"][0]["char_end"] = len(doc_b["text"])
    chunks, summary = indexing.chunk_documents(
        [doc_a, doc_b],
        tokenizer,
        model_info,
        config,
    )
    for chunk in chunks:
        assert chunk["chunk_id"].startswith(chunk["doc_id"] + "-")
        assert chunk["locator"]["spans"][0]["heading_path"][0] in {"长文档", "另一文档"}
        if chunk["doc_id"] == "DOK":
            assert chunk["text"] in doc_a["text"]
        else:
            assert chunk["text"] in doc_b["text"]
    assert summary["documents_with_chunks"] == 2
    assert summary["documents_without_chunks"] == []


def test_chunk_token_limit_is_enforced_without_truncation(tokenizer_bundle) -> None:
    tokenizer, model_info = tokenizer_bundle
    document, _ = _long_markdown_document()
    with pytest.raises(indexing.TokenLimitExceeded):
        indexing.chunk_document(
            document,
            tokenizer,
            model_info,
            chunk_size=127,
            chunk_overlap=0,
        )
    tight = {**model_info, "effective_max_input_tokens": 96}
    with pytest.raises(indexing.TokenLimitExceeded):
        indexing.chunk_document(
            document,
            tokenizer,
            tight,
            chunk_size=96,
            chunk_overlap=16,
        )


def test_chunking_with_fake_tokenizer_exact_boundaries() -> None:
    """Exact window lengths and overlap independent of tokenizer quirks."""
    tokenizer = FakeTokenizer()
    words = [f"w{i}" for i in range(200)]
    text = " ".join(words)
    document = {
        "doc_id": "DF",
        "status": "ok",
        "error": None,
        "file_type": "md",
        "text": text,
        "segments": [
            {
                "index": 0,
                "text": text,
                "char_start": 0,
                "char_end": len(text),
                "locator": {"file_type": "md", "heading_path": ["H"]},
            }
        ],
        "metadata": _meta("DF", "f.md", "md"),
    }
    model_info = {
        "special_tokens_count": 2,
        "effective_max_input_tokens": 128,
    }
    chunks = indexing.chunk_document(
        document,
        tokenizer,
        model_info,
        chunk_size=10,
        chunk_overlap=3,
    )
    # 200 words, stride 7: starts 0, 7, ..., 196 -> windows truncated at end.
    assert len(chunks) == 29
    assert chunks[0]["token_count"] == 10
    assert chunks[0]["text"].split() == words[:10]
    assert chunks[1]["text"].split() == words[7:17]
    assert chunks[1]["overlap_chars_with_previous"] == len(
        " ".join(words[7:10])
    )
    assert chunks[1]["overlap_tokens_with_previous"] == 3
    assert chunks[-1]["text"].split()[-1] == words[-1]
    with pytest.raises(indexing.TokenLimitExceeded):
        indexing.chunk_document(
            document,
            tokenizer,
            {"special_tokens_count": 2, "effective_max_input_tokens": 10},
            chunk_size=10,
            chunk_overlap=3,
        )


# ---------------------------------------------------------------------------
# 4. Embedding, vector storage and chunk/vector correspondence
# ---------------------------------------------------------------------------


class FakeEmbeddingModel:
    def __init__(self, matrix: np.ndarray) -> None:
        self.matrix = matrix

    def encode(self, texts, **kwargs):
        return self.matrix[: len(texts)]


def test_embedding_validation_storage_and_row_correspondence(tmp_path: Path) -> None:
    config = {
        "embedding": {"batch_size": 2, "normalize": True},
    }
    chunks = [{"chunk_id": f"c{i}", "text": f"text {i}"} for i in range(3)]
    raw = np.array(
        [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.6, 0.8, 0.0]],
        dtype=np.float32,
    )
    model_info = {"dimension": 3}
    array, stats = indexing.embed_chunks(
        chunks,
        FakeEmbeddingModel(raw),
        model_info,
        config,
    )
    assert array.shape == (3, 3)
    assert array.dtype == np.float32
    assert stats["vector_count"] == 3
    assert stats["dimension"] == 3
    assert stats["anomaly_count"] == 0
    assert stats["nonfinite_count"] == 0
    assert stats["zero_vector_count"] == 0
    assert stats["max_abs_norm_deviation"] < 1e-5
    path = tmp_path / "embeddings.npy"
    indexing.save_embeddings(path, array)
    loaded = indexing.load_embeddings(path, 3)
    np.testing.assert_allclose(loaded, array)
    with pytest.raises(ValueError):
        indexing.load_embeddings(path, 2)

    nan_matrix = raw.copy()
    nan_matrix[1, 1] = np.nan
    with pytest.raises(ValueError):
        indexing.embed_chunks(chunks, FakeEmbeddingModel(nan_matrix), model_info, config)

    zero_matrix = raw.copy()
    zero_matrix[0] = 0.0
    with pytest.raises(ValueError):
        indexing.embed_chunks(chunks, FakeEmbeddingModel(zero_matrix), model_info, config)

    unnormalized = np.array([[2.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.6, 0.8, 0.0]])
    with pytest.raises(ValueError):
        indexing.embed_chunks(
            chunks,
            FakeEmbeddingModel(unnormalized),
            model_info,
            config,
        )

    wrong_dim = {"dimension": 4}
    with pytest.raises(ValueError):
        indexing.embed_chunks(chunks, FakeEmbeddingModel(raw), wrong_dim, config)


def test_real_embedding_model_dimension_and_normalization(
    baseline_config: dict,
    tokenizer_bundle,
) -> None:
    _, model_info = tokenizer_bundle
    try:
        model, loaded_info = indexing.load_embedding_model(baseline_config, model_info)
    except Exception as exc:  # pragma: no cover - depends on local model cache
        pytest.skip(f"embedding model unavailable: {exc}")
    assert loaded_info["dimension"] == 384
    assert loaded_info["effective_max_input_tokens"] == 128
    chunks = [{"chunk_id": "a", "text": "虚构砾舟 A17 诊断流程"}, {"chunk_id": "b", "text": "recall baseline"}]
    array, stats = indexing.embed_chunks(
        chunks,
        model,
        loaded_info,
        baseline_config,
    )
    assert array.shape == (2, 384)
    assert stats["anomaly_count"] == 0
    norms = np.linalg.norm(array, axis=1)
    assert np.allclose(norms, 1.0, atol=1e-4)


# ---------------------------------------------------------------------------
# 5. Cosine retrieval ranking and fields
# ---------------------------------------------------------------------------


class QueryVectorModel:
    def __init__(self, vector: np.ndarray) -> None:
        self.vector = np.asarray(vector, dtype=np.float32)

    def encode(self, texts, **kwargs):
        return self.vector.reshape(1, -1)


def _chunk_row(chunk_id: str, doc_id: str, text: str, token_count: int = 5) -> dict:
    return {
        "chunk_id": chunk_id,
        "doc_id": doc_id,
        "chunk_index": 0,
        "text": text,
        "token_count": token_count,
        "input_token_count": token_count + 2,
        "char_start": 0,
        "char_end": len(text),
        "locator": {
            "file_path": f"{doc_id}.md",
            "file_type": "md",
            "spans": [
                {
                    "file_type": "md",
                    "heading_path": ["H"],
                    "char_start": 0,
                    "char_end": len(text),
                    "line_start": 1,
                    "line_end": 1,
                }
            ],
        },
        "metadata": {"title": doc_id, "file_type": "md"},
    }


def test_cosine_similarity_ranking_and_result_fields() -> None:
    chunks = [
        _chunk_row("c1", "A", "alpha"),
        _chunk_row("c2", "A", "alpha two"),
        _chunk_row("c3", "B", "beta"),
    ]
    embeddings = np.array(
        [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.6, 0.8, 0.0]],
        dtype=np.float32,
    )
    # Query raw vector [3, 4] is L2-normalized to [0.6, 0.8].
    retriever = retrieval.DenseRetriever(
        chunks,
        embeddings,
        QueryVectorModel(np.array([3.0, 4.0, 0.0])),
    )
    outcome = retriever.search("anything", k=3, include_document_ranking=True)
    assert [row["chunk_id"] for row in outcome.results] == ["c3", "c2", "c1"]
    assert [row["rank"] for row in outcome.results] == [1, 2, 3]
    assert np.allclose(
        [row["score"] for row in outcome.results],
        [1.0, 0.8, 0.6],
        atol=1e-6,
    )
    required_fields = {
        "chunk_id",
        "doc_id",
        "text",
        "score",
        "rank",
        "locator",
        "metadata",
        "token_count",
    }
    assert required_fields <= set(outcome.results[0])
    assert outcome.doc_ranking == ["B", "A"]
    assert outcome.ordered_chunk_ids == ["c3", "c2", "c1"]
    top2 = retriever.search("anything", k=2)
    assert len(top2.results) == 2
    assert [row["rank"] for row in top2.results] == [1, 2]
    with pytest.raises(ValueError):
        retriever.search("anything", k=0)
    with pytest.raises(ValueError):
        retrieval.DenseRetriever(
            chunks,
            np.array([[1.0, 0.0, 0.0], [0.0, 2.0, 0.0]], dtype=np.float32),
            QueryVectorModel(np.array([1.0, 0.0, 0.0])),
        )
    with pytest.raises(ValueError):
        retrieval.DenseRetriever(
            chunks,
            np.array([[1.0, 0.0, 0.0]], dtype=np.float32),
            QueryVectorModel(np.array([1.0, 0.0, 0.0])),
        )
    zero_query = retrieval.DenseRetriever(
        chunks,
        embeddings,
        QueryVectorModel(np.array([0.0, 0.0, 0.0])),
    )
    with pytest.raises(ValueError):
        zero_query.search("anything", k=1)


# ---------------------------------------------------------------------------
# 6. Evaluation metrics correctness
# ---------------------------------------------------------------------------


PAIR = [
    {
        "question_id": "Q1",
        "question_type": "multi_hop",
        "difficulty": "hard",
        "question": "alpha and beta?",
        "answerable": True,
        "expected_answer": "alpha beta",
        "gold_evidence": [
            {
                "doc_id": "D1",
                "heading_path": ["Doc1", "Sec1"],
                "evidence_text": "Alpha evidence one present here.",
                "relevance": 3,
            },
            {
                "doc_id": "D2",
                "heading_path": ["Doc2", "Data"],
                "evidence_text": "Beta evidence two present here.",
                "relevance": 3,
            },
        ],
        "excluded_doc_ids": [],
    },
    {
        "question_id": "Q2",
        "question_type": "unanswerable",
        "difficulty": "easy",
        "question": "unknown?",
        "answerable": False,
        "expected_answer": "not in corpus",
        "gold_evidence": [],
        "excluded_doc_ids": ["U2"],
    },
]


def _result(rank: int, chunk_id: str, doc_id: str, score: float, token_count: int = 10) -> dict:
    return {
        "rank": rank,
        "chunk_id": chunk_id,
        "doc_id": doc_id,
        "text": f"text of {chunk_id}",
        "score": score,
        "token_count": token_count,
        "locator": {"file_path": f"{doc_id}.md", "file_type": "md", "spans": []},
        "metadata": {"title": doc_id},
    }


class FakeRetriever:
    def __init__(self, outcomes: dict[str, retrieval.SearchOutcome]) -> None:
        self.outcomes = outcomes

    def search(self, query: str, k: int = 10, *, include_document_ranking: bool = False):
        return self.outcomes[query]


def _outcome(
    results: list[dict],
    doc_ranking: list[str],
    ordered_chunk_ids: list[str],
) -> retrieval.SearchOutcome:
    return retrieval.SearchOutcome(
        results=results,
        latency_ms=20.0,
        embedding_ms=19.0,
        search_ms=1.0,
        doc_ranking=doc_ranking,
        ordered_chunk_ids=ordered_chunk_ids,
    )


def test_evaluation_metrics_are_correct() -> None:
    alpha = "Alpha evidence one present here."
    filler = "Filler alpha chunk."
    d1_text = alpha + "\n" + filler
    filler_start = len(alpha) + 1
    parsed_docs = [
        {
            "doc_id": "D1",
            "status": "ok",
            "file_type": "md",
            "text": d1_text,
            "metadata": {"file_path": "D1.md", "file_type": "md"},
            "segments": [
                {
                    "index": 0,
                    "text": alpha,
                    "char_start": 0,
                    "char_end": len(alpha),
                    "locator": {"file_type": "md", "heading_path": ["Doc1", "Sec1"]},
                },
                {
                    "index": 1,
                    "text": filler,
                    "char_start": filler_start,
                    "char_end": len(d1_text),
                    "locator": {"file_type": "md", "heading_path": ["Doc1", "Other"]},
                },
            ],
        },
        {
            "doc_id": "D2",
            "status": "ok",
            "file_type": "md",
            "text": "Beta evidence two present here.",
            "metadata": {"file_path": "D2.md", "file_type": "md"},
            "segments": [
                {
                    "index": 0,
                    "text": "Beta evidence two present here.",
                    "char_start": 0,
                    "char_end": len("Beta evidence two present here."),
                    "locator": {"file_type": "md", "heading_path": ["Doc2", "Data"]},
                }
            ],
        },
    ]
    alpha_span = {
        "file_type": "md",
        "heading_path": ["Doc1", "Sec1"],
        "char_start": 0,
        "char_end": len(alpha),
        "line_start": 1,
        "line_end": 1,
    }
    filler_span = {
        "file_type": "md",
        "heading_path": ["Doc1", "Other"],
        "char_start": filler_start,
        "char_end": len(d1_text),
        "line_start": 2,
        "line_end": 2,
    }
    beta_span = {
        "file_type": "md",
        "heading_path": ["Doc2", "Data"],
        "char_start": 0,
        "char_end": len(parsed_docs[1]["text"]),
        "line_start": 1,
        "line_end": 1,
    }

    def chunk(chunk_id: str, doc_id: str, text: str, span: dict) -> dict:
        return {
            "chunk_id": chunk_id,
            "doc_id": doc_id,
            "chunk_index": 0,
            "text": text,
            "token_count": 10,
            "input_token_count": 12,
            "char_start": span["char_start"],
            "char_end": span["char_end"],
            "locator": {
                "file_path": f"{doc_id}.md",
                "file_type": "md",
                "spans": [span],
            },
            "metadata": {"file_path": f"{doc_id}.md", "file_type": "md"},
        }

    chunks = [
        chunk("c1", "D1", alpha, alpha_span),
        chunk("c2", "D1", filler, filler_span),
        chunk("c3", "D2", parsed_docs[1]["text"], beta_span),
        chunk("c4", "D1", alpha, alpha_span),
    ]
    q1_results = [
        _result(1, "c1", "D1", 0.9),
        _result(2, "c2", "D1", 0.8),
        _result(3, "c3", "D2", 0.7),
        _result(4, "c4", "D1", 0.6),
    ]
    q2_results = [
        _result(1, "u1", "U1", 0.5),
        _result(2, "u2", "U2", 0.4),
    ]
    retriever = FakeRetriever(
        {
            "alpha and beta?": _outcome(
                q1_results,
                ["D1", "D2"],
                ["c1", "c2", "c3", "c4"],
            ),
            "unknown?": _outcome(q2_results, ["U1", "U2"], ["u1", "u2"]),
        }
    )
    config = {"evaluation": {"ks": [1, 3, 4]}}
    records, metrics = evaluation.evaluate_questions(
        copy.deepcopy(PAIR),
        parsed_docs,
        chunks,
        retriever,
        config,
    )
    assert len(records) == 2
    q1, q2 = records
    assert q1["evidence_hits"][0]["first_hit_rank"] == 1
    assert q1["evidence_hits"][0]["supporting_chunk_ids"] == ["c1", "c4"]
    assert q1["evidence_hits"][1]["first_hit_rank"] == 3
    assert q1["evidence_hits"][1]["supporting_chunk_ids"] == ["c3"]
    assert all(hit["matched_in_topk"] for hit in q1["evidence_hits"])
    assert q2["similarity_stats"]["top1"] == 0.5
    assert q2["similarity_stats"]["top5_mean"] == 0.45

    overall = metrics["overall"]
    assert overall["counts"] == {
        "questions_total": 2,
        "answerable": 1,
        "unanswerable": 1,
        "questions_with_exclusions": 1,
        "gold_evidence_total": 2,
    }
    doc = overall["document_metrics"]
    ev = overall["evidence_metrics"]
    other = overall["other_metrics"]
    assert doc["hit@1"] == 1.0
    assert doc["recall@1"] == 0.5
    assert doc["precision@1"] == 1.0
    assert doc["mrr@1"] == 1.0
    assert doc["recall@3"] == 1.0
    assert doc["precision@3"] == pytest.approx(2 / 3, abs=1e-4)
    assert doc["mrr@3"] == 1.0
    assert doc["precision@4"] == 0.5

    assert ev["evidence_recall@1"] == 0.5
    assert ev["evidence_precision@1"] == 1.0
    assert ev["all_evidence_hit@1"] == 0.0
    assert ev["evidence_recall@3"] == 1.0
    assert ev["evidence_precision@3"] == pytest.approx(2 / 3, abs=1e-4)
    assert ev["all_evidence_hit@3"] == 1.0
    assert ev["evidence_precision@4"] == 0.75

    assert other["excluded_source_rate@1"] == 0.0
    assert other["excluded_source_rate@3"] == 0.5
    assert other["excluded_source_rate_with_exclusions@3"] == 1.0
    assert other["duplicate_document_rate@1"] == 0.0
    assert other["duplicate_document_rate@3"] == pytest.approx(1 / 6, abs=1e-4)
    assert other["duplicate_document_rate@4"] == 0.25
    assert other["duplicate_evidence_rate@1"] == 0.0
    assert other["duplicate_evidence_rate@3"] == 0.0
    assert other["duplicate_evidence_rate@4"] == pytest.approx(1 / 3, abs=1e-4)
    assert other["returned_text_tokens@1_mean"] == 10.0
    assert other["returned_text_tokens@3_mean"] == 25.0
    assert other["returned_text_tokens@4_mean"] == 30.0
    assert overall["unanswerable_similarity"]["count"] == 1
    assert overall["latency_ms"]["count"] == 2
    assert overall["latency_ms"]["p50"] == 20.0

    assert metrics["by_question_type"]["multi_hop"]["count"] == 1
    assert metrics["by_question_type"]["unanswerable"]["count"] == 1
    assert metrics["by_question_type"]["unanswerable"]["document_metrics"] == {}
    assert metrics["by_question_type"]["multi_hop"]["evidence_metrics"][
        "all_evidence_hit@4"
    ] == 1.0
    assert metrics["failure_analysis"]["missed_evidence_total"] == 0


def test_failure_attribution_categories() -> None:
    def make_parsed(doc_id: str, text: str, heading: list[str]) -> dict:
        return {
            "doc_id": doc_id,
            "status": "ok",
            "file_type": "md",
            "text": text,
            "metadata": {"file_path": f"{doc_id}.md", "file_type": "md"},
            "segments": [
                {
                    "index": 0,
                    "text": text,
                    "char_start": 0,
                    "char_end": len(text),
                    "locator": {"file_type": "md", "heading_path": heading},
                }
            ],
        }

    def question(doc_id: str, heading: list[str], evidence_text: str) -> dict:
        return {
            "question_id": f"F-{doc_id}",
            "question_type": "single_hop",
            "difficulty": "easy",
            "question": f"query {doc_id}",
            "answerable": True,
            "expected_answer": "x",
            "gold_evidence": [
                {
                    "doc_id": doc_id,
                    "heading_path": heading,
                    "evidence_text": evidence_text,
                    "relevance": 3,
                }
            ],
            "excluded_doc_ids": [],
        }

    parsed_docs = [
        make_parsed("P1", "No such sentence.", ["H", "S"]),
        make_parsed("P2", "Missing proof.", ["H", "Other"]),
        make_parsed("P3", "Split evidence text here.", ["H", "S"]),
        make_parsed("P4", "Hidden match evidence.", ["H", "S"]),
    ]
    questions = [
        question("P1", ["H", "S"], "Missing proof."),
        question("P2", ["H", "S"], "Missing proof."),
        question("P3", ["H", "S"], "Split evidence text here."),
        question("P4", ["H", "S"], "Hidden match evidence."),
    ]
    hidden_text = "Hidden match evidence."
    hidden_chunk = {
        "chunk_id": "hidden",
        "doc_id": "P4",
        "text": hidden_text,
        "token_count": 5,
        "locator": {
            "file_path": "P4.md",
            "file_type": "md",
            "spans": [
                {
                    "file_type": "md",
                    "heading_path": ["H", "S"],
                    "char_start": 0,
                    "char_end": len(hidden_text),
                    "line_start": 1,
                    "line_end": 1,
                }
            ],
        },
        "metadata": {},
    }
    outcomes = {}
    for q in questions:
        filler = _result(1, f"filler-{q['question_id']}", "FILL", 0.1)
        ordered = [filler["chunk_id"]] + [f"o{i}" for i in range(2, 10)] + ["hidden"]
        outcomes[q["question"]] = _outcome(
            [filler],
            ["FILL"],
            ordered if q["question"] == "query P4" else [filler["chunk_id"]],
        )
    retriever = FakeRetriever(outcomes)
    _, metrics = evaluation.evaluate_questions(
        questions,
        parsed_docs,
        [hidden_chunk],
        retriever,
        {"evaluation": {"ks": [1]}},
    )
    failure = metrics["failure_analysis"]
    assert failure["missed_evidence_total"] == 4
    assert failure["missed_evidence_by_reason"] == {
        "chunking_boundary": 1,
        "locator_mismatch": 1,
        "not_retrieved_topk": 1,
        "parsing_missing_text": 1,
    }
    by_doc = {item["doc_id"]: item for item in failure["missed_evidence"]}
    assert by_doc["P1"]["miss_reason"] == "parsing_missing_text"
    assert by_doc["P2"]["miss_reason"] == "locator_mismatch"
    assert by_doc["P3"]["miss_reason"] == "chunking_boundary"
    assert by_doc["P4"]["miss_reason"] == "not_retrieved_topk"
    assert by_doc["P4"]["full_index_best_rank"] == 10


# ---------------------------------------------------------------------------
# 7. Cache reuse and invalidation
# ---------------------------------------------------------------------------


def _fingerprint_set(config: dict, docs: list[dict], revision: str = "rev1") -> tuple[str, str, str]:
    model_identity = {
        "model_name": config["embedding"]["model_name"],
        "revision": revision,
    }
    parse_fp = run.compute_parse_fingerprint(config, docs)
    chunk_fp = run.compute_chunk_fingerprint(config, parse_fp, model_identity)
    embed_fp = run.compute_embedding_fingerprint(config, chunk_fp, model_identity)
    return parse_fp, chunk_fp, embed_fp


def test_fingerprints_invalidate_downstream_stages(baseline_config: dict) -> None:
    docs = [
        {
            "doc_id": "A",
            "file_path": "a.md",
            "file_type": "md",
            "sha256": "hash-a",
        }
    ]
    base_parse, base_chunk, base_embed = _fingerprint_set(baseline_config, docs)

    chunk_changed = copy.deepcopy(baseline_config)
    chunk_changed["chunking"]["chunk_overlap"] = 8
    parse_fp, chunk_fp, embed_fp = _fingerprint_set(chunk_changed, docs)
    assert parse_fp == base_parse
    assert chunk_fp != base_chunk
    assert embed_fp != base_embed

    parse_changed = copy.deepcopy(baseline_config)
    parse_changed["parsing"]["ocr"]["languages"] = "eng"
    parse_fp, chunk_fp, embed_fp = _fingerprint_set(parse_changed, docs)
    assert parse_fp != base_parse
    assert chunk_fp != base_chunk
    assert embed_fp != base_embed

    docs_changed = [{**docs[0], "sha256": "hash-b"}]
    parse_fp, chunk_fp, embed_fp = _fingerprint_set(baseline_config, docs_changed)
    assert parse_fp != base_parse
    assert chunk_fp != base_chunk
    assert embed_fp != base_embed

    parse_fp, chunk_fp, embed_fp = _fingerprint_set(
        baseline_config, docs, revision="rev2"
    )
    assert parse_fp == base_parse
    assert chunk_fp != base_chunk
    assert embed_fp != base_embed

    embedding_changed = copy.deepcopy(baseline_config)
    embedding_changed["embedding"]["normalize"] = False
    parse_fp, chunk_fp, embed_fp = _fingerprint_set(embedding_changed, docs)
    assert parse_fp == base_parse
    assert chunk_fp == base_chunk
    assert embed_fp != base_embed


def _parse_only_config(tmp_path: Path) -> dict:
    config = copy.deepcopy(run.load_config())
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    md_text = "# Title\n\nBody text.\n"
    txt_text = "line one\nline two\n"
    (knowledge / "a.md").write_text(md_text, encoding="utf-8")
    (knowledge / "b.txt").write_text(txt_text, encoding="utf-8")
    rows = [
        {
            "doc_id": "A",
            "file_path": "a.md",
            "file_type": "md",
            "title": "A",
            "sha256": _sha256(md_text.encode("utf-8")),
        },
        {
            "doc_id": "B",
            "file_path": "b.txt",
            "file_type": "txt",
            "title": "B",
            "sha256": _sha256(txt_text.encode("utf-8")),
        },
    ]
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "documents.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    (data_dir / "dev.jsonl").write_text(
        json.dumps(
            {
                "question_id": "D001",
                "question": "unused",
                "question_type": "single_hop",
                "answerable": True,
                "gold_evidence": [],
                "excluded_doc_ids": [],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    config["data"]["knowledge_dir"] = str(knowledge)
    config["data"]["metadata_path"] = str(data_dir / "documents.jsonl")
    config["data"]["dev_benchmark_path"] = str(data_dir / "dev.jsonl")
    config["experiment"]["output_dir"] = str(tmp_path / "out")
    return config


def test_parse_stage_cache_reuse_and_invalidation(tmp_path: Path) -> None:
    config = _parse_only_config(tmp_path)
    first = run.execute(config, "parse")
    assert first["stages"]["parsing"]["cache_hit"] is False
    parsed_path = tmp_path / "out" / "parsed.jsonl"
    first_mtime = parsed_path.stat().st_mtime_ns
    first_fp = first["fingerprints"]["parse"]

    second = run.execute(config, "parse")
    assert second["stages"]["parsing"]["cache_hit"] is True
    assert parsed_path.stat().st_mtime_ns == first_mtime
    assert second["fingerprints"]["parse"] == first_fp

    # Changing chunking parameters does not invalidate parsed cache, but changes
    # downstream fingerprints.
    chunk_config = copy.deepcopy(config)
    chunk_config["chunking"]["chunk_overlap"] = 8
    third = run.execute(chunk_config, "parse")
    assert third["stages"]["parsing"]["cache_hit"] is True
    assert third["fingerprints"]["parse"] == first_fp
    assert third["fingerprints"]["chunking"] != first["fingerprints"]["chunking"]

    # Changing a source document hash/content invalidates parsed cache.
    knowledge = Path(config["data"]["knowledge_dir"])
    md_path = knowledge / "a.md"
    new_md = "# Title\n\nChanged body text.\n"
    md_path.write_text(new_md, encoding="utf-8")
    rows = [
        json.loads(line)
        for line in Path(config["data"]["metadata_path"])
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    rows[0]["sha256"] = _sha256(new_md.encode("utf-8"))
    Path(config["data"]["metadata_path"]).write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    fourth = run.execute(config, "parse")
    assert fourth["stages"]["parsing"]["cache_hit"] is False
    assert fourth["fingerprints"]["parse"] != first_fp

    # Changing parser configuration invalidates parsed cache as well.
    parser_changed = copy.deepcopy(config)
    parser_changed["parsing"]["ocr"]["languages"] = "eng"
    fifth = run.execute(parser_changed, "parse")
    assert fifth["stages"]["parsing"]["cache_hit"] is False

    forced = run.execute(parser_changed, "parse", force=True)
    assert forced["stages"]["parsing"]["cache_hit"] is False


def test_index_stage_cache_reuse_and_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = copy.deepcopy(run.load_config())
    config["experiment"]["output_dir"] = str(tmp_path / "out")
    output_dir = tmp_path / "out"
    output_dir.mkdir(parents=True)
    chunks = [_chunk_row("c1", "A", "alpha")]
    indexing.write_jsonl(output_dir / "chunks.jsonl", chunks)
    embeddings = np.array([[1.0, 0.0]], dtype=np.float32)
    indexing.save_embeddings(output_dir / "embeddings.npy", embeddings)
    previous = {
        "model": {"model_name": config["embedding"]["model_name"]},
        "fingerprints": {"parse": "p", "chunking": "chunk-fp", "embedding": "embed-fp"},
        "stages": {
            "chunking": {
                "status": "completed",
                "stats": {"chunk_count": 1},
            },
            "embedding": {
                "status": "completed",
                "stats": {"vector_count": 1},
            },
        },
    }

    def fail_load(*args, **kwargs):
        raise RuntimeError("model should not be loaded on cache hit")

    monkeypatch.setattr(run, "load_tokenizer_and_model_info", fail_load)
    monkeypatch.setattr(run, "load_embedding_model", fail_load)
    loaded_chunks, loaded_embeddings, model_info, chunk_stage, embed_stage = (
        run.run_index_stages(
            config,
            [],
            "chunk-fp",
            "embed-fp",
            previous,
            False,
        )
    )
    assert chunk_stage["cache_hit"] is True
    assert embed_stage["cache_hit"] is True
    assert loaded_chunks[0]["chunk_id"] == "c1"
    np.testing.assert_allclose(loaded_embeddings, embeddings)
    assert model_info["model_name"] == config["embedding"]["model_name"]

    # Chunk fingerprint mismatch invalidates chunking (and triggers model load).
    with pytest.raises(RuntimeError, match="model should not be loaded"):
        run.run_index_stages(
            config,
            [],
            "changed-chunk-fp",
            "embed-fp",
            previous,
            False,
        )

    # Chunk cache is reused, embedding fingerprint mismatch invalidates embedding.
    with pytest.raises(RuntimeError, match="model should not be loaded"):
        run.run_index_stages(
            config,
            [],
            "chunk-fp",
            "changed-embed-fp",
            previous,
            False,
        )

    with pytest.raises(RuntimeError, match="model should not be loaded"):
        run.run_index_stages(
            config,
            [],
            "chunk-fp",
            "embed-fp",
            previous,
            True,
        )


# ---------------------------------------------------------------------------
# 8. Parse failures and empty documents are recorded, never silently dropped
# ---------------------------------------------------------------------------


def test_parse_failures_and_empty_documents_are_recorded(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    (root / "ok.md").write_text("# OK\n\ncontent\n", encoding="utf-8")
    (root / "empty.md").write_text("   \n\n", encoding="utf-8")
    (root / "broken.json").write_text("{not json", encoding="utf-8")
    (root / "unsupported.csv").write_text("a,b\n", encoding="utf-8")
    config = _parse_config(root)
    rows = [
        _meta("OK", "ok.md", "md"),
        _meta("EMPTY", "empty.md", "md"),
        _meta("BROKEN", "broken.json", "json"),
        _meta("MISSING", "missing.txt", "txt"),
        _meta("UNSUPPORTED", "unsupported.csv", "csv"),
    ]
    records, stats = parsing.parse_all_documents(config, rows)
    assert [record["doc_id"] for record in records] == [
        "OK",
        "EMPTY",
        "BROKEN",
        "MISSING",
        "UNSUPPORTED",
    ]
    assert [record["status"] for record in records] == [
        "ok",
        "empty",
        "failed",
        "failed",
        "failed",
    ]
    assert records[0]["text_chars"] > 0
    assert records[1]["error"] == "no extractable text"
    assert "JSONDecodeError" in records[2]["error"]
    assert "FileNotFoundError" in records[3]["error"]
    assert "unsupported file type" in records[4]["error"]
    assert stats["overall"]["total"] == 5
    assert stats["overall"]["ok"] == 1
    assert stats["overall"]["empty"] == 1
    assert stats["overall"]["failed"] == 3
    assert {item["doc_id"] for item in stats["failures"]} == {
        "BROKEN",
        "MISSING",
        "UNSUPPORTED",
    }
    assert stats["empty_documents"] == [{"doc_id": "EMPTY", "file_type": "md"}]
    for record in records:
        assert "elapsed_ms" in record
        assert "text" in record
        assert "locator" in record
        assert record["metadata"]["doc_id"] == record["doc_id"]


def test_chunking_records_documents_without_chunks(tokenizer_bundle) -> None:
    tokenizer, model_info = tokenizer_bundle
    config = copy.deepcopy(run.load_config())
    ok_doc, _ = _long_markdown_document()
    empty_doc = {
        "doc_id": "DEMPTY",
        "status": "empty",
        "error": "no extractable text",
        "file_type": "md",
        "text": "",
        "segments": [],
        "metadata": _meta("DEMPTY", "e.md", "md"),
    }
    failed_doc = {
        "doc_id": "DFAIL",
        "status": "failed",
        "error": "JSONDecodeError: bad",
        "file_type": "json",
        "text": "",
        "segments": [],
        "metadata": _meta("DFAIL", "f.json", "json"),
    }
    chunks, summary = indexing.chunk_documents(
        [ok_doc, empty_doc, failed_doc],
        tokenizer,
        model_info,
        config,
    )
    assert chunks
    assert {chunk["doc_id"] for chunk in chunks} == {"DOK"}
    assert {item["doc_id"] for item in summary["documents_without_chunks"]} == {
        "DEMPTY",
        "DFAIL",
    }
    assert summary["documents_total"] == 3
    assert summary["documents_with_chunks"] == 1


def test_dataset_metadata_sha_consistency() -> None:
    config = copy.deepcopy(run.load_config())
    metadata_rows = parsing.load_metadata(config)
    data_info, doc_entries = run.compute_data_info(config, metadata_rows)
    assert data_info["documents"] == 162
    assert data_info["sha256_mismatches"] == 0
    assert all(entry["sha256"] == entry["metadata_sha256"] for entry in doc_entries)
    assert config["data"]["dev_benchmark_path"].endswith("dev.jsonl")
