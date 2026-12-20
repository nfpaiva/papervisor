"""``export``, ``import-decisions`` and ``prisma``: working with corpus.jsonl."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List

from ..dedupe.corpus import (
    CORPUS_CSV,
    CORPUS_JSONL,
    atomic_write,
    corpus_lock,
    read_jsonl,
    write_csv,
    write_jsonl,
)
from ..protocol.loader import load_protocol
from .decisions import Defaults, DecisionsError, import_decisions, write_import
from .references import ALL, INCLUDED, SETS, WRITERS, select
from .prisma import PRISMA_JSON, render_prisma, write_prisma
from .screening import STAGES, corpus_problems

OUT_HELP = "The directory given to 'papervisor search' and 'dedupe'"


def register_corpus_parsers(subparsers: Any) -> None:
    """Add the ``export``, ``import-decisions`` and ``prisma`` commands."""
    export = _command(
        subparsers,
        "export",
        "Rewrite corpus.csv from corpus.jsonl, check screening values, "
        "optionally write the corpus or a reference list elsewhere",
    )
    export.add_argument(
        "--to",
        help="Also write records here: .bib (BibTeX) or .ris for a reference "
        "list, .csv, or .jsonl for anything else",
    )
    export.add_argument(
        "--set",
        choices=tuple(SETS),
        help="Which records --to gets: those included at full text (the "
        "default for .bib and .ris), those included or borderline at "
        "title/abstract, or all (the default for .csv and .jsonl)",
    )
    decisions = _command(
        subparsers,
        "import-decisions",
        "Merge screening decisions (CSV or JSON lines keyed by record_id) "
        "into corpus.jsonl",
    )
    decisions.add_argument("file", help="The decisions file")
    decisions.add_argument(
        "--stage",
        choices=STAGES,
        default=STAGES[0],
        help="Stage for rows without screen_stage (default: %(default)s)",
    )
    decisions.add_argument(
        "--screened-by", help="screened_by for rows that leave it empty"
    )
    decisions.add_argument(
        "--force",
        action="store_true",
        help="Also replace human_override decisions with non-human ones",
    )
    decisions.add_argument(
        "--dry-run", action="store_true", help="Check and report; write nothing"
    )
    prisma = _command(
        subparsers, "prisma", "Compute PRISMA 2020 counts and write prisma.json"
    )
    prisma.add_argument(
        "--json", action="store_true", help="Print prisma.json instead of a table"
    )


def _command(subparsers: Any, name: str, help_text: str) -> Any:
    """A sub-command taking --protocol and --out."""
    parser = subparsers.add_parser(name, help=help_text)
    parser.add_argument("--protocol", required=True, help="Path to protocol.yaml")
    parser.add_argument("--out", required=True, help=OUT_HELP)
    return parser


def run_corpus_command(args: argparse.Namespace) -> int:
    """Run one of the corpus commands; return the process exit code."""
    handlers: Dict[str, Callable[[argparse.Namespace, str, Path], int]] = {
        "export": _export,
        "import-decisions": _import_decisions,
        "prisma": _prisma,
    }
    try:
        protocol_id = load_protocol(args.protocol).id
        with corpus_lock(Path(args.out)):
            return handlers[args.command](args, protocol_id, Path(args.out))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def _load(out_dir: Path) -> List[Dict[str, Any]]:
    """The corpus records, or an error when there is no corpus yet."""
    if not (out_dir / CORPUS_JSONL).is_file():
        raise ValueError(f"no corpus in {out_dir}: run 'papervisor dedupe' first")
    return read_jsonl(out_dir / CORPUS_JSONL)  # empty when the searches found nothing


def _valid(records: List[Dict[str, Any]]) -> bool:
    """Print every invalid screening value; whether there were none."""
    problems = corpus_problems(records)
    for problem in problems:
        print(f"Invalid: {problem}", file=sys.stderr)
    if problems:
        print(
            f"{len(problems)} invalid value(s): fix corpus.jsonl; nothing was written.",
            file=sys.stderr,
        )
    return not problems


def _export(args: argparse.Namespace, protocol_id: str, out_dir: Path) -> int:
    """Check screening values, then rewrite corpus.csv (and --to) and prisma.json."""
    records = _load(out_dir)
    if not _valid(records):
        return 1
    write_csv(out_dir / CORPUS_CSV, records)
    written = [CORPUS_CSV]
    write_prisma(out_dir, records, protocol_id)
    written.append(PRISMA_JSON)
    print(f"Exported {len(records)} records: " + ", ".join(written))
    if args.to:
        _write_to(Path(args.to), records, args.set)
    return 0


def _write_to(target: Path, records: List[Dict[str, Any]], which: Any) -> None:
    """Write ``--to``: a reference list or a copy, of the set asked for."""
    extension = target.suffix.lower()
    which = which or (INCLUDED if extension in WRITERS else ALL)
    chosen = select(records, which)
    if extension in WRITERS:
        with atomic_write(target) as handle:
            handle.write(WRITERS[extension](chosen))
    else:
        (write_csv if extension == ".csv" else write_jsonl)(target, chosen)
    print(f"Wrote {len(chosen)} records {SETS[which]}: {target}")
    if not chosen and which != ALL:
        print(
            f"No record is {SETS[which]} yet, so the file is empty. "
            "--set chooses other records."
        )


def _import_decisions(args: argparse.Namespace, protocol_id: str, out_dir: Path) -> int:
    """Import a decisions file and report what changed."""
    defaults = Defaults(stage=args.stage, screened_by=args.screened_by)
    try:
        result = import_decisions(out_dir, Path(args.file), defaults, force=args.force)
    except DecisionsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    for warning in result.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    print(
        f"{len(result.applied)} decision(s) applied, {result.unchanged} unchanged, "
        f"{len(result.protected)} kept (human decision), "
        f"{result.without_decision} row(s) without a decision."
    )
    for label in result.protected:
        print(f"  kept human decision: {label} (use --force to replace)")
    if args.dry_run:
        print("Nothing was written (dry run).")
        return 0
    write_import(out_dir, result)
    write_prisma(out_dir, result.records, protocol_id)
    print(f"Wrote {CORPUS_JSONL}, {CORPUS_CSV}, {PRISMA_JSON}")
    return 0


def _prisma(args: argparse.Namespace, protocol_id: str, out_dir: Path) -> int:
    """Compute, write and print the PRISMA counts."""
    records = _load(out_dir)
    if not _valid(records):
        return 1
    prisma = write_prisma(out_dir, records, protocol_id)
    if args.json:
        print(json.dumps(prisma, indent=2, ensure_ascii=False))
    else:
        print(render_prisma(prisma))
        print(f"Wrote {out_dir / PRISMA_JSON}")
    return 0
