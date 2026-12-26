"""Deployment packaging invariants, Linux release verification and worker health."""

import hashlib
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from por.rag import worker

ROOT = Path(__file__).parents[1]
SHA = "a" * 40


def test_worker_heartbeat_detects_alive_stale_and_missing(tmp_path):
    path = tmp_path / "heartbeat"
    assert not worker.heartbeat_healthy(path)
    worker.write_heartbeat(path)
    assert worker.heartbeat_healthy(path)
    assert not list(tmp_path.glob(".*.tmp"))
    path.write_text(f"{time.time() - 3600:.3f}\n", encoding="ascii")
    assert not worker.heartbeat_healthy(path)
    path.write_text("not-a-number\n", encoding="ascii")
    assert not worker.heartbeat_healthy(path)
    path.write_text("nan\n", encoding="ascii")
    assert not worker.heartbeat_healthy(path)
    path.write_text("inf\n", encoding="ascii")
    assert not worker.heartbeat_healthy(path)
    path.write_text(f"{time.time() + 60:.3f}\n", encoding="ascii")
    assert not worker.heartbeat_healthy(path)

    # A long child task must not make the supervisor look dead: the daemon loop
    # refreshes the heartbeat independently of document work.
    path.write_text(f"{time.time() - 3600:.3f}\n", encoding="ascii")
    stop = threading.Event()
    thread = threading.Thread(
        target=worker.heartbeat_loop, args=(path, 0.01, stop), daemon=True
    )
    thread.start()
    try:
        for _ in range(100):
            if worker.heartbeat_healthy(path):
                break
            time.sleep(0.01)
        assert worker.heartbeat_healthy(path)
    finally:
        stop.set()
        thread.join(2)
        assert not thread.is_alive()


def worker_health(tmp_path, heartbeat_state="fresh"):
    path = tmp_path / "worker-heartbeat"
    if heartbeat_state == "fresh":
        worker.write_heartbeat(path)
    elif heartbeat_state == "stale":
        path.write_text(f"{time.time() - 600:.3f}\n", encoding="ascii")
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "POR_RAG_MODE": "cloud",
        "POR_ENABLE_RAG": "true",
        "POR_WORKER_HEARTBEAT": str(path),
    }
    return subprocess.run(
        [sys.executable, "-m", "por.rag.worker", "health"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_worker_health_command_is_local_and_exit_coded(tmp_path):
    ok = worker_health(tmp_path)
    assert ok.returncode == 0 and ok.stdout.strip() == "ok"
    stale = worker_health(tmp_path, "stale")
    assert stale.returncode == 1
    missing = worker_health(tmp_path / "absent", "missing")
    assert missing.returncode == 1

    path = tmp_path / "fresh"
    worker.write_heartbeat(path)
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "POR_RAG_MODE": "cloud",
        "POR_ENABLE_RAG": "false",
        "POR_WORKER_HEARTBEAT": str(path),
    }
    disabled = subprocess.run(
        [sys.executable, "-m", "por.rag.worker", "health"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert disabled.returncode == 1


def heartbeat_health(tmp_path, heartbeat_state="fresh", **env_overrides):
    path = tmp_path / "worker-heartbeat"
    if heartbeat_state == "fresh":
        worker.write_heartbeat(path)
    elif heartbeat_state == "stale":
        path.write_text(f"{time.time() - 600:.3f}\n", encoding="ascii")
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "POR_RAG_MODE": "cloud",
        "POR_ENABLE_RAG": "true",
        "POR_WORKER_HEARTBEAT": str(path),
        **env_overrides,
    }
    return subprocess.run(
        [sys.executable, "-m", "por.rag.heartbeat"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_lightweight_heartbeat_probe_stdlib_only_and_exit_coded(tmp_path):
    ok = heartbeat_health(tmp_path)
    assert ok.returncode == 0 and ok.stdout.strip() == "ok"
    stale = heartbeat_health(tmp_path, "stale")
    assert stale.returncode == 1
    missing = heartbeat_health(tmp_path / "absent", "missing")
    assert missing.returncode == 1
    assert heartbeat_health(tmp_path, "fresh", POR_RAG_MODE="local").returncode == 1
    assert heartbeat_health(tmp_path, "fresh", POR_ENABLE_RAG="false").returncode == 1
    assert heartbeat_health(tmp_path, "fresh", POR_ENABLE_RAG="0").returncode == 1
    assert heartbeat_health(tmp_path, "fresh", POR_ENABLE_RAG="invalid").returncode == 1
    assert heartbeat_health(tmp_path, "fresh", POR_ENABLE_RAG="1").returncode == 0

    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "POR_RAG_MODE": "cloud",
        "POR_ENABLE_RAG": "true",
    }
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import por.rag.heartbeat; "
                "heavy=[m for m in ('sqlalchemy','pydantic','por.config','por.data_platform') "
                "if m in sys.modules]; assert not heavy, heavy; print('stdlib-only')"
            ),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert probe.returncode == 0 and probe.stdout.strip() == "stdlib-only"


def test_compose_worker_healthcheck_uses_supervisor_not_http():
    yaml = pytest.importorskip("yaml")
    compose = yaml.safe_load((ROOT / "deploy/compose.yaml").read_text(encoding="utf8"))
    worker_config = compose["services"]["worker"]
    check = worker_config["healthcheck"]
    assert "disable" not in check
    assert check["test"] == ["CMD", "python", "-m", "por.rag.heartbeat"]
    assert check["interval"] == "15s"
    assert check["timeout"] == "15s"
    assert check["retries"] == 3
    assert check["start_period"] == "30s"
    assert worker_config["mem_limit"] == "448m"
    assert worker_config["memswap_limit"] == "448m"
    assert worker_config["cpus"] == 0.8
    assert compose["services"]["api"]["mem_limit"] == "512m"
    assert compose["services"]["api"]["memswap_limit"] == "512m"
    assert compose["services"]["db"]["mem_limit"] == "256m"
    assert compose["services"]["db"]["memswap_limit"] == "256m"
    dockerfile = (ROOT / "deploy/Dockerfile").read_text(encoding="utf8")
    assert "127.0.0.1:8000/health" in dockerfile
    assert "urllib" not in str(check)
    heartbeat = (ROOT / "src/por/rag/heartbeat.py").read_text(encoding="utf8")
    for forbidden in ("sqlalchemy", "pydantic", "urllib", "requests", "httpx", "por.config"):
        assert forbidden not in heartbeat


def _release(tmp_path, version_bytes=None):
    release = tmp_path / "release"
    (release / "dist").mkdir(parents=True)
    (release / "deploy").mkdir()
    (release / "images.tar").write_bytes(b"images")
    (release / "dist/index.html").write_text("<html></html>\n", encoding="utf8")
    shutil.copy2(ROOT / "deploy/ops.sh", release / "deploy/ops.sh")
    version = release / "VERSION"
    version.write_bytes(version_bytes if version_bytes is not None else f"{SHA}\n".encode())
    lines = []
    for name in ("VERSION", "images.tar", "dist/index.html", "deploy/ops.sh"):
        digest = hashlib.sha256((release / name).read_bytes()).hexdigest()
        lines.append(f"{digest}  {name}")
    (release / "SHA256SUMS").write_bytes(("\n".join(lines) + "\n").encode("utf8"))
    return release


def find_bash():
    candidates = [os.environ.get("SHELL"), shutil.which("bash")]
    git = shutil.which("git")
    if git:
        root = Path(git).resolve().parent.parent
        candidates += [str(root / "bin/bash.exe"), str(root / "usr/bin/bash.exe")]
    for candidate in candidates:
        if not candidate or not Path(candidate).exists():
            continue
        probe = subprocess.run(
            [candidate, "-c", "echo ok"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if probe.returncode == 0 and "ok" in probe.stdout:
            return candidate
    return None


def run_verify(release):
    bash = find_bash()
    return subprocess.run(
        [bash, (release / "deploy/ops.sh").as_posix(), "verify"],
        cwd=release,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def test_ops_verify_accepts_lf_release_and_tar_roundtrip(tmp_path):
    if not find_bash():
        pytest.skip("requires a working bash")
    release = _release(tmp_path)
    ok = run_verify(release)
    assert ok.returncode == 0, ok.stderr

    archive = tmp_path / "release.tar"
    made = subprocess.run(
        ["tar", "-cf", str(archive), "-C", str(release), "VERSION", "SHA256SUMS", "images.tar", "dist", "deploy"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert made.returncode == 0, made.stderr
    unpacked = tmp_path / "unpacked"
    unpacked.mkdir()
    extracted = subprocess.run(
        ["tar", "--no-same-owner", "-xf", str(archive), "-C", str(unpacked)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert extracted.returncode == 0, extracted.stderr
    assert (unpacked / "VERSION").read_bytes() == f"{SHA}\n".encode()
    assert b"\r" not in (unpacked / "SHA256SUMS").read_bytes()
    assert run_verify(unpacked).returncode == 0


def test_ops_verify_rejects_crlf_and_tampering(tmp_path):
    if not find_bash():
        pytest.skip("requires a working bash")
    crlf_version = _release(tmp_path / "crlf-version", f"{SHA}\r\n".encode())
    rejected = run_verify(crlf_version)
    assert rejected.returncode != 0 and "CRLF" in rejected.stderr

    crlf_sums = _release(tmp_path / "crlf-sums")
    content = (crlf_sums / "SHA256SUMS").read_text(encoding="utf8")
    (crlf_sums / "SHA256SUMS").write_bytes(content.replace("\n", "\r\n").encode())
    rejected = run_verify(crlf_sums)
    assert rejected.returncode != 0 and "CRLF" in rejected.stderr

    tampered = _release(tmp_path / "tampered")
    (tampered / "images.tar").write_bytes(b"tampered images")
    rejected = run_verify(tampered)
    assert rejected.returncode != 0 and "FAILED" in rejected.stdout + rejected.stderr


def test_package_script_normalizes_lf_and_encoding_before_hashing():
    script = (ROOT / "deploy/package.ps1").read_text(encoding="utf8")
    for marker in (
        "Write-LfFile",
        "Convert-LfFile",
        "Assert-LfFile",
        "UTF8Encoding($false)",
        'Write-LfFile -Path (Join-Path $out \'VERSION\')',
        "SHA256SUMS",
        "Checksum mismatch",
    ):
        assert marker in script
    assert "PSNativeCommandUseErrorActionPreference" not in script
    assert (ROOT / "deploy/.gitattributes").read_text(encoding="utf8").strip() == "* text eol=lf"
    root_attrs = (ROOT / ".gitattributes").read_text(encoding="utf8")
    assert "*.sh text eol=lf" in root_attrs
    ops = (ROOT / "deploy/ops.sh").read_bytes()
    assert b"\r" not in ops
    assert "verify_release" in ops.decode("utf8")
