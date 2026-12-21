"""Bounded local extraction. Source offsets address the stored canonical text."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

from por.rag.parsing import EmptyDocument, ParseError


class NeedsLayout(Exception):
    pass


def _markdown(source):
    from markdown_it import MarkdownIt

    lines = source.splitlines()
    headings = []
    end = 0
    for token in MarkdownIt().parse(source):
        if not token.map or token.map[0] < end:
            continue
        start, stop = token.map
        if token.type == "heading_open":
            level = int(token.tag[1:])
            headings = headings[: level - 1] + [lines[start].strip("# \t")]
        elif token.type in ("inline", "fence", "code_block", "html_block"):
            value = "\n".join(lines[start:stop])
            if re.search(r"!\[.*?\]\(|<img\b|^\s*\|?[-: ]+\|[-:| ]+$", value, re.M):
                raise NeedsLayout
            yield (
                value,
                dict(heading_path=list(headings), source_lines=[start + 1, stop]),
            )
        else:
            continue
        end = stop


def _pdf(path, s):
    import pypdfium2 as pdf

    with pdf.PdfDocument(path) as doc:
        if len(doc) > s.rag_max_pages:
            raise ParseError("PDF 页数超过限制")
        for i in range(len(doc)):
            page = doc[i]
            try:
                tp = page.get_textpage()
                try:
                    if tp.count_chars() > s.rag_max_chars:
                        raise ParseError("单页文本过长")
                    body = tp.get_text_bounded().replace("\r", "")
                finally:
                    tp.close()
                # Ruled tables, scans and mixed layouts require layout recognition.
                paths = 0
                for obj in page.get_objects():
                    if obj.type == pdf.raw.FPDF_PAGEOBJ_IMAGE:
                        x, y, r, t = obj.get_bounds()
                        if (
                            abs((x - r) * (y - t))
                            > 0.12 * page.get_width() * page.get_height()
                        ):
                            raise NeedsLayout
                    if obj.type == pdf.raw.FPDF_PAGEOBJ_PATH:
                        paths += 1
                if (
                    not body.strip()
                    or paths >= 6
                    or "\ufffd" in body
                    or "\0" in body
                    or len(re.findall(r"\S[ \t]{3,}\S", body)) >= 4
                ):
                    raise NeedsLayout
                for para in re.split(r"\n\s*\n", body):
                    yield para, dict(page=i + 1)
            finally:
                page.close()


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
            raise NeedsLayout
        root = xml("ppt/" + target)
        if (
            any(
                x.tag.split("}")[-1] not in {"nvGrpSpPr", "grpSpPr", "sp"}
                for x in root.findall("./{*}cSld/{*}spTree/*")
            )
            or root.find(".//{*}blip") is not None
        ):
            raise NeedsLayout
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
            raise NeedsLayout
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
        if any(
            e.tag.split("}")[-1] in {"tbl", "drawing", "pict", "object", "altChunk"}
            for e in root.iter()
        ):
            raise NeedsLayout
        headings = []
        for i, para in enumerate(root.iterfind(".//{*}p"), 1):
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
                    continue
            yield value, dict(heading_path=headings.copy(), paragraph=i)


def _local(path, typ, s):
    if typ in ("md", "json", "txt"):
        source = path.read_text(encoding="utf-8-sig")
        if len(source) > s.rag_max_chars:
            raise ParseError("文本超过字符限制")
        if typ == "md":
            yield from _markdown(source)
        else:
            for m in re.finditer(r"\S[\s\S]*?(?=\n[ \t]*\n|\Z)", source):
                yield m.group(), dict(source_start=m.start(), source_end=m.end())
    elif typ == "pdf":
        yield from _pdf(path, s)
    elif typ in ("docx", "pptx"):
        yield from _office(path, typ, s)
    else:
        from PIL import Image

        with Image.open(path) as image:
            if image.width * image.height > 12_000_000:
                raise ParseError("图片像素超过限制")
        raise NeedsLayout


def _collect(parts, typ, method, s):
    segments = []
    offset = 0
    for value, loc in parts:
        if not value.strip():
            continue
        end = offset + len(value)
        if end > s.rag_max_chars or len(segments) >= 3000:
            raise ParseError("文档字符或段落数量超过限制")
        loc = {
            "file_type": typ,
            "method": method,
            "page": None,
            "heading_path": [],
            **loc,
        }
        segments.append(
            dict(
                index=len(segments),
                text=value,
                char_start=offset,
                char_end=end,
                locator=loc,
                item_type="TextItem",
                item_ref="",
                heading_path=loc["heading_path"],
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
        anomalies=[],
    )


def parse_light(path: Path, typ, s, **remote):
    if path.stat().st_size > s.rag_max_bytes:
        raise ParseError("文件超过云端处理大小限制")
    try:
        return _collect(_local(path, typ, s), typ, "local_" + typ, s)
    except NeedsLayout:
        from por.rag.parsex import layouts

        return _collect(layouts(path, typ, s, **remote), typ, "parsex", s)
