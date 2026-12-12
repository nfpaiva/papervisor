"""``papervisor migrate``: turn an old project into a review folder, once."""

import argparse
import sys
from pathlib import Path
from typing import Any

from .runner import LEGACY_DIR, PROTOCOL_FILE, REPORT_FILE, MigrationError, migrate


def register_migrate_parser(subparsers: Any) -> None:
    """Add the ``migrate`` command to the CLI."""
    parser = subparsers.add_parser(
        "migrate",
        help="Turn a project of the old web UI into a review folder (once)",
    )
    parser.add_argument(
        "--project",
        required=True,
        help="The old project, e.g. data/literature_reviews/my_review",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="A new, empty folder for the review (outside the repository)",
    )


def run_migrate_command(args: argparse.Namespace) -> int:
    """Run ``papervisor migrate``; return the process exit code."""
    out = Path(args.out)
    try:
        report = migrate(Path(args.project), out)
    except MigrationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Copied the old project to {out / LEGACY_DIR} (it is not changed).")
    for query_id in report.results_files_found:
        print(f"  {query_id}: no results_file given; used results/{query_id}.csv")
    for failed in report.failed_queries:
        print(f"  {failed['query_id']}: not searched: {failed['error']}")
    print(
        f"{report.old_papers} old papers -> {report.records} records "
        f"({len(report.papers)} papers found, {len(report.unmatched)} not found)."
    )
    print(
        f"PDFs: {len(report.pdfs_migrated)} records got one; "
        f"{len(report.pdfs_refused)} files refused, "
        f"{len(report.pdfs_not_migrated)} not migrated."
    )
    if report.decisions_migrated or report.decision_problems:
        print(
            f"Decisions: {report.decisions_migrated} migrated as full-text "
            f"decisions, {len(report.decision_problems)} not."
        )
    print(f"Details in {out / REPORT_FILE}. Next:")
    print(f"  papervisor web --protocol {out / PROTOCOL_FILE} --out {out}")
    return 1 if report.failed_queries or report.decision_problems else 0
