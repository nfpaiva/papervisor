"""``papervisor protocol check-seeds``: does the search find the known papers?"""

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..progress import add_quiet_argument, stderr_progress
from ..protocol.loader import load_protocol
from .lookup import ApiLookup, SeedLookup
from .report import to_markdown, write_report
from .runner import run_seed_check


def register_check_seeds_parser(commands: Any, protocol_help: str) -> None:
    """Add ``check-seeds`` to the ``protocol`` subcommands."""
    parser = commands.add_parser(
        "check-seeds",
        help="Check that the search finds the papers known to be relevant",
    )
    parser.add_argument("--protocol", required=True, help=protocol_help)
    parser.add_argument(
        "--out", required=True, help="The directory given to 'papervisor search --out'"
    )
    parser.add_argument(
        "--fail-on-miss",
        action="store_true",
        help="Exit with status 1 when a paper was found by no search",
    )
    add_quiet_argument(parser)
    network = parser.add_mutually_exclusive_group()
    network.add_argument(
        "--lookup",
        action="store_true",
        help="Ask Semantic Scholar whether it indexes each missed paper (by "
        "default it is asked only for an abstract no other source has)",
    )
    network.add_argument(
        "--offline",
        action="store_true",
        help="Do not ask OpenAlex, arXiv or Semantic Scholar about missed "
        "papers (explanations use the corpus and the protocol only)",
    )


def run_check_seeds_command(args: argparse.Namespace) -> int:
    """Run the check, print and write the report, return the exit code."""
    out_dir = Path(args.out)
    lookup: Optional[SeedLookup] = None if args.offline else ApiLookup(os.environ)
    try:
        protocol = load_protocol(args.protocol)
        check = run_seed_check(
            protocol,
            out_dir,
            lookup=lookup,
            semantic_scholar=args.lookup,
            progress=stderr_progress(args.quiet),
        )
        written = write_report(check, out_dir, datetime.now(timezone.utc))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(to_markdown(check))
    print("Wrote " + ", ".join(path.name for path in written))
    return 1 if args.fail_on_miss and check.missed else 0
