"""``papervisor web``: serve a review in the browser.

With ``--protocol`` and ``--out`` it serves that review. Without them it
serves a folder of reviews (``--reviews-dir``), with a start page to choose
one or start a new one (#64).
"""

import argparse
import sys
from pathlib import Path
from typing import Any

from ..dedupe.corpus import CORPUS_JSONL

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5000
ENV_REVIEWS_DIR = "PAPERVISOR_REVIEWS_DIR"
DEFAULT_REVIEWS_DIR = "~/reviews"


def register_web_parser(subparsers: Any) -> None:
    """Add the ``web`` command to the CLI."""
    parser = subparsers.add_parser(
        "web",
        help="Run a review in the browser: protocol, searches and screening",
    )
    parser.add_argument(
        "--protocol",
        help="Path to protocol.yaml, to serve one review (with --out). "
        "Without it, a start page lists the reviews of --reviews-dir",
    )
    parser.add_argument(
        "--out", help="The directory given to 'papervisor search' and 'dedupe'"
    )
    parser.add_argument(
        "--reviews-dir",
        help="The folder whose subfolders are reviews, each with its "
        f"protocol.yaml (default: ${ENV_REVIEWS_DIR}, else {DEFAULT_REVIEWS_DIR})",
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

    if not args.protocol and not args.out:
        return _serve_reviews(args)
    if not args.protocol or not args.out or args.reviews_dir:
        print(
            "Error: give --protocol and --out to serve one review, or neither "
            "(and --reviews-dir, if you like) for the start page.",
            file=sys.stderr,
        )
        return 1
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


def _serve_reviews(args: argparse.Namespace) -> int:
    """Serve the start page over the folder of reviews."""
    from .start import Launcher, reviews_dir

    root = reviews_dir(args.reviews_dir)
    if root.exists() and not root.is_dir():
        print(f"Error: {root} is not a folder.", file=sys.stderr)
        return 1
    launcher = Launcher(
        root, args.reviewer, [args.host, *args.allow_host], args.show_llm
    )
    print(
        f"Serving the reviews of {root} on http://{args.host}:{args.port}/ "
        "(Ctrl+C to stop)"
    )
    launcher.app.run(host=args.host, port=args.port, debug=False)
    return 0
