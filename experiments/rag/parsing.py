"""Basic document parsing for the Phase 04.2.1 RAG baseline.

Five fixed formats are supported with plain, deterministic rules:

- Markdown: raw text split into heading sections; heading path + char offsets.
- TXT: raw text with 1-based line positions.
- JSON: scalar leaves flattened to ``<json-pointer> | <field>: <value>`` lines.
- PDF: PyMuPDF text per page; pages without a text layer fall back to OCR.
- PNG: Tesseract OCR lines with pixel bounding boxes.

Parsing failures and empty documents are recorded explicitly; nothing is
silently dropped.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Any

import pymupdf
import pytesseract
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
PARSE_SCHEMA_VERSION = 1

_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def resolve_repo_path(value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else REPO_ROOT / path


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_metadata(config: dict[str, Any]) -> list[dict[str, Any]]:
    metadata_path = resolve_repo_path(config["data"]["metadata_path"])
    rows = read_jsonl(metadata_path)
    ids = [row["doc_id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate doc_id in metadata")
    return rows


def _count_lines(text: str) -> int:
    return len(text.splitlines()) if text.strip() else 0


def _parse_markdown(raw: str) -> tuple[str, list[dict[str, Any]]]:
    lines = raw.splitlines(keepends=True)
    starts: list[int] = []
    offset = 0
    for line in lines:
        starts.append(offset)
        offset += len(line)

    headings: list[tuple[int, int, str]] = []
    in_fence = False
    fence_char = ""
    for line_index, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        fence_match = _FENCE_RE.match(stripped)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
            elif marker[0] == fence_char:
                in_fence = False
            continue
        if in_fence:
            continue
        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            headings.append(
                (line_index, len(heading_match.group(1)), heading_match.group(2).strip())
            )

    if not headings:
        if not raw:
            return raw, []
        return raw, [
            {
                "text": raw,
                "char_start": 0,
                "char_end": len(raw),
                "locator": {"file_type": "md", "heading_path": []},
            }
        ]

    segments: list[dict[str, Any]] = []
    first_heading_start = starts[headings[0][0]]
    if first_heading_start > 0:
        prefix = raw[:first_heading_start]
        if prefix:
            segments.append(
                {
                    "text": prefix,
                    "char_start": 0,
                    "char_end": first_heading_start,
                    "locator": {"file_type": "md", "heading_path": []},
                }
            )

    stack: list[tuple[int, str]] = []
    for index, (line_index, level, title) in enumerate(headings):
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        heading_path = [item[1] for item in stack]
        start = starts[line_index]
        end = (
            starts[headings[index + 1][0]]
            if index + 1 < len(headings)
            else len(raw)
        )
        text = raw[start:end]
        if text:
            segments.append(
                {
                    "text": text,
                    "char_start": start,
                    "char_end": end,
                    "locator": {"file_type": "md", "heading_path": heading_path},
                }
            )
    return raw, segments


def _parse_txt(raw: str) -> tuple[str, list[dict[str, Any]]]:
    if not raw.strip():
        return raw, []
    return raw, [
        {
            "text": raw,
            "char_start": 0,
            "char_end": len(raw),
            "locator": {
                "file_type": "txt",
                "line_start": 1,
                "line_end": _count_lines(raw),
            },
        }
    ]


def _escape_pointer_token(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _flatten_json_leaves(
    value: Any,
    pointer: str = "",
    field_name: str | None = None,
) -> list[tuple[str, str, str]]:
    """Return ``(json_pointer, field_name, value_text)`` for every scalar leaf."""
    if isinstance(value, dict):
        if not value:
            return [(pointer, field_name or "$", "{}")]
        leaves: list[tuple[str, str, str]] = []
        for key, child in value.items():
            child_pointer = f"{pointer}/{_escape_pointer_token(str(key))}"
            leaves.extend(_flatten_json_leaves(child, child_pointer, str(key)))
        return leaves
    if isinstance(value, list):
        if not value:
            return [(pointer, field_name or "$", "[]")]
        leaves = []
        for index, child in enumerate(value):
            child_pointer = f"{pointer}/{index}"
            leaves.extend(_flatten_json_leaves(child, child_pointer, f"[{index}]"))
        return leaves
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False)
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return [(pointer, field_name or "$", text)]


def _parse_json(raw: str) -> tuple[str, list[dict[str, Any]]]:
    data = json.loads(raw)
    leaves = _flatten_json_leaves(data)
    if not leaves:
        return raw, []
    segments: list[dict[str, Any]] = []
    offset = 0
    pieces: list[str] = []
    for pointer, field_name, value_text in leaves:
        line = f"{pointer or '/'} | {field_name}: {value_text}"
        if pieces:
            offset += 1
        segments.append(
            {
                "text": line,
                "char_start": offset,
                "char_end": offset + len(line),
                "locator": {
                    "file_type": "json",
                    "json_pointer": pointer,
                    "field_name": field_name,
                },
            }
        )
        pieces.append(line)
        offset += len(line)
    return "\n".join(pieces), segments


def tesseract_executable(ocr_cfg: dict[str, Any] | None = None) -> str:
    ocr_cfg = ocr_cfg or {}
    configured = ocr_cfg.get("tesseract_cmd") or os.environ.get("TESSERACT_CMD")
    if configured:
        return str(configured)
    found = shutil.which("tesseract")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
        Path(r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return "tesseract"


def tesseract_environment(ocr_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    executable = tesseract_executable(ocr_cfg)
    info: dict[str, Any] = {
        "executable": executable,
        "version": None,
        "languages": [],
        "tessdata_prefix": os.environ.get("TESSDATA_PREFIX")
        or (ocr_cfg or {}).get("tessdata_dir"),
    }
    try:
        version_result = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        first_line = (version_result.stdout or version_result.stderr).splitlines()
        info["version"] = first_line[0].strip() if first_line else None
        langs_result = subprocess.run(
            [executable, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        lang_lines = (langs_result.stdout or "").splitlines()
        info["languages"] = sorted(
            line.strip()
            for line in lang_lines
            if line.strip() and not line.strip().lower().startswith("list of")
        )
    except Exception as exc:  # recorded in manifest; OCR docs will fail explicitly
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def _ocr_config(ocr_cfg: dict[str, Any]) -> tuple[str, str]:
    pytesseract.pytesseract.tesseract_cmd = tesseract_executable(ocr_cfg)
    tessdata_dir = ocr_cfg.get("tessdata_dir")
    config_parts: list[str] = []
    if tessdata_dir:
        config_parts.append(f'--tessdata-dir "{resolve_repo_path(tessdata_dir).as_posix()}"')
    return str(ocr_cfg.get("languages", "eng+chi_sim")), " ".join(config_parts)


def _ocr_lines(image: Image.Image, ocr_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    languages, config = _ocr_config(ocr_cfg)
    data = pytesseract.image_to_data(
        image,
        lang=languages,
        config=config,
        output_type=pytesseract.Output.DICT,
    )
    grouped: dict[tuple[int, int, int], dict[str, Any]] = {}
    for index, raw_text in enumerate(data["text"]):
        word = str(raw_text).strip()
        if not word:
            continue
        key = (
            int(data["block_num"][index]),
            int(data["par_num"][index]),
            int(data["line_num"][index]),
        )
        left = int(data["left"][index])
        top = int(data["top"][index])
        right = left + int(data["width"][index])
        bottom = top + int(data["height"][index])
        entry = grouped.get(key)
        if entry is None:
            grouped[key] = {"words": [word], "region": [left, top, right, bottom]}
        else:
            entry["words"].append(word)
            region = entry["region"]
            region[0] = min(region[0], left)
            region[1] = min(region[1], top)
            region[2] = max(region[2], right)
            region[3] = max(region[3], bottom)
    return [
        {"text": " ".join(entry["words"]), "region": entry["region"]}
        for entry in grouped.values()
    ]


def _assemble_joined_segments(
    items: list[tuple[str, dict[str, Any]]],
) -> tuple[str, list[dict[str, Any]]]:
    segments: list[dict[str, Any]] = []
    pieces: list[str] = []
    offset = 0
    for text, locator in items:
        if pieces:
            offset += 1
        segments.append(
            {
                "text": text,
                "char_start": offset,
                "char_end": offset + len(text),
                "locator": locator,
            }
        )
        pieces.append(text)
        offset += len(text)
    return "\n".join(pieces), segments


def _parse_pdf(
    path: Path,
    parse_cfg: dict[str, Any],
) -> tuple[str, list[dict[str, Any]], str, list[int]]:
    ocr_cfg = parse_cfg.get("ocr", {})
    zoom = float(ocr_cfg.get("pdf_zoom", 2.0))
    min_chars = int(parse_cfg.get("pdf_ocr_when_text_chars_lte", 0))
    items: list[tuple[str, dict[str, Any]]] = []
    methods: set[str] = set()
    ocr_pages: list[int] = []
    with pymupdf.open(path) as document:
        for page_index in range(document.page_count):
            page = document.load_page(page_index)
            page_number = page_index + 1
            text = page.get_text("text").strip()
            if len(text) > min_chars:
                items.append(
                    (
                        text,
                        {
                            "file_type": "pdf",
                            "page": page_number,
                            "extraction": "text",
                        },
                    )
                )
                methods.add("text")
                continue
            pixmap = page.get_pixmap(
                matrix=pymupdf.Matrix(zoom, zoom),
                alpha=False,
            )
            image = Image.frombytes(
                "RGB",
                (pixmap.width, pixmap.height),
                pixmap.samples,
            )
            lines = _ocr_lines(image, ocr_cfg)
            if not lines:
                continue
            ocr_pages.append(page_number)
            methods.add("ocr")
            for line in lines:
                region = [round(value / zoom, 2) for value in line["region"]]
                items.append(
                    (
                        line["text"],
                        {
                            "file_type": "pdf",
                            "page": page_number,
                            "extraction": "ocr",
                            "region": region,
                            "coordinate_system": "pdf_points_top_left",
                        },
                    )
                )
    full_text, segments = _assemble_joined_segments(items)
    method = (
        "pdf_text+ocr"
        if {"text", "ocr"} <= methods
        else "pdf_ocr"
        if "ocr" in methods
        else "pdf_text"
    )
    return full_text, segments, method, ocr_pages


def _parse_png(
    path: Path,
    parse_cfg: dict[str, Any],
) -> tuple[str, list[dict[str, Any]], str]:
    ocr_cfg = parse_cfg.get("ocr", {})
    with Image.open(path) as image:
        rgb = image.convert("RGB")
        width, height = rgb.size
        lines = _ocr_lines(rgb, ocr_cfg)
    items = [
        (
            line["text"],
            {
                "file_type": "png",
                "page": 1,
                "region": line["region"],
                "coordinate_system": "image_pixels_top_left",
                "image_width": width,
                "image_height": height,
            },
        )
        for line in lines
    ]
    full_text, segments = _assemble_joined_segments(items)
    return full_text, segments, "png_ocr"


def parse_document(meta: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Parse one original document and return a uniform record (never raises)."""
    parse_cfg = config.get("parsing", {})
    knowledge_dir = resolve_repo_path(config["data"]["knowledge_dir"])
    path = knowledge_dir / meta["file_path"]
    started = time.perf_counter()

    status = "ok"
    error: str | None = None
    full_text = ""
    segments: list[dict[str, Any]] = []
    method = ""
    ocr_pages: list[int] = []

    try:
        if not path.is_file():
            raise FileNotFoundError(f"missing source file: {meta['file_path']}")
        file_type = str(meta["file_type"]).lower()
        if file_type == "md":
            raw = path.read_text(encoding="utf-8")
            full_text, segments = _parse_markdown(raw)
            method = "markdown_sections"
        elif file_type == "txt":
            raw = path.read_text(encoding="utf-8")
            full_text, segments = _parse_txt(raw)
            method = "txt_lines"
        elif file_type == "json":
            raw = path.read_text(encoding="utf-8")
            full_text, segments = _parse_json(raw)
            method = "json_pointer_lines"
        elif file_type == "pdf":
            full_text, segments, method, ocr_pages = _parse_pdf(path, parse_cfg)
        elif file_type == "png":
            full_text, segments, method = _parse_png(path, parse_cfg)
        else:
            raise ValueError(f"unsupported file type: {file_type}")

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
        method = ""

    elapsed_ms = (time.perf_counter() - started) * 1000
    numbered_segments = [
        {"index": index, **segment} for index, segment in enumerate(segments)
    ]
    record: dict[str, Any] = {
        "doc_id": meta["doc_id"],
        "status": status,
        "error": error,
        "file_type": meta["file_type"],
        "parse_method": method,
        "elapsed_ms": round(elapsed_ms, 3),
        "text": full_text,
        "text_chars": len(full_text),
        "locator": {
            "file_path": meta["file_path"],
            "file_type": meta["file_type"],
        },
        "segments": numbered_segments,
        "metadata": meta,
    }
    if ocr_pages:
        record["ocr_pages"] = ocr_pages
    return record


def _aggregate_parse_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    status_counts = Counter(record["status"] for record in records)
    elapsed = [float(record["elapsed_ms"]) for record in records]
    methods = Counter(record["parse_method"] for record in records if record["parse_method"])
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
    }


def summarize_parsing(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_file_type: dict[str, dict[str, Any]] = {}
    for file_type in sorted({str(record["file_type"]) for record in records}):
        subset = [record for record in records if record["file_type"] == file_type]
        by_file_type[file_type] = _aggregate_parse_stats(subset)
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
    }


def parse_all_documents(
    config: dict[str, Any],
    metadata_rows: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if metadata_rows is None:
        metadata_rows = load_metadata(config)
    records = [parse_document(meta, config) for meta in metadata_rows]
    return records, summarize_parsing(records)
