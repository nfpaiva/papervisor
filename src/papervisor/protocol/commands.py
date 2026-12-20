"""``papervisor protocol`` subcommands: validate, queries, check seeds, review."""

import argparse
import json
import sys
from typing import Any

from ..searchreview.commands import (
    register_review_parsers,
    run_count_terms_command,
    run_review_apply_command,
    run_review_command,
    run_review_summary_command,
)
from ..seedcheck.commands import register_check_seeds_parser, run_check_seeds_command
from .edit_commands import register_edit_parser, run_edit_command
from .loader import load_protocol
from .model import SUPPORTED_SOURCES, Protocol
from .queries import SourceQuery, build_source_queries, run_metadata

PROTOCOL_HELP = "Path to a protocol.yaml (or a legacy search_queries.yaml)"


def register_protocol_parser(subparsers: Any) -> None:
    """Add the ``protocol`` command and its subcommands to the CLI."""
    parser = subparsers.add_parser(
        "protocol", help="Validate a review protocol and show its queries"
    )
    commands = parser.add_subparsers(dest="protocol_command", required=True)

    validate = commands.add_parser(
        "validate", help="Check a protocol file and report every problem"
    )
    validate.add_argument("--protocol", required=True, help=PROTOCOL_HELP)

    queries = commands.add_parser(
        "queries", help="Print the exact query each source will receive"
    )
    queries.add_argument("--protocol", required=True, help=PROTOCOL_HELP)
    queries.add_argument(
        "--source",
        action="append",
        choices=SUPPORTED_SOURCES,
        help="Only this source (repeat for several)",
    )
    queries.add_argument(
        "--json", action="store_true", help="Print JSON, as stored in run.json"
    )
    register_check_seeds_parser(commands, PROTOCOL_HELP)
    register_review_parsers(commands, PROTOCOL_HELP)
    register_edit_parser(commands, PROTOCOL_HELP)


def run_protocol_command(args: argparse.Namespace) -> int:
    """Run a ``protocol`` subcommand and return the process exit code."""
    other = {
        "check-seeds": run_check_seeds_command,
        "review": run_review_command,
        "review-apply": run_review_apply_command,
        "review-summary": run_review_summary_command,
        "count-terms": run_count_terms_command,
        "edit": run_edit_command,
    }
    if args.protocol_command in other:
        return other[args.protocol_command](args)
    try:
        protocol = load_protocol(args.protocol)
        if args.protocol_command == "validate":
            print(_summary(protocol))
        elif args.json:
            metadata = run_metadata(protocol, args.protocol, args.source)
            print(json.dumps(metadata, indent=2, ensure_ascii=False))
        else:
            _print_queries(build_source_queries(protocol, args.source), protocol)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def _summary(protocol: Protocol) -> str:
    """Describe a valid protocol in a few lines."""
    query_count, source_count = len(protocol.queries), len(protocol.sources)
    validation = (
        f"; {len(protocol.validation)} validation papers" if protocol.validation else ""
    )
    questions = len(protocol.research_questions)
    if questions:
        validation += f"; {questions} research questions"
    criteria = protocol.criteria
    if criteria:
        validation += (
            f"; criteria {len(criteria.include)} include, "
            f"{len(criteria.exclude)} exclude ({criteria.version})"
        )
    lines = [
        f"OK: protocol '{protocol.id}' version {protocol.version} "
        f"({protocol.format})",
        f"  {query_count} queries x {source_count} sources = "
        f"{query_count * source_count} searches; {len(protocol.seeds)} seeds"
        f"{validation}",
        f"  sources: {', '.join(protocol.sources)}",
    ]
    skipped = [q.source for q in build_source_queries(protocol) if q.not_applied]
    if skipped:
        unique = ", ".join(dict.fromkeys(skipped))
        lines.append(
            f"  note: language '{protocol.language}' is not applied by {unique}"
        )
    return "\n".join(lines)


def _print_queries(queries: list[SourceQuery], protocol: Protocol) -> None:
    """Print the generated queries, grouped by protocol query."""
    current = None
    for query in queries:
        if query.query_id != current:
            current = query.query_id
            print(_heading(protocol, current))
        print(f"  [{query.source}]")
        print(f"    query:       {query.query}")
        for name, value in query.filters.items():
            print(f"    {name + ':':<12} {value}")
        print(f"    max results: {query.max_results}")
        if query.not_applied:
            print(f"    not applied: {', '.join(query.not_applied)}")


def _heading(protocol: Protocol, query_id: str) -> str:
    """Return the heading line for one protocol query."""
    composition = protocol.queries[query_id]
    tags = f" [{', '.join(composition.rq)}]" if composition.rq else ""
    title = f" - {composition.title}" if composition.title else ""
    return f"{query_id}{tags}{title}"
