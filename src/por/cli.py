"""Debug the same research entry point from the command line."""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from uuid import UUID

from pydantic import ValidationError

from por.config import ConfigurationError, Settings
from por.runtime import ResearchFailed, ResearchRequest, load_run, run_research


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="por", description="Replay a public-opinion research case."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "run", help="Run a research case and print its Markdown report."
    )
    run.add_argument("--case", default="xibei-2025-09", choices=["xibei-2025-09"])
    run.add_argument(
        "--focus", help="An optional research emphasis within the case scope."
    )
    show = commands.add_parser("show", help="Print a saved Run record as JSON.")
    show.add_argument("run_id", type=UUID)
    args = parser.parse_args(argv)

    try:
        settings = Settings.from_env()
        if args.command == "show":
            print(load_run(args.run_id, settings).model_dump_json(indent=2))
        else:
            request = ResearchRequest(case_id=args.case, focus=args.focus)
            record = asyncio.run(run_research(request, settings))
            print(
                f"Run {record.id} · {settings.run_dir / f'{record.id}.json'}",
                file=sys.stderr,
            )
            if record.report is not None:
                print(record.report.markdown, end="")
    except ResearchFailed as exc:
        record = exc.record
        failure = (
            record.error.model_dump_json()
            if record.error is not None
            else "unknown error"
        )
        print(
            f"{exc} {failure} · {settings.run_dir / f'{record.id}.json'}",
            file=sys.stderr,
        )
        return 1
    except (ConfigurationError, FileNotFoundError, ValidationError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
