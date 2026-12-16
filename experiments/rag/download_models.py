"""Download BGE embedding / reranker snapshots from ModelScope with SHA-256 checks.

Direct huggingface.co downloads are blocked in the development environment;
ModelScope mirrors the same BAAI repositories. Revisions and file hashes are
pinned so the local snapshot is reproducible and verifiable.

Usage:
    python -m experiments.rag.download_models --dest .tmp/rag_models
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

import requests

MODELSCOPE_BASE = "https://modelscope.cn/models"

MODEL_SPECS: dict[str, dict[str, Any]] = {
    "bge-m3": {
        "repo": "BAAI/bge-m3",
        "revision": "e44369c5623cc146f016da906583db4ee0e3488d",
        "files": {
            "config.json": ("26159e7ad065073448460117eb24b7a4572f6f4e78eadff65dc0a11c052449fa", 687),
            "config_sentence_transformers.json": ("1eef72430e7194a1e59680e635aed81ffa083f05668dbc5bb1c56c04c0999c38", 123),
            "configuration.json": ("007c616ed9187f4f3d6096ed2d55cece33c3f48866dbd7bc6afefcb9645a37c1", 77),
            "modules.json": ("84e40c8e006c9b1d6c122e02cba9b02458120b5fb0c87b746c41e0207cf642cf", 349),
            "sentence_bert_config.json": ("eb9b44b13c0f52a3b3685c3b1cbdea1ba8b04bea123b98f61610048940776eb1", 54),
            "sentencepiece.bpe.model": ("cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865", 5069051),
            "tokenizer.json": ("21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08", 17098108),
            "tokenizer_config.json": ("a62b2b6784f990259fddef5f16388693a8043be4f69179e6a5257eeb3f9abac4", 444),
            "special_tokens_map.json": ("8c785abebea9ae3257b61681b4e6fd8365ceafde980c21970d001e834cf10835", 964),
            "pytorch_model.bin": ("b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38", 2271145830),
            "colbert_linear.pt": ("19bfbae397c2b7524158c919d0e9b19393c5639d098f0a66932c91ed8f5f9abb", 2100674),
            "sparse_linear.pt": ("45c93804d2142b8f6d7ec6914ae23a1eee9c6a1d27d83d908a20d2afb3595ad9", 3516),
            "1_Pooling/config.json": ("e54c164a07274f2eb45bb724f54a79d1efcc90c41573887cd9a29aeee0597352", 191),
        },
    },
    "bge-reranker-v2-m3": {
        "repo": "BAAI/bge-reranker-v2-m3",
        "revision": "e099d4b9cdbd291b1569d416f19aaa6523570bc3",
        "files": {
            "config.json": ("13dcd6c31d9fec9d1d8e158702072f62d7fa7d312a64b9fe057bec9a08cfe41a", 795),
            "configuration.json": ("90dccac936e44dcb4567017a5dbb807b583604032fd53bfe2372a15881ed47e1", 77),
            "model.safetensors": ("d9e3e081faff1eefb84019509b2f5558fd74c1a05a2c7db22f74174fcedb5286", 2271071852),
            "sentencepiece.bpe.model": ("cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865", 5069051),
            "special_tokens_map.json": ("8c785abebea9ae3257b61681b4e6fd8365ceafde980c21970d001e834cf10835", 964),
            "tokenizer.json": ("69564b696052886ed0ac63fa393e928384e0f8caada38c1f4864a9bfbf379c15", 17098273),
            "tokenizer_config.json": ("7e4c1cc848840aeccdd763458c18dd525eb0f795c992e00ebe9c28554e7db2d4", 1173),
        },
    },
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def download_file(url: str, target: Path, expected_sha256: str, expected_size: int) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and target.stat().st_size == expected_size:
        actual = sha256_file(target)
        if actual == expected_sha256:
            return "cached"
    temp = target.with_suffix(target.suffix + ".part")
    started = time.time()
    with requests.get(url, stream=True, timeout=(15, 120)) as response:
        response.raise_for_status()
        total = 0
        with temp.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1 << 20):
                if chunk:
                    handle.write(chunk)
                    total += len(chunk)
    elapsed = time.time() - started
    if total != expected_size:
        temp.unlink(missing_ok=True)
        raise RuntimeError(f"size mismatch for {target.name}: {total} != {expected_size}")
    actual = sha256_file(temp)
    if actual != expected_sha256:
        temp.unlink(missing_ok=True)
        raise RuntimeError(f"sha256 mismatch for {target.name}: {actual} != {expected_sha256}")
    temp.replace(target)
    speed = total / elapsed / (1 << 20) if elapsed else 0.0
    print(f"downloaded {target.name} ({total} bytes, {speed:.1f} MiB/s)", flush=True)
    return "downloaded"


def download_model(name: str, dest: Path) -> dict[str, Any]:
    spec = MODEL_SPECS[name]
    repo = spec["repo"]
    revision = spec["revision"]
    model_dir = dest / name
    statuses: dict[str, str] = {}
    for relative_path, (expected_sha256, expected_size) in spec["files"].items():
        url = f"{MODELSCOPE_BASE}/{repo}/resolve/{revision}/{relative_path}"
        statuses[relative_path] = download_file(
            url,
            model_dir / relative_path,
            expected_sha256,
            expected_size,
        )
    return {
        "model_name": repo,
        "source": "modelscope",
        "revision": revision,
        "local_path": model_dir.as_posix(),
        "files": statuses,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dest",
        default=".tmp/rag_models",
        help="destination directory (relative to repository root by default)",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        default=["bge-m3", "bge-reranker-v2-m3"],
        choices=sorted(MODEL_SPECS),
    )
    args = parser.parse_args(argv)
    dest = Path(args.dest)
    if not dest.is_absolute():
        dest = Path(__file__).resolve().parents[2] / dest
    records = [download_model(name, dest) for name in args.models]
    print(json.dumps(records, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
