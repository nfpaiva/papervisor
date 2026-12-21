"""``papervisor search``: run a protocol's searches and record the run."""

import argparse
import sys
from pathlib import Path
from typing import Any

from ..progress import RUN_STARTED, ProgressEvent, add_quiet_argument, stderr_progress
from ..protocol.loader import load_protocol
from ..protocol.model import SUPPORTED_SOURCES
from ..protocol.queries import build_source_queries
from .runner import STATUS_OK, RunResult, run_search

OUT_HELP = (
    "Directory for the run (runs/{timestamp}/ is created inside). Required, "
    "and best kept outside the repository: review data may be private."
)


def register_search_parser(subparsers: Any) -> None:
    """Add the ``search`` command to the CLI."""
    parser = subparsers.add_parser(
        "search", help="Run a protocol's searches and save raw results and records"
    )
    parser.add_argument("--protocol", required=True, help="Path to protocol.yaml")
    parser.add_argument("--out", required=True, help=OUT_HELP)
    parser.add_argument(
        "--source",
        action="append",
        choices=SUPPORTED_SOURCES,
        help="Only this source (repeat for several)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and list the searches without contacting any source",
    )
    add_quiet_argument(parser)


def run_search_command(args: argparse.Namespace) -> int:
    """Run ``papervisor search`` and return the process exit code."""
    from . import default_connector

    try:
        protocol = load_protocol(args.protocol)
        queries = build_source_queries(protocol, args.source)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.dry_run:
        for query in queries:
            print(f"{query.source:<16} {query.query_id:<12} max {query.max_results}")
        print(f"{len(queries)} searches; nothing was sent (dry run).")
        return 0
    watcher = _Watcher(args.quiet)
    try:
        result = run_search(
            protocol,
            Path(args.protocol),
            Path(args.out),
            default_connector,
            sources=args.source,
            progress=watcher,
        )
    except KeyboardInterrupt:
        print(watcher.interrupted(), file=sys.stderr)
        return 130
    _print_summary(result)
    return 1 if result.failed else 0


class _Watcher:
    """Prints a search's progress, and remembers its run folder.

    The folder is needed when the search is interrupted, also with
    ``--quiet``: it is left without run.json, and the person should know.
    """

    def __init__(self, quiet: bool) -> None:
        """Print each event to stderr unless ``quiet``."""
        self.show = stderr_progress(quiet)
        self.run_dir = ""

    def __call__(self, event: ProgressEvent) -> None:
        """Note the run folder and print the event."""
        if event.kind == RUN_STARTED:
            self.run_dir = str(event.data["run_dir"])
        if self.show is not None:
            self.show(event)

    def interrupted(self) -> str:
        """What an interrupted search left behind."""
        if not self.run_dir:
            return "Interrupted before the run started; nothing was written."
        return (
            f"Interrupted. The run folder {self.run_dir} is incomplete (it has "
            "no run.json): 'papervisor dedupe' will skip it. Delete it, or leave "
            "it, and run the search again."
        )


def _print_summary(result: RunResult) -> None:
    """Print one line per search and where the run was written."""
    for outcome in result.outcomes:
        query = outcome.query
        total = (
            f" of {outcome.total_available}"
            if outcome.total_available is not None
            else ""
        )
        line = f"{query.source:<16} {query.query_id:<12} {outcome.records}{total}"
        if outcome.status != STATUS_OK:
            line += f"  [{outcome.status}] {outcome.error}"
        elif outcome.note:
            line += f"  ({outcome.note})"
        print(line)
    warnings = result.term_warnings
    if warnings:
        print(
            "Warning: most records of these searches do not contain the "
            "query's terms in the title or abstract. The source matched more "
            "loosely than the query reads; nothing was dropped."
        )
        for warning in warnings:
            print(f"  {warning}")
    print(f"Run {result.run_id} written to {result.run_dir}")
