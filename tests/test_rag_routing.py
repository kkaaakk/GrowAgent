"""Cloud light-parser routing, table extraction and span localization checks."""

from pathlib import Path

import pytest

from por.config import Settings
from por.rag import chunking, light, parsing

FIXTURES = Path(__file__).parent / "fixtures" / "routing"


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setenv("POR_RAG_MODE", "cloud")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture-secret")
    monkeypatch.setenv("POR_RAG_MILVUS_TOKEN", "fixture-secret")
    monkeypatch.setenv("POR_RAG_MILVUS_URI", "https://fixture.invalid")
    monkeypatch.setenv("POR_RAG_WORKSPACE_ID", "")
    monkeypatch.setenv("POR_RAG_SIGNED_URL_DIR", "")
    return Settings.from_env()


def test_pdf_routing_boundaries_and_two_column_flag(cloud):
    pytest.importorskip("pypdfium2")
    for name in ("paths_5.pdf", "paths_6.pdf"):
        parsed = parsing.parse_document(FIXTURES / name, "pdf", cloud)
        assert parsed["method"] == "local_pdf"
    for name in (
        "image_10pct.pdf",
        "image_15pct.pdf",
        "tiny_one_char.pdf",
        "short_three_chars.pdf",
        "garbled.pdf",
    ):
        with pytest.raises(parsing.ParseError, match="ParseX"):
            parsing.parse_document(FIXTURES / name, "pdf", cloud)
    with pytest.raises(parsing.EmptyDocument):
        parsing.parse_document(FIXTURES / "blank.pdf", "pdf", cloud)
    with pytest.raises(parsing.ParseError, match="ParseX"):
        parsing.parse_document(FIXTURES / "table_pdf.pdf", "pdf", cloud)
    text = parsing.parse_document(FIXTURES / "text_pdf.pdf", "pdf", cloud)
    assert text["method"] == "local_pdf"
    two = parsing.parse_document(FIXTURES / "twocol_pdf.pdf", "pdf", cloud)
    assert two["method"] == "local_pdf"
    assert any(x["kind"] == "multi_column_risk" for x in two["anomalies"])


def test_image_heuristics_distinguish_logo_from_content(cloud):
    page_w, page_h = 600.0, 800.0
    logo = {"bounds": (10.0, 10.0, 120.0, 140.0), "ratio": 0.031}
    assert light._decorative_image(
        logo["bounds"], logo["ratio"], page_w, page_h, 12
    )
    assert not light._suspicious_images([logo], page_w, page_h, 12)
    content = {"bounds": (60.0, 18.0, 284.0, 242.0), "ratio": 0.105}
    assert light._suspicious_images([content], page_w, page_h, 15)
    # A modest image on a text-dense page can still be decorative; a large one is not.
    small = {"bounds": (200.0, 300.0, 240.0, 340.0), "ratio": 0.034}
    assert not light._suspicious_images([small], page_w, page_h, 300)
    chart = {"bounds": (100.0, 200.0, 400.0, 500.0), "ratio": 0.1875}
    assert light._suspicious_images([chart], page_w, page_h, 300)
    assert not light._grid_paths(
        [(59.0, y, 521.0, y + 2) for y in range(280, 322, 8)], 595.0, 842.0
    )
    assert light._grid_paths(
        [(50, 400, 550, 402), (50, 300, 550, 302), (100, 300, 102, 420), (400, 300, 402, 420)],
        595.0,
        842.0,
    )


def test_simple_docx_and_markdown_tables_stay_local(cloud, tmp_path):
    pytest.importorskip("defusedxml")
    pytest.importorskip("markdown_it")
    parsed = parsing.parse_document(FIXTURES / "simple_table_docx.docx", "docx", cloud)
    assert parsed["method"] == "local_docx"
    tables = [s for s in parsed["segments"] if s["item_type"] == "TableItem"]
    assert len(tables) == 1
    assert "| 姓名 | 岗位 |" in tables[0]["text"]
    assert "| 张三 | 后端 |" in tables[0]["text"]
    assert tables[0]["locator"]["heading_path"] == ["第一章 成员"]
    chunks = chunking.chunk_document(dict(parsed, document_id="docx"), cloud)
    assert any("| 李四 | 前端 |" in c["text"] for c in chunks)
    with pytest.raises(parsing.ParseError, match="ParseX"):
        parsing.parse_document(FIXTURES / "rich_docx.docx", "docx", cloud)

    md = (
        "# 指标报告\n\n## 季度数据\n\n| 指标 | 数值 |\n| --- | --- |\n"
        "| QPS | 800 |\n| 延迟 | 120 ms |\n\n结论：系统稳定。\n"
    )
    path = tmp_path / "table.md"
    path.write_text(md, encoding="utf8")
    parsed_md = parsing.parse_document(path, "md", cloud)
    assert parsed_md["method"] == "local_md"
    md_tables = [s for s in parsed_md["segments"] if s["item_type"] == "TableItem"]
    assert len(md_tables) == 1 and "| QPS | 800 |" in md_tables[0]["text"]
    assert md_tables[0]["locator"]["heading_path"] == ["指标报告", "季度数据"]
    md_chunks = chunking.chunk_document(dict(parsed_md, document_id="md"), cloud)
    assert any("| 延迟 | 120 ms |" in c["text"] for c in md_chunks)

    complex_md = tmp_path / "complex.md"
    complex_md.write_text(md + "\n![图](arch.png)\n", encoding="utf8")
    with pytest.raises(parsing.ParseError, match="ParseX"):
        parsing.parse_document(complex_md, "md", cloud)


def test_whitespace_normalized_and_repeated_span_localization():
    segment = {"text": "第一行  \n第二行"}
    located = chunking._locate_piece(segment, "第一行\n第二行", 0)
    assert located[:3] == (0, 9, "exact")
    assert located[3] == "whitespace_normalized"
    repeated = {"text": "重复字段中间重复字段"}
    first = chunking._locate_piece(repeated, "重复字段", 0)
    second = chunking._locate_piece(repeated, "重复字段", first[1])
    assert first[:3] == (0, 4, "exact") and second[:3] == (6, 10, "exact")
    fuzzy = chunking._locate_piece({"text": "完全不同的内容"}, "完全不同内容", 0)
    assert fuzzy is not None and fuzzy[2] == "approx"


def test_long_multilingual_chunks_stay_under_embedding_guard(cloud):
    parts = [
        "中文测试内容。" * 400,
        "The quick brown fox jumps over the lazy dog. " * 150,
        "1234567890" * 250,
        "def f(x):\n    return x + 1\n\n" * 150,
        "混合English 123 文本测试。" * 250,
    ]
    segments = []
    text_parts = []
    offset = 0
    for value in parts:
        segments.append(
            {
                "index": len(segments),
                "text": value,
                "char_start": offset,
                "char_end": offset + len(value),
                "locator": {"file_type": "txt", "method": "local_txt", "page": None, "heading_path": []},
                "item_type": "TextItem",
                "item_ref": "",
                "heading_path": [],
            }
        )
        text_parts.append(value)
        offset += len(value) + 2
    document = {
        "document_id": "long",
        "text": "\n\n".join(text_parts),
        "segments": segments,
        "docling": None,
        "method": "local_txt",
        "anomalies": [],
    }
    chunks = chunking.chunk_document(document, cloud)
    assert len(chunks) > len(parts)
    assert all(len(c["text"].encode("utf8")) <= 8000 for c in chunks)
    assert all(c["token_count"] == len(c["text"].encode("utf8")) for c in chunks)
    assert all(c["locator"]["token_count_unit"] == "utf8_bytes_upper_bound" for c in chunks)
    assert all(q == "exact" for c in chunks for q in c["span_quality"])
