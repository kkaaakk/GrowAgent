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


def _text_image(kind: str):
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    random = __import__("random")
    random.seed(7)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 28)
    except Exception:
        font = ImageFont.load_default()
    if kind == "sparse":
        image = Image.new("RGB", (900, 600), "white")
        ImageDraw.Draw(image).text((60, 80), "Meeting notes", fill=(20, 20, 20), font=font)
        return image
    if kind == "handwritten":
        image = Image.new("RGB", (900, 1200), "white")
        draw = ImageDraw.Draw(image)
        for _ in range(260):
            x, y = random.randint(60, 780), random.randint(60, 1080)
            points = [(x, y)]
            for _ in range(5):
                x += random.randint(-22, 26)
                y += random.randint(-14, 16)
                points.append((x, y))
            draw.line(points, fill=(25, 35, 120), width=3)
        return image.filter(ImageFilter.GaussianBlur(0.6))
    if kind == "pale_scan":
        image = Image.new("RGB", (800, 1000), (250, 248, 240))
        draw = ImageDraw.Draw(image)
        for row in range(12):
            draw.line([(60, 100 + row * 60), (740, 100 + row * 60)], fill=(205, 200, 190), width=3)
        return image
    if kind == "resume":
        image = Image.new("RGB", (1000, 1400), "white")
        draw = ImageDraw.Draw(image)
        for row in range(30):
            draw.text(
                (60, 60 + row * 40),
                "Resume Project Experience Python FastAPI PostgreSQL",
                fill=(30, 30, 30),
                font=font,
            )
        return image
    image = Image.new("RGB", (1200, 800), (245, 246, 248))
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, 1200, 56], fill=(30, 60, 90))
    draw.rectangle([40, 90, 420, 760], fill=(255, 255, 255))
    for row in range(15):
        draw.text((60, 110 + row * 42), f"List item {row} description", fill=(40, 40, 40), font=font)
    return image


def test_blank_and_solid_images_fail_locally_before_remote(cloud, tmp_path):
    import numpy as np
    from PIL import Image

    blank = tmp_path / "blank.png"
    Image.new("RGB", (800, 600), "white").save(blank)
    with pytest.raises(parsing.EmptyDocument, match="空白"):
        parsing.parse_document(blank, "png", cloud)

    transparent = tmp_path / "transparent.png"
    Image.new("RGBA", (640, 480), (255, 255, 255, 0)).save(transparent)
    with pytest.raises(parsing.EmptyDocument):
        parsing.parse_document(transparent, "png", cloud)

    solid = tmp_path / "solid.jpg"
    Image.new("RGB", (640, 480), (32, 90, 180)).save(solid, quality=90)
    with pytest.raises(parsing.EmptyDocument):
        parsing.parse_document(solid, "jpg", cloud)

    noise = np.clip(
        np.full((600, 800), 255, dtype=np.int16)
        + np.random.default_rng(3).integers(-2, 3, (600, 800)),
        0,
        255,
    ).astype(np.uint8)
    noisy = tmp_path / "noisy.jpg"
    Image.fromarray(noise, "L").save(noisy, quality=60)
    with pytest.raises(parsing.EmptyDocument):
        parsing.parse_document(noisy, "jpg", cloud)

    # One clearly visible mark is not "blank": keep the existing remote route.
    speck = tmp_path / "speck.png"
    image = Image.new("RGB", (800, 600), "white")
    image.putpixel((400, 300), (0, 0, 0))
    image.save(speck)
    with pytest.raises(parsing.ParseError, match="ParseX"):
        parsing.parse_document(speck, "png", cloud)


def test_sparse_text_notes_and_screenshots_are_not_misjudged_blank(cloud, tmp_path):
    for kind, suffix in (
        ("sparse", "png"),
        ("handwritten", "jpg"),
        ("pale_scan", "png"),
        ("resume", "png"),
        ("screenshot", "png"),
    ):
        path = tmp_path / f"{kind}.{suffix}"
        _text_image(kind).save(path)
        with pytest.raises(parsing.ParseError, match="ParseX"):
            parsing.parse_document(path, suffix, cloud)
