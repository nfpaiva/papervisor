"""``papervisor snowball``: follow the citations of included records and seeds."""

import argparse
import sys
from pathlib import Path
from typing import Any, List

from ..dedupe.corpus import CORPUS_JSONL, read_jsonl
from ..protocol.loader import load_protocol
from ..protocol.model import OPENALEX, Protocol
from .runner import DEFAULT_MAX_PER_RECORD, Settings, SnowballResult, describe
from .runner import plan_seeds, run_snowball
from .sources import CITATION_SOURCES, DIRECTIONS, default_citation_source

BOTH = "both"


def _positive(value: str) -> int:
    """An integer of at least 1, for argparse."""
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number >= 1")
    return number


def register_snowball_parser(subparsers: Any) -> None:
    """Add the ``snowball`` command to the CLI."""
    parser = subparsers.add_parser(
        "snowball",
        help="Follow the references and citations of included records and seeds",
    )
    parser.add_argument("--protocol", required=True, help="Path to protocol.yaml")
    parser.add_argument(
        "--out", required=True, help="The directory given to 'papervisor search --out'"
    )
    parser.add_argument(
        "--source",
        action="append",
        choices=CITATION_SOURCES,
        help="Only this source (repeat for several); default: the protocol's "
        "sources that have citation data, else openalex",
    )
    parser.add_argument(
        "--direction",
        choices=(*DIRECTIONS, BOTH),
        default=BOTH,
        help="backward: the works a seed cites; forward: the works citing it",
    )
    parser.add_argument(
        "--depth",
        type=_positive,
        default=1,
        help="Levels to follow (default 1). Above 1, what one level finds is "
        "expanded before anyone screens it",
    )
    parser.add_argument(
        "--max-per-record",
        type=_positive,
        default=DEFAULT_MAX_PER_RECORD,
        help="Most records per seed, source and direction "
        f"(default {DEFAULT_MAX_PER_RECORD}; OpenAlex keeps the most cited)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List the seeds and the most records the run could add, "
        "without contacting any source",
    )


def default_sources(protocol: Protocol) -> List[str]:
    """The protocol's sources that have citation data, else OpenAlex."""
    return [s for s in protocol.sources if s in CITATION_SOURCES] or [OPENALEX]


def run_snowball_command(args: argparse.Namespace) -> int:
    """Run ``papervisor snowball`` and return the process exit code."""
    out_dir = Path(args.out)
    try:
        protocol = load_protocol(args.protocol)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    corpus = read_jsonl(out_dir / CORPUS_JSONL)
    settings = Settings(
        sources=list(dict.fromkeys(args.source or default_sources(protocol))),
        directions=list(DIRECTIONS) if args.direction == BOTH else [args.direction],
        depth=args.depth,
        max_per_record=args.max_per_record,
    )
    starts = plan_seeds(protocol, corpus)
    if not starts:
        print(
            f"Error: nothing to snowball from: no record in {out_dir / CORPUS_JSONL} "
            "has screen_decision 'include', and the protocol has no seeds",
            file=sys.stderr,
        )
        return 1
    if args.dry_run:
        print("\n".join(describe(starts, settings)))
        print("Nothing was sent (dry run).")
        return 0
    result = run_snowball(
        protocol,
        Path(args.protocol),
        out_dir,
        corpus,
        settings,
        default_citation_source,
        progress=lambda message: print(message, file=sys.stderr),
    )
    _print_summary(result)
    return 1 if result.failed or result.lookup_errors else 0


def _print_summary(result: SnowballResult) -> None:
    """Print what was expanded and found, and what to run next."""
    for expansion in result.expansions:
        if expansion.status != "ok":
            print(
                f"failed: {expansion.direction} {expansion.from_record_id} on "
                f"{expansion.source}: {expansion.error}"
            )
    for error in result.lookup_errors:
        print(f"lookup failed: {error}")
    for start in result.starts:
        if (
            start.depth == 1
            and not start.source_ids
            and not any(start.unresolved.values())
        ):
            print(f"not found on any source: {start.label}")
    capped = [
        e
        for e in result.expansions
        if e.total_available is not None and e.total_available > e.records
    ]
    if capped:
        print(f"{len(capped)} expansions hit --max-per-record (see run.json)")
    for expansion in result.expansions:
        if expansion.note:
            print(
                f"note: {expansion.direction} {expansion.from_record_id} on "
                f"{expansion.source}: {expansion.note}"
            )
    found = ", ".join(f"{k} {v}" for k, v in result.records_per_source.items())
    print(
        f"Expanded {len(result.starts)} records in {len(result.expansions)} "
        f"source/direction steps; records found: {found or 'none'}."
    )
    print(f"Run {result.run_id} written to {result.run_dir}")
    print("Run 'papervisor dedupe' to merge the new records into the corpus.")
