"""Command line interface for papervisor."""

import argparse
import sys
from typing import Callable, Dict

from .corpus.commands import register_corpus_parsers, run_corpus_command
from .dedupe.commands import register_dedupe_parser, run_dedupe_command
from .fulltext.commands import register_fulltext_parser, run_fulltext_command
from .llmscreen.commands import (
    register_screen_parser,
    register_screen_report_parser,
    run_screen_command,
    run_screen_report_command,
)
from .migrate.commands import register_migrate_parser, run_migrate_command
from .protocol.commands import register_protocol_parser, run_protocol_command
from .search.commands import register_search_parser, run_search_command
from .searchstatus import register_search_status_parser, run_search_status_command
from .snowball.commands import register_snowball_parser, run_snowball_command
from .webui.commands import register_web_parser, run_web_command

COMMANDS: Dict[str, Callable[[argparse.Namespace], int]] = {
    "protocol": run_protocol_command,
    "search": run_search_command,
    "search-status": run_search_status_command,
    "dedupe": run_dedupe_command,
    "snowball": run_snowball_command,
    "export": run_corpus_command,
    "import-decisions": run_corpus_command,
    "prisma": run_corpus_command,
    "screen": run_screen_command,
    "screen-report": run_screen_report_command,
    "fulltext": run_fulltext_command,
    "web": run_web_command,
    "migrate": run_migrate_command,
}


def main() -> None:
    """Main entry point for the papervisor CLI."""
    parser = argparse.ArgumentParser(
        description="Papervisor: Literature Review Pipeline"
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")
    register_protocol_parser(subparsers)
    register_search_parser(subparsers)
    register_search_status_parser(subparsers)
    register_dedupe_parser(subparsers)
    register_snowball_parser(subparsers)
    register_corpus_parsers(subparsers)
    register_screen_parser(subparsers)
    register_screen_report_parser(subparsers)
    register_fulltext_parser(subparsers)
    register_web_parser(subparsers)
    register_migrate_parser(subparsers)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return
    sys.exit(COMMANDS[args.command](args))


if __name__ == "__main__":
    main()
