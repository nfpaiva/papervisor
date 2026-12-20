"""``papervisor screen``: an LLM screens titles and abstracts; you decide."""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..corpus.screening import STAGES, TITLE_ABSTRACT
from ..llm import DEFAULT_MODEL, EFFORTS, ClaudeClient, LLMClient
from ..protocol.loader import load_protocol
from ..protocol.model import Protocol
from .cost import OUTPUT_TOKENS_PER_RECORD, estimate
from .prompt import system_prompt, user_content
from .report import STAGE_NAMES, write_report
from .runner import (
    DEFAULT_EFFORT,
    DEFAULT_WORKERS,
    LLM_SCREEN,
    RESPONSES,
    ScreenResult,
    ScreenSettings,
    Selection,
    plan_screening,
    run_screening,
)

MAX_WORKERS = 16
ERRORS_SHOWN = 10
PROGRESS_EVERY = 10


def make_client() -> LLMClient:
    """The client the screener talks to (replaced in tests)."""
    return ClaudeClient()


def register_screen_parser(subparsers: Any) -> None:
    """Add the ``screen`` command."""
    parser = subparsers.add_parser(
        "screen",
        help="Let an LLM screen titles and abstracts as a second screener; "
        "you decide",
    )
    parser.add_argument("--protocol", required=True, help="Review protocol YAML file")
    parser.add_argument(
        "--out", required=True, help="The review folder ('papervisor search --out')"
    )
    parser.add_argument(
        "--model", default=DEFAULT_MODEL, help=f"Model to ask (default {DEFAULT_MODEL})"
    )
    parser.add_argument(
        "--effort",
        choices=EFFORTS,
        default=DEFAULT_EFFORT,
        help=f"How hard the model works (default {DEFAULT_EFFORT})",
    )
    parser.add_argument(
        "--workers",
        type=_workers,
        default=DEFAULT_WORKERS,
        help=f"Records asked about at once (default {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--limit", type=_positive, help="Screen at most this many records (a trial)"
    )
    parser.add_argument(
        "--redo",
        action="store_true",
        help="Ask again about records this model has already answered",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be sent and a rough cost; send nothing",
    )


def register_screen_report_parser(subparsers: Any) -> None:
    """Add the ``screen-report`` command."""
    parser = subparsers.add_parser(
        "screen-report",
        help="Compare your screening decisions with the LLM's answers, and "
        "draft a methods paragraph",
    )
    parser.add_argument("--protocol", required=True, help="Review protocol YAML file")
    parser.add_argument(
        "--out", required=True, help="The review folder ('papervisor search --out')"
    )
    parser.add_argument(
        "--stage",
        choices=STAGES,
        default=TITLE_ABSTRACT,
        help=f"The stage to compare (default {TITLE_ABSTRACT})",
    )


def run_screen_report_command(args: argparse.Namespace) -> int:
    """Run ``screen-report``; return the exit code."""
    try:
        protocol = load_protocol(args.protocol)
        report = write_report(
            protocol, Path(args.out), args.stage, datetime.now(timezone.utc)
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    agreement = report.agreement
    print(
        f"{STAGE_NAMES[args.stage].capitalize()}: {len(agreement.answers)} LLM "
        f"answers; {agreement.compared} screened by you too."
    )
    if agreement.compared:
        kappa = agreement.kappa
        print(
            f"Agreement {agreement.agreed}/{agreement.compared}; Cohen's kappa "
            f"{'not defined' if kappa is None else f'{kappa:.2f}'}; "
            f"disagreements: {agreement.disagreed}."
        )
    if agreement.person_includes:
        print(
            f"Recall: the LLM let {agreement.recalled} of your "
            f"{agreement.person_includes} includes through."
        )
    print(f"Report: {report.path}")
    return 0


def run_screen_command(args: argparse.Namespace) -> int:
    """Run ``screen``; return the exit code."""
    settings = ScreenSettings(
        model=args.model,
        effort=args.effort,
        workers=args.workers,
        limit=args.limit,
        redo=args.redo,
    )
    try:
        protocol = load_protocol(args.protocol)
        if args.dry_run:
            selection = plan_screening(protocol, Path(args.out), settings)
            _print_plan(protocol, settings, selection)
            return 0
        result = run_screening(
            protocol,
            Path(args.protocol),
            Path(args.out),
            make_client(),
            settings,
            progress=_progress,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return _report(result)


def _print_plan(
    protocol: Protocol, settings: ScreenSettings, selection: Selection
) -> None:
    """Show what a run would send, and roughly what it would cost."""
    system = system_prompt(protocol)
    users = [user_content(record) for record in selection.todo]
    print(f"Model: {settings.model} (effort {settings.effort})")
    print(
        f"Records to screen: {len(users)} of {selection.screenable} "
        f"({selection.answered_before} already answered by this model)"
    )
    print("\n--- system (the same for every record) ---\n" + system)
    if users:
        print("\n--- user (the first record) ---\n" + users[0])
    rough = estimate(settings.model, system, users)
    cost = f", about ${rough.cost:.2f}" if rough.cost is not None else ""
    print(
        f"\nRough estimate: {rough.input_tokens:,} input and "
        f"{rough.output_tokens:,} output tokens{cost} (assuming "
        f"{OUTPUT_TOKENS_PER_RECORD} output tokens a record)."
    )
    print("Nothing was sent (dry run).")


def _progress(result: ScreenResult) -> None:
    """Print a line every few records, and at the last one."""
    done, total = result.done, len(result.selection.todo)
    if done % PROGRESS_EVERY == 0 or done == total:
        print(f"  {done}/{total} records", file=sys.stderr, flush=True)


def _report(result: ScreenResult) -> int:
    """Print what the run did; 1 if it gave no answer but failed or stopped."""
    selection = result.selection
    decisions = ", ".join(
        f"{result.decisions[d]} {d}" for d in ("include", "exclude", "borderline")
    )
    print(
        f"Screened {sum(result.decisions.values())} of {len(selection.todo)} "
        f"records ({decisions}); {len(result.errors)} errors. "
        f"{selection.answered_before} were answered before."
    )
    for record_id, error in list(result.errors.items())[:ERRORS_SHOWN]:
        print(f"  {record_id}: {error}")
    if result.errors:
        print("Rerun the command to retry the records with errors.")
    if result.missing:
        print(f"Not in the corpus any more: {', '.join(result.missing)}")
    if result.usage:
        print(
            f"Tokens: {result.usage['input_tokens']:,} input, "
            f"{result.usage['output_tokens']:,} output."
        )
    print(f"Answers: '{LLM_SCREEN}' in corpus.jsonl (never a decision).")
    print(f"Run: {result.run_dir / RESPONSES}")
    if result.stopped:
        print(f"Stopped: {result.stopped}", file=sys.stderr)
    failed = result.stopped or result.errors
    return 1 if failed and not result.decisions else 0


def _positive(text: str) -> int:
    """A whole number of at least 1, for argparse."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _workers(text: str) -> int:
    """A number of workers, 1 to MAX_WORKERS."""
    value = _positive(text)
    if value > MAX_WORKERS:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_WORKERS}")
    return value
