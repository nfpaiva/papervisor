"""``papervisor web``: serve one review's corpus in the browser."""

import argparse
import sys
from pathlib import Path
from typing import Any

from ..dedupe.corpus import CORPUS_JSONL

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5000


def register_web_parser(subparsers: Any) -> None:
    """Add the ``web`` command to the CLI."""
    parser = subparsers.add_parser(
        "web",
        help="Browse a review's corpus and record screening decisions",
    )
    parser.add_argument("--protocol", required=True, help="Path to protocol.yaml")
    parser.add_argument(
        "--out",
        required=True,
        help="The directory given to 'papervisor search' and 'dedupe'",
    )
    parser.add_argument(
        "--reviewer",
        help="Recorded as screened_by on decisions made here (default: web)",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="Address to listen on (default: %(default)s, this computer only)",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="Port (default: %(default)s)"
    )
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="NAME",
        help="Also answer requests for this host name (repeatable); "
        "this computer's names and --host are always allowed",
    )
    parser.add_argument(
        "--show-llm",
        action="store_true",
        help="Show the LLM's answers ('papervisor screen') before you decide; "
        "by default each shows only once you have decided (blind screening)",
    )


def run_web_command(args: argparse.Namespace) -> int:
    """Start the web UI; return the process exit code."""
    from .app import make_app

    out_dir = Path(args.out)
    try:
        app = make_app(
            Path(args.protocol),
            out_dir,
            args.reviewer,
            [args.host, *args.allow_host],
            args.show_llm,
        )
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if not (out_dir / CORPUS_JSONL).is_file():
        print(
            f"Note: no {CORPUS_JSONL} in {out_dir} yet; "
            "run 'papervisor search' and 'dedupe' first.",
            file=sys.stderr,
        )
    print(f"Serving {out_dir} on http://{args.host}:{args.port}/ (Ctrl+C to stop)")
    app.run(host=args.host, port=args.port, debug=False)
    return 0
