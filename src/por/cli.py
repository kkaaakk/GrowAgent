"""Debug and evaluation commands for the same FastAPI Run contract."""

import argparse
import json
import os
import sys
from base64 import b64encode
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID, uuid4

import httpx

from por.config import ConfigurationError
from por.images import MAX_IMAGE_BYTES


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="por", description="Submit and inspect durable research Runs."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    worker = commands.add_parser("worker", help="Run the DBOS queue worker.")
    worker.add_argument(
        "--executor-id", default=os.environ.get("POR_EXECUTOR_ID", "por-local")
    )
    submit = commands.add_parser("run", help="Submit a research Run.")
    submit.add_argument("--case", default="xibei-2025-09", choices=["xibei-2025-09"])
    submit.add_argument("--focus")
    submit.add_argument("--image", action="append", type=Path, default=[])
    submit.add_argument(
        "--key", help="Reuse this key when retrying the same submission."
    )
    commands.add_parser("show", help="Read a Run snapshot.").add_argument(
        "run_id", type=UUID
    )
    commands.add_parser("report", help="Print the committed Markdown.").add_argument(
        "run_id", type=UUID
    )
    commands.add_parser("cancel", help="Request cancellation.").add_argument(
        "run_id", type=UUID
    )
    retry = commands.add_parser("retry", help="Recover a failed or cancelled Run.")
    retry.add_argument("run_id", type=UUID)
    retry.add_argument(
        "--key", required=True, help="Reuse this key if the Retry response is lost."
    )
    clarification = commands.add_parser(
        "clarify", help="Answer or skip pending questions."
    )
    clarification.add_argument("run_id", type=UUID)
    clarification.add_argument("version", type=int)
    clarification.add_argument(
        "--answer", action="append", default=[], metavar="ID=ANSWER"
    )
    clarification.add_argument("--skip", action="store_true")
    approval = commands.add_parser(
        "approve", help="Approve, reject, or edit the current Brief."
    )
    approval.add_argument("run_id", type=UUID)
    approval.add_argument("version", type=int)
    choices = approval.add_mutually_exclusive_group()
    choices.add_argument("--reject", action="store_true")
    choices.add_argument("--edit-file", type=Path)
    choices.add_argument(
        "--revise", help="Ask AI to revise the Brief using this feedback."
    )
    args = parser.parse_args(argv)

    try:
        if args.command == "worker":
            from por.workflow import run_worker

            run_worker(args.executor_id)
            return 0

        token = os.environ.get("POR_API_TOKEN", "").strip()
        if not token:
            raise ConfigurationError("Set POR_API_TOKEN to the owner's bearer token.")
        with httpx.Client(
            base_url=os.environ.get("POR_API_URL", "http://127.0.0.1:8000"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        ) as client:
            response = _request(client, args)
        if not response.is_success:
            print(
                f"Run API returned HTTP {response.status_code}: {response.text}",
                file=sys.stderr,
            )
            return 1
        if args.command == "report":
            print(response.text, end="")
        else:
            print(json.dumps(response.json(), ensure_ascii=False, indent=2))
    except (ConfigurationError, OSError, httpx.HTTPError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


def _request(client, args):
    if args.command == "run":
        body = {"case_id": args.case, "focus": args.focus}
        if args.image:
            body["images"] = [_image(path) for path in args.image]
        return client.post(
            "/runs",
            headers={"Idempotency-Key": args.key or str(uuid4())},
            json=body,
        )
    path = f"/runs/{args.run_id}"
    if args.command == "show":
        return client.get(path)
    if args.command == "report":
        return client.get(f"{path}/report")
    if args.command == "cancel":
        return client.post(f"{path}/cancel")
    if args.command == "retry":
        return client.post(f"{path}/retry", headers={"Idempotency-Key": args.key})
    if args.command == "clarify":
        answers = {}
        for item in args.answer:
            key, separator, value = item.partition("=")
            if not separator or not key or key in answers:
                raise ConfigurationError("Use --answer ID=ANSWER once per question.")
            answers[key] = value
        return client.post(
            f"{path}/clarification",
            json={"version": args.version, "answers": answers, "skip": args.skip},
        )
    decision = "reject" if args.reject else "approve"
    body = {"version": args.version, "decision": decision}
    if args.edit_file:
        body.update(
            decision="edit", brief_md=args.edit_file.read_text(encoding="utf-8")
        )
    elif args.revise is not None:
        body.update(decision="revise", feedback=args.revise)
    return client.post(f"{path}/approval", json=body)


def _image(path: Path) -> dict:
    media_type = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }.get(path.suffix.lower())
    if media_type is None:
        raise ConfigurationError("Image files must be PNG, JPEG or WebP.")
    with path.open("rb") as stream:
        content = stream.read(MAX_IMAGE_BYTES + 1)
    if len(content) > MAX_IMAGE_BYTES:
        raise ConfigurationError("An image exceeds the per-file byte limit.")
    return {
        "name": path.name,
        "media_type": media_type,
        "data": b64encode(content).decode("ascii"),
    }


if __name__ == "__main__":
    raise SystemExit(main())
