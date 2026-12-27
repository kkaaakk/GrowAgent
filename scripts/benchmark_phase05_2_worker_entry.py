"""Worker benchmark entrypoint; uses PYTHONPATH to select baseline/current src."""

from __future__ import annotations

import sys
import time


def main() -> int:
    import os
    from pathlib import Path

    pid_file = os.environ.get("BENCH_PID_FILE")
    if pid_file:
        try:
            Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass
    import numpy as np

    import por.rag.embedding as embedding
    import por.rag.milvus as milvus

    delay = float(os_delay())

    class FakeEmbedder:
        def encode_documents(self, texts):
            time.sleep(delay)
            return np.ones((len(texts), 1024), dtype=np.float32)

    class FakeIndex:
        def ensure_collection(self, create=True):
            return self

        def upsert_document(self, user_id, document_id, file_type, chunks, vectors):
            time.sleep(delay)
            return {
                "chunk_count": len(chunks),
                "elapsed_ms": delay * 1000,
                "collection": "bench",
            }

        def delete_document(self, user_id, document_id):
            return None

    embedding.embedder = lambda settings: FakeEmbedder()
    milvus.index = lambda settings: FakeIndex()
    from por.rag import worker

    sys.argv = ["por.rag.worker", "once"]
    worker.main()
    return 0


def os_delay() -> float:
    import os

    return float(os.environ.get("BENCH_WORKER_SERVICE_DELAY_MS", "4")) / 1000


if __name__ == "__main__":
    raise SystemExit(main())
