"""``papervisor protocol edit``: change a protocol file from a file of changes (#63)."""

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

import yaml

from .edit import EditError, EditPlan, apply_edit, plan_edit

RENAMES_KEY = "rename_blocks"


def register_edit_parser(commands: Any, protocol_help: str) -> None:
    """Add ``protocol edit`` to the ``protocol`` subcommands."""
    edit = commands.add_parser(
        "edit",
        help="Change a protocol from a file of changes, keeping its comments "
        "(preview first)",
    )
    edit.add_argument("--protocol", required=True, help=protocol_help)
    edit.add_argument(
        "--changes",
        required=True,
        help="A YAML file with the protocol keys to set, written as in the "
        "protocol (a key set to null is removed); 'rename_blocks' maps a "
        "block's name to its new one",
    )
    edit.add_argument(
        "--out",
        help="The review folder: a new version is added to its "
        "protocol_changes.yaml",
    )
    edit.add_argument(
        "--version",
        help="The protocol's new version (default when the search changes: the "
        "current one's last number plus one, 1.0 -> 1.1)",
    )
    edit.add_argument(
        "--reason",
        default="",
        help="One line for the change log; needed for a new version",
    )
    edit.add_argument(
        "--yes",
        action="store_true",
        help="Write the change; without it the change is only shown",
    )


def run_edit_command(args: argparse.Namespace) -> int:
    """Run ``protocol edit``; return the exit code.

    Shows the change to the protocol; writes it only with ``--yes``.
    """
    try:
        changes, renames = _read_changes(Path(args.changes))
        plan = plan_edit(Path(args.protocol), changes, renames)
        _print_plan(plan, args.version)
        if not args.yes:
            print("\nNothing was written. Run again with --yes to apply.")
            return 0
        edited = apply_edit(
            plan,
            Path(args.out) if args.out else None,
            version=args.version,
            reason=args.reason,
        )
    except EditError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"\nWrote {edited.path} (version {edited.version}).")
    if edited.logged:
        print(f"Added to the change log: {edited.logged}")
    if plan.search_changed:
        print(
            "The queries changed since their last run: run 'papervisor search' "
            "again, then 'dedupe'."
        )
    return 0


def _read_changes(path: Path) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """The keys to set and the blocks to rename, from the changes file."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise EditError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise EditError(f"{path}: must map protocol keys to their new values")
    renames = data.pop(RENAMES_KEY, None) or {}
    if not isinstance(renames, dict):
        raise EditError(f"{path}: '{RENAMES_KEY}' must map old names to new ones")
    return data, {str(old): str(new) for old, new in renames.items()}


def _print_plan(plan: EditPlan, version: Any) -> None:
    """Print what changes, in words and line by line."""
    print(f"Changes to {plan.path}:")
    for line in plan.summary:
        print(f"  - {line}")
    if plan.search_changed:
        print(
            f"The search changes: version {plan.from_version} -> "
            f"{version or plan.suggested_version} (needs --reason and --out)."
        )
    if plan.criteria_changed:
        print(
            f"The criteria change: criteria_version {plan.before.criteria.version} "
            f"-> {plan.after.criteria.version}. Decisions and LLM answers made "
            "under the old one keep it."
        )
    print()
    print(plan.diff, end="")
