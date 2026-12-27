"""Bounded local extraction. Source offsets address the stored canonical text."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

from por.rag.parsing import EmptyDocument, ParseError


class NeedsLayout(Exception):
    """The document may lose content locally; route the whole document remotely."""

    def __init__(self, reason: str = ""):
        super().__init__(reason)
        self.reason = reason


# A document with fewer meaningful characters is too likely to be a scan/cover
# with a thin text layer; do not publish it as a complete local extraction.
MIN_LOCAL_EFFECTIVE_CHARS = 8

# A canvas is treated as blank only when it is nearly uniform: no visible mark
# (contrast against the background) anywhere, low luminance spread and a high
# spread below the JPEG/dust noise floor. Sparse text, handwritten notes and
# light-toned scans keep real marks well above these limits.
BLANK_MAX_CONTRAST = 24
BLANK_MAX_STD = 4.0


def image_blank_stats(image) -> dict:
    """Return lightweight grayscale contrast statistics for one decoded image."""
    import numpy as np
    from PIL import Image

    if image.mode in ("RGBA", "LA", "PA") or (
        image.mode == "P" and "transparency" in image.info
    ):
        # Transparent pixels must be composited on white, not treated as black ink.
        canvas = Image.new("RGBA", image.size, (255, 255, 255, 255))
        gray = Image.alpha_composite(canvas, image.convert("RGBA")).convert("L")
    else:
        gray = image.convert("L")
    values = np.asarray(gray, dtype=np.uint8)
    if values.size == 0:
        return {"std": 0.0, "max_contrast": 0, "ink_ratio": 0.0}
    background = int(np.median(values))
    diff = np.abs(values.astype(np.int16) - background)
    return {
        "std": float(values.std()),
        "max_contrast": int(diff.max()),
        "ink_ratio": float(np.count_nonzero(diff > BLANK_MAX_CONTRAST)) / values.size,
    }


def is_blank_image(image) -> bool:
    """Decide from pixel statistics whether an image has no visible content.

    This is deliberately conservative and content-independent: it never looks
    for particular strings or calls a vision model, so upstream ParseX
    template text can never be mistaken for a reason to accept a blank page.
    """
    stats = image_blank_stats(image)
    return (
        stats["max_contrast"] <= BLANK_MAX_CONTRAST
        and stats["std"] <= BLANK_MAX_STD
        and stats["ink_ratio"] == 0.0
    )


def _markdown(source, anomalies=None):
    from markdown_it import MarkdownIt

    lines = source.splitlines()
    headings = []
    end = 0
    md = MarkdownIt().enable("table")
    for token in md.parse(source):
        if not token.map or token.map[0] < end:
            continue
        start, stop = token.map
        if token.type == "heading_open":
            level = int(token.tag[1:])
            headings = headings[: level - 1] + [lines[start].strip("# \t")]
            end = stop
        elif token.type == "table_open":
            block = "\n".join(lines[start:stop])
            rows = [line.strip() for line in lines[start:stop] if line.strip()]
            # Only standard pipe tables stay local. HTML, merged/embedded or
            # irregular tables continue to ParseX for structure recovery.
            if (
                len(rows) < 2
                or re.search(r"<table\b|<img\b|!\[.*?\]\(", block, re.I)
                or not re.match(
                    r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?$", rows[1]
                )
            ):
                raise NeedsLayout("markdown_table_complex")
            yield (
                block,
                dict(
                    heading_path=list(headings),
                    source_lines=[start + 1, stop],
                    item_type="TableItem",
                ),
            )
            end = stop
        elif token.type in ("inline", "fence", "code_block", "html_block"):
            value = "\n".join(lines[start:stop])
            if re.search(r"!\[.*?\]\(|<img\b|<table\b", value, re.I):
                raise NeedsLayout("markdown_image_or_html_table")
            yield (
                value,
                dict(heading_path=list(headings), source_lines=[start + 1, stop]),
            )
            end = stop
        else:
            continue


def _page_number_only(body: str) -> bool:
    compact = re.sub(r"\s+", "", body)
    if not compact:
        return False
    return bool(
        re.fullmatch(
            r"(?:第\d+页(?:共\d+页)?|[-—–]*\d+[-—–]*|\d+/\d+|page\d+(?:of\d+)?)",
            compact,
            re.I,
        )
    )


def _bounds(obj, page_width, page_height):
    try:
        x, y, r, t = obj.get_bounds()
    except Exception:
        return None
    if not all(isinstance(v, (int, float)) for v in (x, y, r, t)):
        return None
    x0, x1 = sorted((float(x), float(r)))
    y0, y1 = sorted((float(y), float(t)))
    return x0, y0, x1, y1


def _decorative_image(bounds, ratio, page_width, page_height, effective_chars):
    x0, y0, x1, y1 = bounds
    width, height = x1 - x0, y1 - y0
    if width <= 0 or height <= 0:
        return True
    if ratio <= 0.02:
        return True
    # Corner/edge logos and thin banners are ignored only when tiny and at a page edge.
    horizontal_edge = (x1 <= 0.35 * page_width and x0 >= -2) or (
        x0 >= 0.65 * page_width and x1 <= page_width + 2
    )
    vertical_edge = (y1 <= 0.25 * page_height) or (
        y0 >= 0.75 * page_height - 2 and y1 <= page_height + 2
    )
    if horizontal_edge and vertical_edge and ratio <= 0.05:
        return True
    if ratio <= 0.05 and (
        width <= 0.10 * page_width or height <= 0.10 * page_height
    ):
        return True
    if ratio < 0.05 and effective_chars >= 200:
        return True
    return False


def _suspicious_images(images, page_width, page_height, effective_chars):
    """Decide from area, count, position, shape and surrounding text together."""
    content = [
        item
        for item in images
        if not _decorative_image(
            item["bounds"],
            item["ratio"],
            page_width,
            page_height,
            effective_chars,
        )
    ]
    if not content:
        return False
    max_ratio = max(item["ratio"] for item in content)
    total_ratio = sum(item["ratio"] for item in content)
    if max_ratio >= 0.08:
        return True
    if max_ratio >= 0.05 and effective_chars < 400:
        return True
    if max_ratio >= 0.03 and effective_chars < 80:
        return True
    if len(content) >= 2 and total_ratio >= 0.06 and effective_chars < 200:
        return True
    if total_ratio >= 0.15:
        return True
    return False


def _grid_paths(paths, page_width, page_height):
    """Detect ruled tables/lines without treating every path object as a table."""
    horizontal = vertical = 0
    for x0, y0, x1, y1 in paths:
        width, height = x1 - x0, y1 - y0
        if width <= 0.02 * page_width and height >= 0.08 * page_height:
            vertical += 1
        elif height <= 0.02 * page_height and width >= 0.08 * page_width:
            horizontal += 1
    return horizontal >= 2 and vertical >= 2


def _multi_column_risk(text_boxes, page_width: float) -> bool:
    """Detect two-column-like text blocks from native text-object geometry.

    This is only a risk flag for known reading-order limitations; ParseX has the
    same limitation on double-column layouts, so the document is not routed
    remotely solely for this signal.
    """
    if page_width <= 0 or len(text_boxes) < 4:
        return False
    rows = []
    for box in sorted(text_boxes, key=lambda b: -(b[1] + b[3])):
        x0, y0, x1, y1 = box
        height = max(1.0, y1 - y0)
        for row in rows:
            ry0, ry1 = row["y0"], row["y1"]
            overlap = min(y1, ry1) - max(y0, ry0)
            if overlap > 0.5 * min(height, max(1.0, ry1 - ry0)):
                row["boxes"].append(box)
                row["y0"] = min(y0, ry0)
                row["y1"] = max(y1, ry1)
                break
        else:
            rows.append({"y0": y0, "y1": y1, "boxes": [box]})
    paired = []
    for row in rows:
        boxes = sorted(row["boxes"])
        if len(boxes) < 2:
            continue
        gaps = [b[0] - a[2] for a, b in zip(boxes, boxes[1:])]
        if max(gaps) >= 0.015 * page_width:
            paired.append((boxes[0][0], boxes[-1][0]))
    if len(paired) < 2:
        return False
    lefts = [x[0] for x in paired]
    rights = [x[1] for x in paired]
    return (
        max(lefts) - min(lefts) <= 0.15 * page_width
        and max(rights) - min(rights) <= 0.15 * page_width
    )


def _pdf(path, s, anomalies=None):
    import pypdfium2 as pdf

    with pdf.PdfDocument(path) as doc:
        if len(doc) > s.rag_max_pages:
            raise ParseError("PDF 页数超过限制")
        total_effective = 0
        yielded = 0
        for i in range(len(doc)):
            page = doc[i]
            try:
                width, height = float(page.get_width()), float(page.get_height())
                tp = page.get_textpage()
                try:
                    if tp.count_chars() > s.rag_max_chars:
                        raise ParseError("单页文本过长")
                    body = tp.get_text_bounded().replace("\r", "")
                finally:
                    tp.close()
                effective = len(re.sub(r"\s+", "", body))
                images = []
                paths = []
                text_boxes = []
                text_objects = 0
                for obj in page.get_objects():
                    if obj.type == pdf.raw.FPDF_PAGEOBJ_TEXT:
                        text_objects += 1
                        box = _bounds(obj, width, height)
                        if box:
                            text_boxes.append(box)
                    elif obj.type == pdf.raw.FPDF_PAGEOBJ_IMAGE:
                        bounds = _bounds(obj, width, height)
                        if bounds:
                            x0, y0, x1, y1 = bounds
                            area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
                            ratio = min(1.0, area / max(1.0, width * height))
                            images.append(dict(bounds=bounds, ratio=ratio))
                    elif obj.type == pdf.raw.FPDF_PAGEOBJ_PATH:
                        bounds = _bounds(obj, width, height)
                        if bounds:
                            paths.append(bounds)
                if "\ufffd" in body or "\0" in body:
                    raise NeedsLayout("pdf_garbled_text")
                if _suspicious_images(images, width, height, effective):
                    raise NeedsLayout("pdf_image_may_contain_content")
                if _grid_paths(paths, width, height):
                    raise NeedsLayout("pdf_ruled_table")
                if len(paths) >= 40 and effective < 100:
                    raise NeedsLayout("pdf_complex_vectors")
                if not body.strip():
                    if text_objects:
                        # Text objects exist but the text layer is empty/garbled
                        # (platform font differences); never publish as blank.
                        raise NeedsLayout("pdf_text_layer_unreadable")
                    # Truly blank page (no text, no image/table): skip, do not
                    # trigger remote parsing for one blank page in a document.
                    continue
                if _page_number_only(body):
                    continue
                if _multi_column_risk(text_boxes, width):
                    if anomalies is not None and not any(
                        x.get("kind") == "multi_column_risk" for x in anomalies
                    ):
                        anomalies.append(
                            {
                                "kind": "multi_column_risk",
                                "detail": "possible two-column reading order; verify manually",
                            }
                        )
                total_effective += effective
                for para in re.split(r"\n\s*\n", body):
                    if para.strip():
                        yielded += 1
                        yield para, dict(page=i + 1)
            finally:
                page.close()
        if yielded == 0:
            raise EmptyDocument("未提取到有效正文")
        if total_effective < MIN_LOCAL_EFFECTIVE_CHARS:
            raise NeedsLayout("pdf_very_short_text")


def _xml_text(element) -> str:
    return "".join(node.text or "" for node in element.iterfind(".//{*}t"))


def _simple_docx_table(table):
    """Return markdown rows for a simple table, or None if it needs layout analysis."""

    def tag(element):
        return element.tag.split("}")[-1]

    if table.find(".//{*}tbl") is not None:
        return None
    if any(
        node.tag.split("}")[-1] in {"drawing", "pict", "object", "altChunk"}
        for node in table.iter()
    ):
        return None
    if any(
        node.tag.split("}")[-1] in {"gridSpan", "vMerge", "hMerge"}
        for node in table.iter()
    ):
        return None
    rows = []
    for row in table.findall("./{*}tr"):
        cells = []
        for child in list(row):
            name = tag(child)
            if name in {"trPr", "tblPrEx"}:
                continue
            if name != "tc":
                return None
            if child.find(".//{*}tbl") is not None:
                return None
            paragraphs = child.findall("./{*}p")
            if any(
                tag(item) not in {"tcPr", "p", "sdt", "sdtContent"}
                for item in list(child)
            ):
                return None
            value = "\n".join(_xml_text(para).strip() for para in paragraphs)
            cells.append(re.sub(r"\s+", " ", value).strip())
        if not cells:
            return None
        rows.append(cells)
    if not rows or len(rows) > 100:
        return None
    columns = len(rows[0])
    if columns < 1 or columns > 20 or any(len(row) != columns for row in rows):
        return None
    if not any(any(cell for cell in row) for row in rows):
        return None
    return rows


def _markdown_table(rows):
    def escape(value):
        return value.replace("|", "\\|").replace("\n", " ")

    lines = [
        "| " + " | ".join(escape(cell) for cell in rows[0]) + " |",
        "| " + " | ".join("---" for _ in rows[0]) + " |",
    ]
    for row in rows[1:]:
        lines.append("| " + " | ".join(escape(cell) for cell in row) + " |")
    return "\n".join(lines)


def _slides(z, s):
    """Extract only text shapes, following presentation order rather than filenames."""
    from defusedxml import ElementTree as ET

    def xml(name):
        if z.getinfo(name).file_size > 2 * 1024**2:
            raise ParseError("幻灯片 XML 超过限制")
        return ET.fromstring(z.read(name))

    rels = {
        r.get("Id"): r.get("Target", "")
        for r in xml("ppt/_rels/presentation.xml.rels")
        if r.get("Type", "").endswith("/slide") and not r.get("TargetMode")
    }
    slides = xml("ppt/presentation.xml").findall("./{*}sldIdLst/{*}sldId")
    if len(slides) > s.rag_max_pages:
        raise ParseError("幻灯片页数超过限制")
    for page, slide in enumerate(slides, 1):
        ref = next((v for k, v in slide.attrib.items() if k.endswith("}id")), "")
        target = rels.get(ref, "")
        if not re.fullmatch(r"slides/slide\d+\.xml", target):
            raise NeedsLayout("pptx_slide_target")
        root = xml("ppt/" + target)
        if (
            any(
                x.tag.split("}")[-1] not in {"nvGrpSpPr", "grpSpPr", "sp"}
                for x in root.findall("./{*}cSld/{*}spTree/*")
            )
            or root.find(".//{*}blip") is not None
        ):
            raise NeedsLayout("pptx_shape_or_image")
        title, body = [], []
        for shape in root.findall("./{*}cSld/{*}spTree/{*}sp"):
            ph = shape.find(".//{*}ph")
            dest = (
                title
                if ph is not None and ph.get("type") in ("title", "ctrTitle")
                else body
            )
            for para in shape.findall("./{*}txBody/{*}p"):
                value = "".join(x.text or "" for x in para.iterfind(".//{*}t")).strip()
                if value:
                    dest.append(value)
        if not (body or title):
            raise NeedsLayout("pptx_empty_slide")
        for i, value in enumerate(body or title, 1):
            yield (
                value,
                dict(page=page, paragraph=i, heading_path=title if body else []),
            )


def _office(path, typ, s):
    from defusedxml import ElementTree as ET

    with zipfile.ZipFile(path) as z:
        if (
            len(z.infolist()) > 2000
            or sum(x.file_size for x in z.infolist()) > 25 * 1024**2
        ):
            raise ParseError("Office 解压后超过限制")
        if typ == "pptx":
            yield from _slides(z, s)
            return
        if z.getinfo("word/document.xml").file_size > 4 * 1024**2:
            raise ParseError("Word 正文超过限制")
        root = ET.fromstring(z.read("word/document.xml"))
        body = root.find("./{*}body")
        if body is None:
            raise ParseError("Word 正文结构无效")
        if any(
            e.tag.split("}")[-1] in {"drawing", "pict", "object", "altChunk"}
            for e in root.iter()
        ):
            raise NeedsLayout("docx_drawing_or_object")
        headings = []
        paragraph = 0

        def emit_paragraph(para):
            nonlocal headings, paragraph
            paragraph += 1
            value = "".join(e.text or "" for e in para.iterfind(".//{*}t"))
            style = para.find("./{*}pPr/{*}pStyle")
            if style is not None:
                header = re.fullmatch(
                    r"(?:Heading|标题)\s*(\d+)",
                    next(iter(style.attrib.values()), ""),
                    re.I,
                )
                if header:
                    headings = headings[: int(header[1]) - 1] + [value]
                    return
            return (
                value,
                dict(heading_path=headings.copy(), paragraph=paragraph),
            )

        def walk(container):
            nonlocal headings, paragraph
            for child in list(container):
                name = child.tag.split("}")[-1]
                if name == "p":
                    row = emit_paragraph(child)
                    if row is not None:
                        yield row
                elif name == "tbl":
                    rows = _simple_docx_table(child)
                    if rows is None:
                        raise NeedsLayout("docx_complex_table")
                    yield (
                        _markdown_table(rows),
                        dict(
                            heading_path=headings.copy(),
                            paragraph=paragraph + 1,
                            item_type="TableItem",
                        ),
                    )
                elif name == "sdt":
                    content = child.find("./{*}sdtContent")
                    if content is not None:
                        yield from walk(content)

        yield from walk(body)


def _local(path, typ, s, anomalies=None):
    if typ in ("md", "json", "txt"):
        source = path.read_text(encoding="utf-8-sig")
        if len(source) > s.rag_max_chars:
            raise ParseError("文本超过字符限制")
        if typ == "md":
            yield from _markdown(source, anomalies)
        else:
            for m in re.finditer(r"\S[\s\S]*?(?=\n[ \t]*\n|\Z)", source):
                yield m.group(), dict(source_start=m.start(), source_end=m.end())
    elif typ == "pdf":
        yield from _pdf(path, s, anomalies)
    elif typ in ("docx", "pptx"):
        yield from _office(path, typ, s)
    else:
        from PIL import Image, UnidentifiedImageError

        try:
            with Image.open(path) as image:
                if image.width * image.height > 12_000_000:
                    raise ParseError("图片像素超过限制")
                if is_blank_image(image):
                    # Blank/solid images must fail locally: remote ParseX cannot
                    # know the page is empty and may return unrelated template text.
                    raise EmptyDocument("图片为空白或几乎不含可见内容，未识别到可索引文本")
        except UnidentifiedImageError as exc:
            raise ParseError("图片文件无法解码") from exc
        raise NeedsLayout("image_ocr_required")


def _collect(parts, typ, method, s, anomalies=None):
    segments = []
    offset = 0
    for value, loc in parts:
        if not value.strip():
            continue
        end = offset + len(value)
        if end > s.rag_max_chars or len(segments) >= 3000:
            raise ParseError("文档字符或段落数量超过限制")
        loc = dict(loc)
        item_type = loc.pop("item_type", "TextItem")
        merged = {
            "file_type": typ,
            "method": method,
            "page": None,
            "heading_path": [],
        }
        merged.update(loc)
        segments.append(
            dict(
                index=len(segments),
                text=value,
                char_start=offset,
                char_end=end,
                locator=merged,
                item_type=item_type,
                item_ref="",
                heading_path=merged.get("heading_path", []),
            )
        )
        offset = end + 2
    if not segments:
        raise EmptyDocument("未提取到有效正文")
    return dict(
        text="\n\n".join(x["text"] for x in segments),
        segments=segments,
        docling=None,
        method=method,
        anomalies=list(anomalies or []),
    )


def parse_light(path: Path, typ, s, metrics=None, **remote):
    if path.stat().st_size > s.rag_max_bytes:
        raise ParseError("文件超过云端处理大小限制")
    anomalies = []
    if metrics is not None:
        metrics["parse_route"] = "local"
        metrics["parsex_reason"] = "none"
    try:
        parts = list(_local(path, typ, s, anomalies))
        return _collect(parts, typ, "local_" + typ, s, anomalies)
    except NeedsLayout as exc:
        if metrics is not None:
            metrics["parse_route"] = "parsex"
            metrics["parsex_reason"] = exc.reason or "needs_layout"
        from por.rag.parsex import layouts

        parts = list(layouts(path, typ, s, metrics=metrics, **remote))
        return _collect(parts, typ, "parsex", s, anomalies)
