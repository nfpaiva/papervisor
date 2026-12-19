"""``papervisor protocol review`` and ``review-summary``."""

import argparse
import sys
from pathlib import Path
from typing import Any, Optional

from ..llm import DEFAULT_EFFORT, DEFAULT_MODEL, EFFORTS, ClaudeClient, LLMClient
from ..progress import add_quiet_argument, stderr_progress
from ..protocol.loader import load_protocol
from .counts import CountFn, openalex_count
from .decisions import DecisionsError, summarize
from .runner import ReviewResult, ReviewSettings, build_request, run_search_review


def make_client() -> LLMClient:
    """The client the review talks to (replaced in tests)."""
    return ClaudeClient()


def register_review_parsers(commands: Any, protocol_help: str) -> None:
    """Add ``review`` and ``review-summary`` to the ``protocol`` subcommands."""
    review = commands.add_parser(
        "review",
        help="Ask an LLM to review the search strategy (PRESS); you decide",
    )
    review.add_argument("--protocol", required=True, help=protocol_help)
    review.add_argument(
        "--out", required=True, help="The review folder ('papervisor search --out')"
    )
    review.add_argument(
        "--model", default=DEFAULT_MODEL, help=f"Model to ask (default {DEFAULT_MODEL})"
    )
    review.add_argument(
        "--effort",
        choices=EFFORTS,
        default=DEFAULT_EFFORT,
        help=f"How hard the model works (default {DEFAULT_EFFORT})",
    )
    review.add_argument(
        "--count",
        action="store_true",
        help="Count on OpenAlex the extra results each suggested term would bring",
    )
    review.add_argument(
        "--no-missed",
        action="store_true",
        help="Do not send the papers the seed check found no search finding",
    )
    review.add_argument(
        "--dry-run",
        action="store_true",
        help="Print exactly what would be sent, and send nothing",
    )
    add_quiet_argument(review)
    summary = commands.add_parser(
        "review-summary",
        help="Count the decisions on a search review's suggestions",
    )
    summary.add_argument(
        "--decisions", required=True, help="A search_review_*.decisions.yaml file"
    )


def run_review_command(args: argparse.Namespace) -> int:
    """Run ``protocol review``; return the exit code."""
    settings = ReviewSettings(
        model=args.model, effort=args.effort, missed=not args.no_missed
    )
    try:
        protocol = load_protocol(args.protocol)
        if args.dry_run:
            _print_request(build_request(protocol, Path(args.out), settings))
            return 0
        count: Optional[CountFn] = openalex_count() if args.count else None
        result = run_search_review(
            protocol,
            Path(args.protocol),
            Path(args.out),
            make_client(),
            settings,
            count,
            progress=stderr_progress(args.quiet),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return _report(result)


def run_review_summary_command(args: argparse.Namespace) -> int:
    """Run ``protocol review-summary``; return the exit code."""
    try:
        summary = summarize(Path(args.decisions))
    except DecisionsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(
        f"{summary.total} suggestions: {len(summary.accepted)} accepted, "
        f"{len(summary.rejected)} rejected, {len(summary.pending)} pending."
    )
    if summary.pending:
        print("Still to decide: " + ", ".join(summary.pending))
    print("")
    print(summary.sentence)
    return 0


def _print_request(request: Any) -> None:
    """Show the request a review would send."""
    print(f"Model: {request.model} (effort {request.effort})")
    print("\n--- system ---\n" + request.system)
    print("\n--- user ---\n" + request.user)
    print("\nNothing was sent (dry run).")


def _report(result: ReviewResult) -> int:
    """Print where the review went; 1 if it failed."""
    run_json = result.run_dir / "run.json"
    if result.error or result.review is None:
        print(f"Error: {result.error}", file=sys.stderr)
        print(f"The request (and any answer) is kept in {run_json}", file=sys.stderr)
        return 1
    suggestions = result.review.suggestions
    by_priority = ", ".join(
        f"{sum(s.priority == p for s in suggestions)} {p}"
        for p in ("high", "medium", "low")
    )
    print(f"{len(suggestions)} suggestions ({by_priority}).")
    print(f"Report: {result.report}")
    print(f"Decide each one in: {result.decisions}")
    print(f"Run: {run_json}")
    return 0
