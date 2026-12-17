"""Build helpers for frozen Phase 04 evaluation datasets."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.evaluation import common  # noqa: E402


def freeze(
    directory: Path,
    *,
    name: str,
    version: str,
    description: str,
    records: str = "tasks.jsonl",
    extra: dict | None = None,
) -> dict:
    directory = Path(directory)
    manifest = {
        "name": name,
        "version": version,
        "description": description,
        "frozen": True,
        "records": records,
        "created_at": common.now(),
        **(extra or {}),
    }
    common.write_json(directory / "manifest.json", manifest)
    snapshot = common.dataset_fingerprint(directory, skip=("manifest.json",))
    manifest["fingerprint"] = snapshot["fingerprint"]
    manifest["files"] = snapshot["files"]
    manifest["file_count"] = snapshot["file_count"]
    common.write_json(directory / "manifest.json", manifest)
    return manifest
