"""``papervisor dedupe``: merge the runs in --out into corpus.jsonl."""

import argparse
import sys
from pathlib import Path
from typing import Any

from ..progress import add_quiet_argument, stderr_progress
from ..protocol.loader import load_protocol
from .corpus import corpus_lock
from .runner import DedupeResult, run_dedupe


def register_dedupe_parser(subparsers: Any) -> None:
    """Add the ``dedupe`` command to the CLI."""
    parser = subparsers.add_parser(
        "dedupe",
        help="Merge the records of every search run into corpus.jsonl",
    )
    parser.add_argument("--protocol", required=True, help="Path to protocol.yaml")
    parser.add_argument(
        "--out",
        required=True,
        help="The directory given to 'papervisor search --out'",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would change without writing any file",
    )
    add_quiet_argument(parser)


def run_dedupe_command(args: argparse.Namespace) -> int:
    """Run ``papervisor dedupe`` and return the process exit code."""
    out_dir = Path(args.out)
    try:
        protocol = load_protocol(args.protocol)
        if not (out_dir / "runs").is_dir():
            raise ValueError(f"no runs in {out_dir}: run 'papervisor search' first")
        with corpus_lock(out_dir):
            result = run_dedupe(
                protocol.id,
                out_dir,
                dry_run=args.dry_run,
                progress=stderr_progress(args.quiet),
            )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _print_summary(result, args.dry_run)
    return 0


def _print_summary(result: DedupeResult, dry_run: bool) -> None:
    """Print the counts and where the files went."""
    counts = result.counts
    rules = ", ".join(f"{k} {v}" for k, v in counts["merged_by_rule"].items())
    print(
        f"Read {counts['records_in']} records from {counts['runs']} run(s); "
        f"merged {counts['duplicates_merged']} duplicates"
        + (f" (different ids merged by: {rules})" if rules else "")
        + "."
    )
    print(
        f"Corpus: {counts['corpus_before']} -> {counts['corpus_after']} records "
        f"({counts['new_records']} new)."
    )
    print(
        f"Preprint links: {counts['preprint_links']}; "
        f"possible duplicates not merged: {counts['possible_duplicates']}."
    )
    if result.report["skipped_runs"]:
        print(
            "Skipped runs without run.json: " + ", ".join(result.report["skipped_runs"])
        )
    if dry_run:
        print("Nothing was written (dry run).")
    else:
        print("Wrote " + ", ".join(path.name for path in result.written))
