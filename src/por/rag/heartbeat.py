"""Stdlib-only local heartbeat probe for the cloud RAG Worker container.

The container healthcheck runs this module directly so it does not import the
API, database, SDK or configuration stack while the Worker is parsing.
"""

from __future__ import annotations

import math
import os
import tempfile
import threading
import time
from pathlib import Path

HEARTBEAT_MAX_AGE = 90.0
HEARTBEAT_MIN_AGE = -5.0


def heartbeat_path() -> Path:
    configured = os.environ.get("POR_WORKER_HEARTBEAT", "").strip()
    return (
        Path(configured)
        if configured
        else Path(tempfile.gettempdir()) / "growagent-worker.heartbeat"
    )


def write_heartbeat(path: Path | None = None) -> None:
    """Atomically record that the long-running supervisor loop is alive."""
    target = path or heartbeat_path()
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temporary.write_text(f"{time.time():.3f}\n", encoding="ascii")
    os.replace(temporary, target)


def heartbeat_healthy(
    path: Path | None = None,
    max_age: float = HEARTBEAT_MAX_AGE,
    now: float | None = None,
) -> bool:
    """Fresh heartbeat means the supervisor is alive (even during a long child parse)."""
    try:
        value = float((path or heartbeat_path()).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return False
    if not math.isfinite(value):
        return False
    age = (time.time() if now is None else now) - value
    return HEARTBEAT_MIN_AGE <= age <= max_age


def heartbeat_loop(
    path: Path | None = None, interval: float = 5.0, stop: threading.Event | None = None
) -> None:
    """Daemon loop; independent of per-document subprocess work and paid RPCs."""
    target = path or heartbeat_path()
    while stop is None or not stop.is_set():
        try:
            write_heartbeat(target)
        except OSError:
            pass
        if stop is not None:
            stop.wait(interval)
        else:
            time.sleep(interval)


def enabled_from_env(env: dict[str, str] | None = None) -> bool:
    """Mirror the POR_RAG_MODE/POR_ENABLE_RAG checks without loading Settings."""
    values = os.environ if env is None else env
    if values.get("POR_RAG_MODE", "local").strip() != "cloud":
        return False
    raw = values.get("POR_ENABLE_RAG", "").strip().lower()
    if not raw:
        return True
    if raw not in {"true", "false", "1", "0"}:
        return False
    return raw in {"true", "1"}


def health_check(env: dict[str, str] | None = None) -> bool:
    return enabled_from_env(env) and heartbeat_healthy()


def main() -> int:
    if not health_check():
        return 1
    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
