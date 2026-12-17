"""Remove Milvus chunks that PostgreSQL no longer authorises.

PostgreSQL is authoritative. A failed document delete or an interrupted
reprocess can leave vectors behind; search already excludes them through status
validation, and this script removes the residual rows. It is safe to run
repeatedly.

    uv run --group rag python scripts/cleanup_rag_index.py --user alice
"""

from __future__ import annotations

import argparse

from por.config import Settings
from por.rag.service import cleanup_user_index, delete_document_index


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", required=True)
    parser.add_argument(
        "--document",
        default="",
        help="Delete one document's vectors instead of scanning all user chunks.",
    )
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.document:
        delete_document_index(settings, args.user, args.document)
        print(f"deleted document vectors user={args.user} document={args.document}")
        return 0
    result = cleanup_user_index(settings, args.user)
    print(
        f"scanned={result['scanned']} removed={result['removed']} user={args.user}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
