"""Docling / RapidOCR parsing with real source locators.

The production chain reuses the validated Phase 04.2.2 component behaviour:
PDF, DOCX, PPTX, Markdown and images go through Docling with RapidOCR and
table structure enabled. Plain TXT/JSON keep a deterministic native parser.
Every segment records character offsets plus the best available source
location (page/region, heading path or line range).
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Any

from por.config import Settings

log = logging.getLogger(__name__)


def sha256_file(path: Path) -> str:
    """Hash a file in fixed-size chunks instead of loading it into memory."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

DOCLING_TYPES = {"pdf", "docx", "pptx", "md", "png", "jpg", "jpeg"}
TEXT_TYPES = {"txt", "json"}
SUPPORTED_TYPES = DOCLING_TYPES | TEXT_TYPES
_CONTENT_LAYER_TYPES = (
    "TitleItem",
    "SectionHeaderItem",
    "TextItem",
    "ListItem",
    "CodeItem",
    "FormulaItem",
    "TableItem",
)


class ParseError(ValueError):
    pass


class EmptyDocument(ParseError):
    pass


def _top_left_region(prov: Any, doc: Any) -> tuple[list[float] | None, dict[str, Any]]:
    bbox = getattr(prov, "bbox", None)
    page_no = int(getattr(prov, "page_no", 0) or 0)
    if bbox is None or page_no <= 0:
        return None, {"page": page_no or None}
    page = doc.pages.get(page_no) if isinstance(doc.pages, dict) else None
    if page is None and isinstance(doc.pages, dict):
        page = doc.pages.get(str(page_no))
    x0, y0, x1, y1 = (float(value) for value in bbox.as_tuple())
    origin = str(getattr(bbox, "coord_origin", "")).lower().replace("_", "")
    height = float(page.size.height) if page is not None else None
    width = float(page.size.width) if page is not None else None
    converted = "bottomleft" in origin and height is not None
    top_y0 = height - y1 if converted else y0
    top_y1 = height - y0 if converted else y1
    return [
        round(x0, 2),
        round(top_y0, 2),
        round(x1, 2),
        round(top_y1, 2),
    ], {
        "page": page_no,
        "page_width": width,
        "page_height": height,
        "coord_origin": origin,
        "converted_from_bottomleft": converted,
    }


def _table_text(item: Any) -> str:
    try:
        rows: list[str] = []
        for row in item.data.grid:
            cells = [
                str(getattr(cell, "text", "") or "").strip()
                for cell in row
            ]
            cells = [cell for cell in cells if cell]
            if cells:
                rows.append(" ".join(cells))
        if rows:
            return "\n".join(rows)
    except Exception:
        pass
    return str(getattr(item, "text", "") or "")


def _item_text(item: Any) -> str:
    type_name = type(item).__name__
    if type_name == "TableItem":
        return _table_text(item)
    if type_name == "PictureItem":
        return ""
    return str(getattr(item, "text", "") or "")


class DoclingParser:
    """One configured converter per process; model loading happens once."""

    def __init__(self, settings: Settings):
        from docling.datamodel.accelerator_options import AcceleratorOptions
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import (
            PdfPipelineOptions,
            RapidOcrOptions,
        )
        from docling.document_converter import (
            DocumentConverter,
            ImageFormatOption,
            PdfFormatOption,
        )

        artifacts_path = None
        if settings.rag_docling_artifacts:
            candidate = Path(settings.rag_docling_artifacts).expanduser()
            if not candidate.is_absolute():
                candidate = Path.cwd() / candidate
            if candidate.is_dir():
                artifacts_path = candidate
            else:
                log.warning(
                    "Docling artifacts path %s is missing; using automatic models.",
                    candidate,
                )
        pipeline_options = PdfPipelineOptions(
            artifacts_path=artifacts_path,
            do_ocr=True,
            do_table_structure=True,
            generate_page_images=False,
            generate_picture_images=False,
        )
        pipeline_options.ocr_options = RapidOcrOptions(
            lang=["ch"], backend="onnxruntime", model_size="small"
        )
        pipeline_options.accelerator_options = AcceleratorOptions(
            device=settings.rag_embedding_device, num_threads=8
        )
        self.converter = DocumentConverter(
            allowed_formats=[
                InputFormat.PDF,
                InputFormat.IMAGE,
                InputFormat.MD,
                InputFormat.DOCX,
                InputFormat.PPTX,
            ],
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
                InputFormat.IMAGE: ImageFormatOption(pipeline_options=pipeline_options),
            },
        )

    def parse(self, path: Path, file_type: str) -> tuple[str, list[dict], Any, list[dict]]:
        document = self.converter.convert(path).document
        anomalies: list[dict] = []
        pieces: list[str] = []
        segments: list[dict] = []
        heading: list[str] = []
        offset = 0
        try:
            from docling_core.types.doc.common.content_layer import ContentLayer

            layers = set(ContentLayer)
        except Exception:
            layers = None
        for item, _level in document.iterate_items(
            with_groups=False, traverse_pictures=True, included_content_layers=layers
        ):
            type_name = type(item).__name__
            content_layer = str(getattr(item, "content_layer", "") or "").lower()
            if "furniture" in content_layer:
                continue
            if type_name == "PictureItem":
                continue
            if type_name == "TitleItem":
                value = str(getattr(item, "text", "") or "").strip()
                if value:
                    heading = [value]
                continue
            if type_name == "SectionHeaderItem":
                value = str(getattr(item, "text", "") or "").strip()
                if value:
                    level = int(getattr(item, "level", 1) or 1)
                    heading = [
                        part for part in heading[: max(0, level - 1)]
                    ]
                    heading.append(value)
                continue
            if type_name not in _CONTENT_LAYER_TYPES:
                continue
            text = _item_text(item).strip()
            if not text:
                continue
            locator: dict[str, Any]
            provs = list(getattr(item, "prov", []) or [])
            if not provs:
                locator = {
                    "file_type": file_type,
                    "heading_path": list(heading),
                }
            else:
                prov = provs[0]
                if len(provs) > 1:
                    anomalies.append(
                        {
                            "kind": "multiple_provenance",
                            "detail": f"{type_name} kept the first of {len(provs)} entries",
                        }
                    )
                if file_type == "md":
                    locator = {
                        "file_type": "md",
                        "heading_path": list(heading),
                    }
                else:
                    region, info = _top_left_region(prov, document)
                    if region is None:
                        locator = {
                            "file_type": file_type,
                            "page": info.get("page"),
                            "heading_path": list(heading),
                        }
                        anomalies.append(
                            {
                                "kind": "missing_provenance",
                                "detail": f"{type_name} has no usable bbox",
                            }
                        )
                    else:
                        locator = {
                            "file_type": file_type,
                            "page": info["page"],
                            "region": region,
                            "coordinate_system": (
                                "pdf_points_top_left"
                                if file_type == "pdf"
                                else "image_pixels_top_left"
                            ),
                            "heading_path": list(heading),
                        }
            if pieces:
                offset += 2
            segments.append(
                {
                    "index": len(segments),
                    "text": text,
                    "char_start": offset,
                    "char_end": offset + len(text),
                    "locator": locator,
                    "item_type": type_name,
                    "item_ref": str(getattr(item, "self_ref", "") or ""),
                    "heading_path": list(heading),
                }
            )
            pieces.append(text)
            offset += len(text)
        full_text = "\n\n".join(pieces)
        if not full_text.strip() or not segments:
            raise EmptyDocument("No extractable text was found.")
        return full_text, segments, document, anomalies


def _native_segments(text: str, file_type: str) -> list[dict]:
    segments: list[dict] = []
    offset = 0
    for index, block in enumerate(re.split(r"\n\s*\n", text)):
        value = block.strip("\n")
        if not value.strip():
            offset += len(block) + 2
            continue
        start = text.find(value, offset)
        if start < 0:
            start = offset
        line_start = text.count("\n", 0, start) + 1
        line_end = line_start + value.count("\n")
        segments.append(
            {
                "index": index,
                "text": value,
                "char_start": start,
                "char_end": start + len(value),
                "locator": {
                    "file_type": file_type,
                    "line_start": line_start,
                    "line_end": line_end,
                },
                "item_type": "TextItem",
                "item_ref": "",
                "heading_path": [],
            }
        )
        offset = start + len(value)
    return segments


def parse_document(
    path: Path,
    file_type: str,
    settings: Settings,
    *,
    parse_id=None,
    file_id=None,
    on_submit=None,
    on_upload=None,
    on_cleanup=None,
    metrics=None,
) -> dict:
    file_type = "md" if file_type == "markdown" else file_type
    if file_type not in SUPPORTED_TYPES:
        raise ParseError(f"Unsupported file type: {file_type}")
    if not path.is_file():
        raise ParseError("The source file does not exist.")
    if settings.cloud:
        from por.rag.light import parse_light

        return parse_light(
            path,
            file_type,
            settings,
            parse_id=parse_id,
            file_id=file_id,
            on_submit=on_submit,
            on_upload=on_upload,
            on_cleanup=on_cleanup,
            metrics=metrics,
        )
    if file_type in TEXT_TYPES:
        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ParseError("The text file is not valid UTF-8.") from exc
        segments = _native_segments(text, file_type)
        if not text.strip() or not segments:
            raise EmptyDocument("No extractable text was found.")
        return {
            "text": text,
            "segments": segments,
            "docling": None,
            "method": f"native_{file_type}",
            "anomalies": [],
        }
    parser = _parser(settings)
    text, segments, document, anomalies = parser.parse(path, file_type)
    return {
        "text": text,
        "segments": segments,
        "docling": document,
        "method": f"docling_{file_type}",
        "anomalies": anomalies,
    }


_PARSER: DoclingParser | None = None
_PARSER_KEY: tuple | None = None


def _parser(settings: Settings) -> DoclingParser:
    global _PARSER, _PARSER_KEY
    key = (
        settings.rag_docling_artifacts,
        settings.rag_embedding_device,
    )
    if _PARSER is None or _PARSER_KEY != key:
        _PARSER = DoclingParser(settings)
        _PARSER_KEY = key
    return _PARSER
