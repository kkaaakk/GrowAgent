"""Load the frozen knowledge manifest into the configured PostgreSQL and file store."""

import argparse
import json
import sys
from pathlib import Path, PurePosixPath

from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from por.data_platform.documents import DocumentFields, KnowledgeDocuments


def import_document(library: KnowledgeDocuments, source_root: Path, row: dict) -> dict:
    document_id = row["doc_id"]
    if not isinstance(document_id, str):
        raise ValueError("The seed document ID must be a string.")
    name = row["file_path"]
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts or "\\" in name or ":" in name:
        raise ValueError("Invalid source file path in the seed manifest.")
    source = (source_root / relative).resolve()
    if not source.is_relative_to(source_root):
        raise ValueError("Source file is outside the seed knowledge directory.")
    if source.suffix != f".{row['file_type']}":
        raise ValueError("Source file suffix differs from the manifest file type.")
    fields = DocumentFields(
        title=row["title"],
        category=row["category"],
        organization=row["organization"],
        data_origin=row["data_origin"],
        source_url=row.get("source_url"),
        metadata=row,
    )
    with source.open("rb") as stream:
        return library.ingest(
            stream,
            relative.name,
            fields,
            seed_id=document_id,
            expected_sha256=row["sha256"],
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir", type=Path, default=Path(__file__).resolve().parents[1] / "data"
    )
    args = parser.parse_args()
    source_root = (args.data_dir / "knowledge" / "public_opinion").resolve()
    manifest = args.data_dir / "metadata" / "documents.jsonl"
    total = imported = duplicates = failed = 0
    try:
        library = KnowledgeDocuments.from_env()
        if library.storage.root.is_relative_to(source_root):
            raise ValueError(
                "Runtime storage must be outside the seed knowledge directory."
            )
        with manifest.open("rb") as stream:
            library.prepare()
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                total += 1
                label = f"line {number}"
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("Manifest lines must be JSON objects.")
                    label = f"{label} ({row.get('doc_id')}, {row.get('file_path')})"
                    result = import_document(library, source_root, row)
                except (
                    KeyError,
                    OSError,
                    SQLAlchemyError,
                    TypeError,
                    ValueError,
                ) as exc:
                    failed += 1
                    reason = exc.orig if isinstance(exc, DBAPIError) else exc
                    print(f"{label}: {reason}", file=sys.stderr)
                else:
                    if result["duplicate"]:
                        duplicates += 1
                    else:
                        imported += 1
    except (OSError, SQLAlchemyError, ValueError) as exc:
        reason = exc.orig if isinstance(exc, DBAPIError) else exc
        print(f"Import could not run: {reason}", file=sys.stderr)
        return 2
    print(f"total={total} imported={imported} duplicates={duplicates} failed={failed}")
    return int(failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
