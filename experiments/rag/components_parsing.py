"""Docling-based document parsing for the Phase 04.2.2 component chain.

Markdown, PDF and PNG assets are converted with Docling (layout + table
structure + RapidOCR).  JSON and TXT keep the native deterministic parsing
from the Phase 04.2.1 baseline.

Each parsed document is normalised to the baseline evaluation schema: a text
plus segments with ``char_start``/``char_end`` and source locators
(Markdown heading path, PDF page + top-left point bbox, PNG page + pixel
bbox, JSON Pointer, TXT line range).
"""

from __future__ import annotations

import importlib.metadata
import time
from pathlib import Path
from typing import Any

from experiments.rag import parsing as native_parsing

PARSER_SCHEMA_VERSION = 2
DOCLING_FORMATS = {"md", "pdf", "png"}

_CONTENT_LAYER_TYPES = (
    "TitleItem",
    "SectionHeaderItem",
    "TextItem",
    "ListItem",
    "CodeItem",
    "FormulaItem",
    "TableItem",
)


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def docling_versions() -> dict[str, str | None]:
    return {
        name: _package_version(name)
        for name in (
            "docling",
            "docling-slim",
            "docling-core",
            "docling-ibm-models",
            "docling-parse",
            "rapidocr",
            "onnxruntime",
            "pymupdf",
            "pillow",
        )
    }


def _all_content_layers() -> set[Any]:
    from docling_core.types.doc.common.content_layer import ContentLayer

    return set(ContentLayer)


def _top_left_region(prov: Any, doc: Any) -> tuple[list[float] | None, dict[str, Any]]:
    """Convert a Docling provenance bbox into a top-left region."""
    bbox = getattr(prov, "bbox", None)
    page_no = int(getattr(prov, "page_no", 0))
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
    if converted:
        top_y0 = height - y1
        top_y1 = height - y0
    else:
        top_y0 = y0
        top_y1 = y1
    region = [
        round(x0, 2),
        round(top_y0, 2),
        round(x1, 2),
        round(top_y1, 2),
    ]
    info = {
        "page": page_no,
        "page_width": width,
        "page_height": height,
        "coord_origin": origin,
        "converted_from_bottomleft": converted,
    }
    return region, info


def _table_cells_text(item: Any) -> str:
    """Serialize table cells row-wise without Markdown pipes.

    Keeping cell values separated only by spaces/newlines preserves the
    original text used by the frozen evidence-matching rules (which fold
    whitespace but do not drop ``|`` separators).
    """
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


def _item_text(item: Any, doc: Any) -> str:
    type_name = type(item).__name__
    if type_name == "TableItem":
        text = _table_cells_text(item)
        if text:
            return text
        try:
            return str(item.export_to_markdown(doc))
        except Exception:
            return str(getattr(item, "text", "") or "")
    if type_name == "PictureItem":
        return ""
    return str(getattr(item, "text", "") or "")


class DoclingParser:
    """Thin configured wrapper around Docling DocumentConverter."""

    def __init__(self, config: dict[str, Any]) -> None:
        from docling.datamodel.accelerator_options import AcceleratorOptions
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import (
            PdfPipelineOptions,
            RapidOcrOptions,
        )
        from docling.document_converter import (
            DocumentConverter,
            ImageFormatOption,
            MarkdownFormatOption,
            PdfFormatOption,
        )

        docling_cfg = config.get("parsing", {}).get("docling", {})
        artifacts = docling_cfg.get("artifacts_path")
        artifacts_path: Path | None = None
        if artifacts:
            artifacts_path = native_parsing.resolve_repo_path(artifacts)
            if not artifacts_path.is_dir():
                raise FileNotFoundError(
                    f"Docling artifacts directory not found: {artifacts_path}"
                )
        ocr_cfg = docling_cfg.get("ocr", {}) if "ocr" in docling_cfg else {}
        languages = ocr_cfg.get("languages") or docling_cfg.get("ocr_languages") or ["ch"]
        pipeline_options = PdfPipelineOptions(
            artifacts_path=artifacts_path,
            do_ocr=bool(docling_cfg.get("do_ocr", True)),
            do_table_structure=bool(docling_cfg.get("do_table_structure", True)),
            generate_page_images=False,
            generate_picture_images=False,
        )
        pipeline_options.ocr_options = RapidOcrOptions(
            lang=list(languages),
            backend=str(ocr_cfg.get("backend", docling_cfg.get("ocr_backend", "onnxruntime"))),
            model_size=str(
                ocr_cfg.get("model_size", docling_cfg.get("rapidocr_model_size", "small"))
            ),
        )
        pipeline_options.accelerator_options = AcceleratorOptions(
            device=str(docling_cfg.get("device", "cpu")),
            num_threads=int(docling_cfg.get("num_threads", 8)),
        )
        self.artifacts_path = artifacts_path
        self.languages = list(languages)
        self.converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
                InputFormat.IMAGE: ImageFormatOption(pipeline_options=pipeline_options),
                InputFormat.MD: MarkdownFormatOption(),
            }
        )

    def convert(self, path: Path) -> Any:
        result = self.converter.convert(path)
        return result.document


def _docling_segments(
    document: Any,
    file_type: str,
    anomalies: list[dict[str, str]],
    doc_id: str,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Walk Docling items in reading order and build located segments."""
    title_text: str | None = None
    sections: list[tuple[int, str]] = []
    current_heading_path: list[str] = []
    segments: list[dict[str, Any]] = []
    item_meta: dict[str, Any] = {
        "pages": 0,
        "items_total": 0,
        "text_items": 0,
        "table_items": 0,
        "picture_items": 0,
        "heading_items": 0,
        "furniture_items": 0,
        "missing_provenance": 0,
        "multiple_provenance": 0,
        "empty_items": 0,
        "regions_converted": 0,
    }
    try:
        item_meta["pages"] = len(document.pages)
    except Exception:
        pass

    layers = _all_content_layers()
    try:
        iterator = list(
            document.iterate_items(
                with_groups=False,
                traverse_pictures=True,
                included_content_layers=layers,
            )
        )
    except Exception as exc:
        anomalies.append(
            {"kind": "docling_iterate_failed", "detail": f"{type(exc).__name__}: {exc}"}
        )
        iterator = []

    for item, _level in iterator:
        item_meta["items_total"] += 1
        type_name = type(item).__name__
        content_layer = str(getattr(item, "content_layer", "") or "").lower()
        if "furniture" in content_layer:
            item_meta["furniture_items"] += 1
        if type_name == "PictureItem":
            item_meta["picture_items"] += 1
            continue
        if type_name == "TableItem":
            item_meta["table_items"] += 1
        elif type_name in {"TitleItem", "SectionHeaderItem"}:
            item_meta["heading_items"] += 1
        elif type_name == "TextItem":
            item_meta["text_items"] += 1

        if type_name == "TitleItem":
            title = str(getattr(item, "text", "") or "").strip()
            if title:
                title_text = title
                sections = []
                current_heading_path = [title]
            else:
                item_meta["empty_items"] += 1
                continue
        elif type_name == "SectionHeaderItem":
            header = str(getattr(item, "text", "") or "").strip()
            if header:
                header_level = int(getattr(item, "level", 1) or 1)
                while sections and sections[-1][0] >= header_level:
                    sections.pop()
                sections.append((header_level, header))
                current_heading_path = ([title_text] if title_text else []) + [
                    text for _, text in sections
                ]
            else:
                item_meta["empty_items"] += 1
                continue
        elif type_name not in _CONTENT_LAYER_TYPES:
            # Groups, forms, inline nodes etc. are not emitted as text segments.
            item_meta["empty_items"] += 1
            continue

        text = _item_text(item, document)
        if not text.strip():
            item_meta["empty_items"] += 1
            continue

        provs = list(getattr(item, "prov", []) or [])
        if not provs:
            if file_type == "md":
                locator = {
                    "file_type": "md",
                    "heading_path": list(current_heading_path),
                }
            else:
                if file_type in {"pdf", "png"}:
                    item_meta["missing_provenance"] += 1
                    anomalies.append(
                        {
                            "kind": "missing_provenance",
                            "detail": f"{type_name} has no page/bbox provenance",
                        }
                    )
                locator = {"file_type": file_type}
        else:
            prov = provs[0]
            if len(provs) > 1:
                item_meta["multiple_provenance"] += 1
                anomalies.append(
                    {
                        "kind": "multiple_provenance",
                        "detail": f"{type_name} has {len(provs)} provenance entries; kept first",
                    }
                )
            if file_type == "md":
                locator = {
                    "file_type": "md",
                    "heading_path": list(current_heading_path),
                }
            else:
                region, region_info = _top_left_region(prov, document)
                if region_info.get("converted_from_bottomleft"):
                    item_meta["regions_converted"] += 1
                if region is None:
                    item_meta["missing_provenance"] += 1
                    anomalies.append(
                        {
                            "kind": "missing_provenance",
                            "detail": f"{type_name} provenance has no usable bbox",
                        }
                    )
                    locator = {"file_type": file_type, "page": region_info.get("page")}
                elif file_type == "pdf":
                    locator = {
                        "file_type": "pdf",
                        "page": region_info["page"],
                        "region": region,
                        "coordinate_system": "pdf_points_top_left",
                    }
                else:
                    locator = {
                        "file_type": "png",
                        "page": region_info["page"],
                        "region": region,
                        "coordinate_system": "image_pixels_top_left",
                    }
        segments.append(
            {
                "text": text,
                "locator": locator,
                "item_type": type_name,
                "item_ref": str(getattr(item, "self_ref", "") or ""),
                "heading_path": list(current_heading_path),
                "extra": (
                    {
                        "pages": [locator.get("page")],
                        "region": locator.get("region"),
                    }
                    if "page" in locator
                    else {}
                ),
            }
        )

    pieces: list[str] = []
    offset = 0
    numbered: list[dict[str, Any]] = []
    for index, segment in enumerate(segments):
        if pieces:
            offset += 2  # "\n\n" delimiter
        text = segment["text"]
        numbered.append(
            {
                "index": index,
                "text": text,
                "char_start": offset,
                "char_end": offset + len(text),
                "locator": segment["locator"],
                "item_type": segment["item_type"],
                "item_ref": segment["item_ref"],
                "heading_path": segment["heading_path"],
            }
        )
        pieces.append(text)
        offset += len(text)
    return "\n\n".join(pieces), numbered, item_meta


def parse_document_docling(
    meta: dict[str, Any],
    config: dict[str, Any],
    parser: DoclingParser,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Parse one Docling-format document; returns (record, docling_dict)."""
    knowledge_dir = native_parsing.resolve_repo_path(config["data"]["knowledge_dir"])
    path = knowledge_dir / meta["file_path"]
    file_type = str(meta["file_type"]).lower()
    started = time.perf_counter()
    status = "ok"
    error: str | None = None
    full_text = ""
    segments: list[dict[str, Any]] = []
    parse_method = f"docling_{file_type}"
    anomalies: list[dict[str, str]] = []
    docling_dict: dict[str, Any] | None = None
    item_meta: dict[str, Any] = {}
    try:
        if not path.is_file():
            raise FileNotFoundError(f"missing source file: {meta['file_path']}")
        document = parser.convert(path)
        try:
            docling_dict = document.export_to_dict()
        except Exception as exc:
            anomalies.append(
                {
                    "kind": "docling_serialize_failed",
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
        full_text, segments, item_meta = _docling_segments(
            document,
            file_type,
            anomalies,
            meta["doc_id"],
        )
        if not full_text.strip() or not segments:
            status = "empty"
            error = "no extractable text"
            full_text = ""
            segments = []
    except Exception as exc:  # recorded per document, never silently skipped
        status = "failed"
        error = f"{type(exc).__name__}: {exc}"
        full_text = ""
        segments = []
        parse_method = f"docling_{file_type}_failed"

    elapsed_ms = (time.perf_counter() - started) * 1000
    numbered = [{"index": index, **segment} for index, segment in enumerate(segments)]
    record: dict[str, Any] = {
        "doc_id": meta["doc_id"],
        "status": status,
        "error": error,
        "file_type": meta["file_type"],
        "parse_method": parse_method,
        "elapsed_ms": round(elapsed_ms, 3),
        "text": full_text,
        "text_chars": len(full_text),
        "locator": {
            "file_path": meta["file_path"],
            "file_type": meta["file_type"],
        },
        "segments": numbered,
        "metadata": meta,
        "engine": "docling",
        "parse_meta": item_meta,
        "anomalies": anomalies,
    }
    return record, docling_dict


def parse_document_native(
    meta: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    """Parse JSON/TXT with the existing native baseline parser."""
    record = native_parsing.parse_document(meta, config)
    record["engine"] = "native"
    record["parse_meta"] = {"engine": "native", "file_type": record["file_type"]}
    record["anomalies"] = []
    return record


def parse_all_documents(
    config: dict[str, Any],
    metadata_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Parse all metadata documents with Docling or native JSON/TXT."""
    parser = DoclingParser(config)
    records: list[dict[str, Any]] = []
    docling_docs: list[dict[str, Any]] = []
    for meta in metadata_rows:
        file_type = str(meta["file_type"]).lower()
        if file_type in DOCLING_FORMATS:
            record, docling_dict = parse_document_docling(meta, config, parser)
            if docling_dict is not None:
                docling_docs.append(
                    {"doc_id": meta["doc_id"], "document": docling_dict}
                )
        else:
            record = parse_document_native(meta, config)
        records.append(record)
    return records, docling_docs, summarize_parsing(records)


def _aggregate_parse_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    from collections import Counter

    total = len(records)
    status_counts = Counter(record["status"] for record in records)
    elapsed = [float(record["elapsed_ms"]) for record in records]
    methods = Counter(record["parse_method"] for record in records if record["parse_method"])
    engines = Counter(record.get("engine", "native") for record in records)
    return {
        "total": total,
        "ok": status_counts.get("ok", 0),
        "empty": status_counts.get("empty", 0),
        "failed": status_counts.get("failed", 0),
        "text_chars_total": sum(int(record["text_chars"]) for record in records),
        "segments_total": sum(len(record["segments"]) for record in records),
        "elapsed_ms_total": round(sum(elapsed), 3),
        "elapsed_ms_mean": round(sum(elapsed) / total, 3) if total else 0.0,
        "elapsed_ms_max": round(max(elapsed), 3) if elapsed else 0.0,
        "methods": dict(sorted(methods.items())),
        "engines": dict(sorted(engines.items())),
    }


def summarize_parsing(records: list[dict[str, Any]]) -> dict[str, Any]:
    from collections import Counter

    by_file_type: dict[str, dict[str, Any]] = {}
    for file_type in sorted({str(record["file_type"]) for record in records}):
        subset = [record for record in records if record["file_type"] == file_type]
        by_file_type[file_type] = _aggregate_parse_stats(subset)
    anomaly_counts: Counter[str] = Counter()
    anomalies: list[dict[str, Any]] = []
    for record in records:
        for anomaly in record.get("anomalies", []):
            anomaly_counts[anomaly["kind"]] += 1
            anomalies.append({"doc_id": record["doc_id"], **anomaly})
    return {
        "overall": _aggregate_parse_stats(records),
        "by_file_type": by_file_type,
        "failures": [
            {
                "doc_id": record["doc_id"],
                "file_type": record["file_type"],
                "error": record["error"],
            }
            for record in records
            if record["status"] == "failed"
        ],
        "empty_documents": [
            {"doc_id": record["doc_id"], "file_type": record["file_type"]}
            for record in records
            if record["status"] == "empty"
        ],
        "anomalies": anomalies,
        "anomaly_counts": dict(sorted(anomaly_counts.items())),
    }
