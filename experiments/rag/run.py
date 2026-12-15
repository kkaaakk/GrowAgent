"""Unified experiment entry point for the Phase 04.2.1 RAG baseline."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import platform
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from experiments.rag.evaluation import (
    evaluate_questions,
    load_dev_questions,
    render_report,
)
from experiments.rag.indexing import (
    CHUNKER_VERSION,
    TokenLimitExceeded,
    chunk_documents,
    embed_chunks,
    load_chunks,
    load_embedding_model,
    load_embeddings,
    load_tokenizer_and_model_info,
    resolve_model_snapshot,
    save_embeddings,
    summarize_chunks,
    write_jsonl,
)
from experiments.rag.parsing import (
    PARSE_SCHEMA_VERSION,
    load_metadata,
    parse_all_documents,
    read_jsonl,
    resolve_repo_path,
    summarize_parsing,
    tesseract_environment,
)
from experiments.rag.retrieval import DenseRetriever


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    config_path = Path(path) if path else Path(__file__).with_name("config.yaml")
    if not config_path.is_absolute():
        config_path = Path.cwd() / config_path
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("config.yaml must define a mapping")
    return config


def canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _git_info() -> dict[str, Any]:
    def run(*args: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=resolve_repo_path("."),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except Exception:
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    commit = run("rev-parse", "HEAD")
    branch = run("branch", "--show-current")
    status = run("status", "--porcelain")
    return {
        "commit": commit,
        "branch": branch,
        "dirty": bool(status),
        "status_short": status.splitlines() if status else [],
    }


def environment_info(config: dict[str, Any]) -> dict[str, Any]:
    packages = {
        name: _package_version(name)
        for name in (
            "numpy",
            "pillow",
            "pymupdf",
            "pytesseract",
            "PyYAML",
            "sentence-transformers",
            "torch",
            "transformers",
            "tokenizers",
            "pytest",
        )
    }
    return {
        "python": sys.version.split()[0],
        "python_full": sys.version,
        "platform": platform.platform(),
        "packages": packages,
        "tesseract": tesseract_environment(config.get("parsing", {}).get("ocr", {})),
    }


def compute_data_info(
    config: dict[str, Any],
    metadata_rows: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    knowledge_dir = resolve_repo_path(config["data"]["knowledge_dir"])
    metadata_path = resolve_repo_path(config["data"]["metadata_path"])
    dev_path = resolve_repo_path(config["data"]["dev_benchmark_path"])
    entries: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []
    for meta in metadata_rows:
        source = knowledge_dir / meta["file_path"]
        actual: str | None = None
        error: str | None = None
        if source.is_file():
            actual = file_sha256(source)
            if actual != meta.get("sha256"):
                mismatches.append(
                    {
                        "doc_id": meta["doc_id"],
                        "expected": meta.get("sha256"),
                        "actual": actual,
                    }
                )
        else:
            error = "missing source file"
            mismatches.append(
                {
                    "doc_id": meta["doc_id"],
                    "expected": meta.get("sha256"),
                    "actual": None,
                    "error": error,
                }
            )
        entries.append(
            {
                "doc_id": meta["doc_id"],
                "file_path": meta["file_path"],
                "file_type": meta["file_type"],
                "sha256": actual or meta.get("sha256"),
                "metadata_sha256": meta.get("sha256"),
                "error": error,
            }
        )
    metadata_sha = file_sha256(metadata_path)
    dev_sha = file_sha256(dev_path)
    knowledge_digest = canonical_sha256(
        sorted(
            [entry["doc_id"], entry["file_path"], entry["file_type"], entry["sha256"]]
            for entry in entries
        )
    )
    dataset_fingerprint = canonical_sha256(
        {
            "metadata_sha256": metadata_sha,
            "dev_benchmark_sha256": dev_sha,
            "knowledge_files_digest": knowledge_digest,
        }
    )
    info = {
        "documents": len(entries),
        "knowledge_dir": config["data"]["knowledge_dir"],
        "metadata_path": config["data"]["metadata_path"],
        "dev_benchmark_path": config["data"]["dev_benchmark_path"],
        "metadata_sha256": metadata_sha,
        "dev_benchmark_sha256": dev_sha,
        "knowledge_files_digest": knowledge_digest,
        "dataset_fingerprint": dataset_fingerprint,
        "sha256_verified": len(entries) - len(mismatches),
        "sha256_mismatches": len(mismatches),
        "mismatch_details": mismatches,
    }
    return info, entries


def resolve_model_identity(config: dict[str, Any]) -> dict[str, Any]:
    model_name = str(config["embedding"]["model_name"])
    try:
        snapshot, source = resolve_model_snapshot(model_name)
    except Exception as exc:
        return {
            "model_name": model_name,
            "revision": "unresolved",
            "snapshot_path": None,
            "snapshot_source": "unresolved",
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "model_name": model_name,
        "revision": Path(snapshot).name,
        "snapshot_path": Path(snapshot).as_posix(),
        "snapshot_source": source,
    }


def compute_parse_fingerprint(
    config: dict[str, Any],
    doc_entries: list[dict[str, Any]],
) -> str:
    parsing_cfg = config.get("parsing", {})
    ocr_cfg = parsing_cfg.get("ocr", {})
    return canonical_sha256(
        {
            "parser_schema_version": parsing_cfg.get("schema_version", PARSE_SCHEMA_VERSION),
            "code_parse_schema_version": PARSE_SCHEMA_VERSION,
            "pdf_ocr_when_text_chars_lte": parsing_cfg.get(
                "pdf_ocr_when_text_chars_lte", 0
            ),
            "ocr_languages": ocr_cfg.get("languages"),
            "pdf_zoom": ocr_cfg.get("pdf_zoom"),
            "documents": sorted(
                [
                    entry["doc_id"],
                    entry["file_path"],
                    entry["file_type"],
                    entry["sha256"],
                ]
                for entry in doc_entries
            ),
        }
    )


def compute_chunk_fingerprint(
    config: dict[str, Any],
    parse_fingerprint: str,
    model_identity: dict[str, Any],
) -> str:
    chunk_cfg = config["chunking"]
    return canonical_sha256(
        {
            "chunker_version": chunk_cfg.get("version", CHUNKER_VERSION),
            "code_chunker_version": CHUNKER_VERSION,
            "parse_fingerprint": parse_fingerprint,
            "chunk_size": int(chunk_cfg["chunk_size"]),
            "chunk_overlap": int(chunk_cfg["chunk_overlap"]),
            "tokenizer_model": model_identity["model_name"],
            "model_revision": model_identity["revision"],
        }
    )


def compute_embedding_fingerprint(
    config: dict[str, Any],
    chunk_fingerprint: str,
    model_identity: dict[str, Any],
) -> str:
    embedding_cfg = config["embedding"]
    return canonical_sha256(
        {
            "chunk_fingerprint": chunk_fingerprint,
            "model_name": model_identity["model_name"],
            "model_revision": model_identity["revision"],
            "normalize": bool(embedding_cfg.get("normalize", True)),
            "sentence_transformers_version": _package_version(
                "sentence-transformers"
            ),
            "transformers_version": _package_version("transformers"),
            "torch_version": _package_version("torch"),
        }
    )


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp.replace(path)


def _read_previous_manifest(output_dir: Path) -> dict[str, Any]:
    path = output_dir / "manifest.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _parsed_records_valid(path: Path, metadata_rows: list[dict[str, Any]]) -> bool:
    try:
        records = read_jsonl(path)
    except Exception:
        return False
    expected = [row["doc_id"] for row in metadata_rows]
    return [record.get("doc_id") for record in records] == expected


def run_parse_stage(
    config: dict[str, Any],
    metadata_rows: list[dict[str, Any]],
    parse_fingerprint: str,
    previous_manifest: dict[str, Any],
    force: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    output_dir = resolve_repo_path(config["experiment"]["output_dir"])
    parsed_path = output_dir / "parsed.jsonl"
    previous_stage = previous_manifest.get("stages", {}).get("parsing", {})
    reusable = (
        not force
        and parsed_path.is_file()
        and previous_manifest.get("fingerprints", {}).get("parse") == parse_fingerprint
        and previous_stage.get("stats") is not None
        and previous_stage.get("status") in {"completed", "reused"}
        and _parsed_records_valid(parsed_path, metadata_rows)
    )
    if reusable:
        records = read_jsonl(parsed_path)
        stats = summarize_parsing(records)
        stage = {
            "status": "reused",
            "cache_hit": True,
            "elapsed_seconds": 0.0,
            "stats": stats,
        }
        return records, stats, stage
    started = time.perf_counter()
    records, stats = parse_all_documents(config, metadata_rows)
    elapsed = time.perf_counter() - started
    write_jsonl(parsed_path, records)
    stage = {
        "status": "completed",
        "cache_hit": False,
        "elapsed_seconds": round(elapsed, 3),
        "stats": stats,
    }
    return records, stats, stage


def run_index_stages(
    config: dict[str, Any],
    parsed_records: list[dict[str, Any]],
    chunk_fingerprint: str,
    embedding_fingerprint: str,
    previous_manifest: dict[str, Any],
    force: bool,
) -> tuple[
    list[dict[str, Any]],
    Any,
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
]:
    output_dir = resolve_repo_path(config["experiment"]["output_dir"])
    chunks_path = output_dir / "chunks.jsonl"
    embeddings_path = output_dir / "embeddings.npy"
    previous_stages = previous_manifest.get("stages", {})
    previous_fingerprints = previous_manifest.get("fingerprints", {})
    previous_chunk_stage = previous_stages.get("chunking", {})

    chunks: list[dict[str, Any]] | None = None
    reused_chunks = (
        not force
        and chunks_path.is_file()
        and previous_fingerprints.get("chunking") == chunk_fingerprint
        and previous_chunk_stage.get("stats") is not None
        and previous_chunk_stage.get("status") in {"completed", "reused"}
    )
    if reused_chunks:
        try:
            chunks = load_chunks(chunks_path)
            if not chunks:
                reused_chunks = False
        except Exception:
            reused_chunks = False
            chunks = None

    model_info: dict[str, Any] | None = None
    if reused_chunks and chunks is not None:
        chunk_stats = previous_chunk_stage.get("stats") or summarize_chunks(chunks)
        chunk_stage = {
            "status": "reused",
            "cache_hit": True,
            "elapsed_seconds": 0.0,
            "stats": chunk_stats,
        }
    else:
        started = time.perf_counter()
        tokenizer, model_info = load_tokenizer_and_model_info(config)
        chunks, chunk_stats = chunk_documents(
            parsed_records,
            tokenizer,
            model_info,
            config,
        )
        elapsed = time.perf_counter() - started
        write_jsonl(chunks_path, chunks)
        chunk_stage = {
            "status": "completed",
            "cache_hit": False,
            "elapsed_seconds": round(elapsed, 3),
            "stats": chunk_stats,
        }

    assert chunks is not None
    previous_embedding_stage = previous_stages.get("embedding", {})
    reused_embeddings = (
        not force
        and embeddings_path.is_file()
        and previous_fingerprints.get("embedding") == embedding_fingerprint
        and previous_fingerprints.get("chunking") == chunk_fingerprint
        and previous_embedding_stage.get("stats") is not None
        and previous_embedding_stage.get("status") in {"completed", "reused"}
    )
    embeddings = None
    if reused_embeddings:
        try:
            embeddings = load_embeddings(embeddings_path, len(chunks))
        except Exception:
            reused_embeddings = False
            embeddings = None

    if reused_embeddings and embeddings is not None:
        embedding_stats = previous_embedding_stage.get("stats") or {}
        embedding_stats = {**embedding_stats, "file_bytes": embeddings_path.stat().st_size}
        embedding_stage = {
            "status": "reused",
            "cache_hit": True,
            "elapsed_seconds": 0.0,
            "stats": embedding_stats,
        }
    else:
        if model_info is None:
            _, model_info = load_tokenizer_and_model_info(config)
        model, model_info = load_embedding_model(config, model_info)
        chunk_size = int(config["chunking"]["chunk_size"])
        if (
            chunk_size + int(model_info["special_tokens_count"])
            > int(model_info["effective_max_input_tokens"])
        ):
            raise TokenLimitExceeded(
                f"chunk_size={chunk_size} + special tokens exceeds model input limit "
                f"{model_info['effective_max_input_tokens']}"
            )
        started = time.perf_counter()
        embeddings, embedding_stats = embed_chunks(
            chunks,
            model,
            model_info,
            config,
        )
        save_embeddings(embeddings_path, embeddings)
        elapsed = time.perf_counter() - started
        embedding_stats = {
            **embedding_stats,
            "file_bytes": embeddings_path.stat().st_size,
            "device": model_info.get("device"),
        }
        embedding_stage = {
            "status": "completed",
            "cache_hit": False,
            "elapsed_seconds": round(elapsed, 3),
            "stats": embedding_stats,
        }

    if model_info is None:
        model_info = previous_manifest.get("model") or {}
    return chunks, embeddings, model_info, chunk_stage, embedding_stage


def _output_file_info(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return {"bytes": path.stat().st_size, "sha256": file_sha256(path)}


def collect_outputs(output_dir: Path) -> dict[str, dict[str, Any]]:
    names = (
        "parsed.jsonl",
        "chunks.jsonl",
        "embeddings.npy",
        "results.jsonl",
        "metrics.json",
        "report.md",
    )
    outputs: dict[str, dict[str, Any]] = {}
    for name in names:
        info = _output_file_info(output_dir / name)
        if info is not None:
            outputs[name] = info
    return outputs


def execute(
    config: dict[str, Any],
    command: str = "all",
    *,
    force: bool = False,
    query: str | None = None,
    k: int | None = None,
) -> dict[str, Any]:
    if command not in {"parse", "index", "search", "evaluate", "all"}:
        raise ValueError(f"unsupported command: {command}")
    if command == "search" and query is None:
        raise ValueError("--query is required for search")
    output_dir = resolve_repo_path(config["experiment"]["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    previous_manifest = _read_previous_manifest(output_dir)
    metadata_rows = load_metadata(config)
    data_info, doc_entries = compute_data_info(config, metadata_rows)
    model_identity = resolve_model_identity(config)
    parse_fingerprint = compute_parse_fingerprint(config, doc_entries)
    chunk_fingerprint = compute_chunk_fingerprint(
        config,
        parse_fingerprint,
        model_identity,
    )
    embedding_fingerprint = compute_embedding_fingerprint(
        config,
        chunk_fingerprint,
        model_identity,
    )
    fingerprints = {
        "parse": parse_fingerprint,
        "chunking": chunk_fingerprint,
        "embedding": embedding_fingerprint,
    }

    manifest: dict[str, Any] = {
        "experiment": config.get("experiment", {}).get("name", "baseline"),
        "command": command,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "git": _git_info(),
        "config": config,
        "data": data_info,
        "model": dict(model_identity),
        "environment": environment_info(config),
        "fingerprints": fingerprints,
        "stages": {},
    }

    stages: dict[str, Any] = manifest["stages"]
    parsed_records: list[dict[str, Any]] | None = None
    chunks: list[dict[str, Any]] | None = None
    embeddings = None
    model_info = dict(model_identity)

    if command in {"parse", "index", "search", "evaluate", "all"}:
        parsed_records, parse_stats, parse_stage = run_parse_stage(
            config,
            metadata_rows,
            parse_fingerprint,
            previous_manifest,
            force,
        )
        stages["parsing"] = parse_stage
        print(
            "parse: "
            f"total={parse_stats['overall']['total']} "
            f"ok={parse_stats['overall']['ok']} "
            f"empty={parse_stats['overall']['empty']} "
            f"failed={parse_stats['overall']['failed']} "
            f"cache_hit={parse_stage['cache_hit']} "
            f"elapsed={parse_stage['elapsed_seconds']}s"
        )

    if command in {"index", "search", "evaluate", "all"}:
        assert parsed_records is not None
        chunks, embeddings, stage_model_info, chunk_stage, embedding_stage = (
            run_index_stages(
                config,
                parsed_records,
                chunk_fingerprint,
                embedding_fingerprint,
                previous_manifest,
                force,
            )
        )
        stages["chunking"] = chunk_stage
        stages["embedding"] = embedding_stage
        if stage_model_info:
            model_info = {**model_info, **stage_model_info}
        manifest["model"] = model_info
        chunk_stats = chunk_stage["stats"]
        embedding_stats = embedding_stage["stats"]
        print(
            "index: "
            f"chunks={chunk_stats.get('chunk_count')} "
            f"vectors={embedding_stats.get('vector_count')} "
            f"dimension={embedding_stats.get('dimension')} "
            f"chunk_cache_hit={chunk_stage['cache_hit']} "
            f"embedding_cache_hit={embedding_stage['cache_hit']}"
        )

    metrics: dict[str, Any] | None = None
    if command == "search":
        if chunks is None or embeddings is None:
            raise RuntimeError("index is not available for search")
        tokenizer, full_model_info = load_tokenizer_and_model_info(config)
        model, full_model_info = load_embedding_model(config, full_model_info)
        model_info = {**model_info, **full_model_info}
        manifest["model"] = model_info
        retriever = DenseRetriever(chunks, embeddings, model)
        top_k = int(k if k is not None else config["retrieval"]["top_k"])
        outcome = retriever.search(query or "", k=top_k)
        print(
            json.dumps(
                {
                    "query": query,
                    "k": top_k,
                    "latency_ms": round(outcome.latency_ms, 3),
                    "results": outcome.results,
                },
                ensure_ascii=False,
                indent=2,
            )
        )

    if command in {"evaluate", "all"}:
        if parsed_records is None or chunks is None or embeddings is None:
            raise RuntimeError("parsed documents or index missing for evaluation")
        started = time.perf_counter()
        _, full_model_info = load_tokenizer_and_model_info(config)
        model, full_model_info = load_embedding_model(config, full_model_info)
        model_info = {**model_info, **full_model_info}
        manifest["model"] = model_info
        questions = load_dev_questions(config)
        retriever = DenseRetriever(chunks, embeddings, model)
        eval_records, metrics = evaluate_questions(
            questions,
            parsed_records,
            chunks,
            retriever,
            config,
        )
        elapsed = time.perf_counter() - started
        write_jsonl(output_dir / "results.jsonl", eval_records)
        write_json(output_dir / "metrics.json", metrics)
        stages["evaluation"] = {
            "status": "completed",
            "cache_hit": False,
            "elapsed_seconds": round(elapsed, 3),
            "stats": {
                "benchmark": config["data"]["dev_benchmark_path"],
                "question_count": len(questions),
                "answerable_count": metrics["overall"]["counts"]["answerable"],
                "unanswerable_count": metrics["overall"]["counts"]["unanswerable"],
                "ks": metrics["ks"],
            },
        }
        print(
            "evaluate: "
            f"questions={len(questions)} ks={metrics['ks']} "
            "results=results.jsonl metrics=metrics.json"
        )

    manifest["stages"] = stages
    manifest["model"] = model_info
    manifest["outputs"] = collect_outputs(output_dir)
    if command in {"evaluate", "all"} and metrics is not None:
        report = render_report(manifest, metrics)
        (output_dir / "report.md").write_text(report, encoding="utf-8")
        manifest["outputs"] = collect_outputs(output_dir)
    manifest["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    write_json(output_dir / "manifest.json", manifest)
    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Minimal RAG baseline experiments")
    parser.add_argument(
        "command",
        nargs="?",
        default="all",
        choices=["parse", "index", "search", "evaluate", "all"],
        help="stage to run (default: all)",
    )
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument("--force", action="store_true", help="ignore cached artifacts")
    parser.add_argument("--query", default=None, help="query text for search")
    parser.add_argument("--k", type=int, default=None, help="Top-K for search")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "search" and not args.query:
        parser.error("search requires --query")
    config = load_config(args.config)
    execute(
        config,
        args.command,
        force=args.force,
        query=args.query,
        k=args.k,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
