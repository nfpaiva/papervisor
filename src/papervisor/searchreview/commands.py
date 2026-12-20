"""``papervisor protocol review``, ``review-apply`` and ``review-summary``."""

import argparse
import sys
from pathlib import Path
from typing import Any, Optional

from ..llm import DEFAULT_EFFORT, DEFAULT_MODEL, EFFORTS, ClaudeClient, LLMClient
from ..progress import add_quiet_argument, stderr_progress
from ..protocol.loader import load_protocol
from .counts import CountFn, count_block_terms, openalex_count
from .apply import ApplyError, ApplyPlan, apply_plan, plan_apply
from .decisions import DecisionsError, DecisionSummary, summarize
from .runner import ReviewResult, ReviewSettings, build_request, run_search_review


def make_client() -> LLMClient:
    """The client the review talks to (replaced in tests)."""
    return ClaudeClient()


def register_review_parsers(commands: Any, protocol_help: str) -> None:
    """Add ``review``, ``review-apply`` and ``review-summary`` to ``protocol``."""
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
        help="Count on OpenAlex the extra results each suggested term would "
        "bring, and the results of each suggested query",
    )
    review.add_argument(
        "--no-missed",
        action="store_true",
        help="Do not send the papers the seed check found no search finding",
    )
    review.add_argument(
        "--no-sample",
        action="store_true",
        help="Do not send the sample of titles each query returned",
    )
    review.add_argument(
        "--dry-run",
        action="store_true",
        help="Print exactly what would be sent, and send nothing",
    )
    add_quiet_argument(review)
    apply = commands.add_parser(
        "review-apply",
        help="Write a search review's accepted terms to the protocol (preview first)",
    )
    apply.add_argument(
        "--decisions", required=True, help="A search_review_*.decisions.yaml file"
    )
    apply.add_argument("--protocol", required=True, help=protocol_help)
    apply.add_argument(
        "--version",
        help="The protocol's new version (default: the current one's last "
        "number plus one, 1.0 -> 1.1)",
    )
    apply.add_argument(
        "--yes",
        action="store_true",
        help="Write the change; without it the change is only shown",
    )
    counts = commands.add_parser(
        "count-terms",
        help="Count each term of a block on OpenAlex, on its own (sends the terms)",
    )
    counts.add_argument("--protocol", required=True, help=protocol_help)
    counts.add_argument(
        "--block",
        action="append",
        help="Only this block (repeat for several; default: every block)",
    )
    add_quiet_argument(counts)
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
        model=args.model,
        effort=args.effort,
        missed=not args.no_missed,
        sample=not args.no_sample,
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
    _print_summary(summary)
    return 0


def run_count_terms_command(args: argparse.Namespace) -> int:
    """Run ``protocol count-terms``; return the exit code."""
    try:
        protocol = load_protocol(args.protocol)
        count = openalex_count()
        for block in args.block or list(protocol.blocks):
            rows = count_block_terms(
                protocol, block, count, progress=stderr_progress(args.quiet)
            )
            print(f"{block}:")
            for row in rows:
                answer = f"failed: {row.error}" if row.error else f"{row.results:,}"
                print(f"  {row.term}: {answer}")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print("Each term alone on OpenAlex, under the protocol's years and language.")
    return 0


def run_review_apply_command(args: argparse.Namespace) -> int:
    """Run ``protocol review-apply``; return the exit code.

    Shows the change to the protocol; writes it only with ``--yes``.
    """
    try:
        plan = plan_apply(Path(args.decisions), Path(args.protocol), args.version)
        _print_plan(plan)
        if not args.yes:
            print("\nNothing was written. Run again with --yes to apply.")
            return 0
        applied = apply_plan(plan)
    except (ApplyError, DecisionsError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"\nWrote {applied.protocol_path} (version {applied.version}).")
    print(f"The protocol as it was: {applied.copy}")
    print(f"Marked as applied in: {applied.decisions}")
    print(
        "The queries changed since their last run: run 'papervisor search' "
        "again, then 'dedupe'."
    )
    return 0


def _print_summary(summary: DecisionSummary) -> None:
    """Print the counts, what is left to do and the methods sentence."""
    print(
        f"{summary.total} suggestions: {len(summary.accepted)} accepted, "
        f"{len(summary.partial)} partly accepted, "
        f"{len(summary.rejected)} rejected, {len(summary.pending)} pending."
    )
    if summary.partial:
        print("Partly accepted: " + ", ".join(summary.partial))
    if summary.pending:
        print("Still to decide: " + ", ".join(summary.pending))
    for suggestion_id, change in summary.by_hand.items():
        print(f"Changed by hand for {suggestion_id}: {change}")
    applied = summary.applied
    if applied:
        print(
            f"Applied to the protocol on {applied.get('at')}: version "
            f"{applied.get('from_version')} -> {applied.get('version')}."
        )
    elif summary.accepted or summary.partial:
        print("Not applied to the protocol yet ('papervisor protocol review-apply').")
    print("")
    print(summary.sentence)


def _print_plan(plan: ApplyPlan) -> None:
    """Show what applying would change: blocks, version, notes and the diff."""
    print(
        f"Protocol {plan.protocol_path}: version {plan.from_version} -> "
        f"{plan.to_version}"
    )
    for change in plan.changes:
        terms = [f"+ {term}" for term in change.added]
        terms += [f"- {term}" for term in change.removed]
        print(f"  block {change.block} ({', '.join(change.suggestions)}):")
        for term in terms:
            print(f"    {term}")
    for note in plan.notes:
        print(f"  note: {note}")
    if plan.by_hand:
        print(
            "  accepted, for you to change by hand (papervisor cannot apply "
            "them): " + ", ".join(plan.by_hand)
        )
    if plan.pending:
        print(
            "  still pending: " + ", ".join(plan.pending) + ". Once the protocol "
            "has changed, this review can no longer be applied to it."
        )
    print("")
    print(plan.diff, end="")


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
    print(
        "Decide each one in the browser ('papervisor web', Search review) or in: "
        f"{result.decisions}"
    )
    print(f"Run: {run_json}")
    return 0
