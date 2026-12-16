"""``papervisor fulltext``: download and extract the full texts of a review."""

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..dedupe.corpus import CORPUS_JSONL, read_jsonl
from ..protocol.loader import load_protocol
from .files import EXTRACTED, FULLTEXT_DIR, FulltextError
from .runner import ALL, SELECTIONS, SOUGHT, Outcome, Retriever, select, with_pdf

ERROR = "error"  # the attempt itself failed, e.g. the record left the corpus


def register_fulltext_parser(subparsers: Any) -> None:
    """Add the ``fulltext`` command to the CLI."""
    parser = subparsers.add_parser(
        "fulltext",
        help="Download the PDFs of sought records and extract their text",
    )
    parser.add_argument("--protocol", required=True, help="Path to protocol.yaml")
    parser.add_argument(
        "--out",
        required=True,
        help="The directory given to 'papervisor search' and 'dedupe'",
    )
    parser.add_argument(
        "--select",
        choices=SELECTIONS,
        default=SOUGHT,
        help=f"'{SOUGHT}': included or borderline at title/abstract (default); "
        f"'{ALL}': every record",
    )
    parser.add_argument(
        "--record",
        action="append",
        default=[],
        metavar="RECORD_ID",
        help="Only this record (repeatable); fetched again even if it has a PDF",
    )
    parser.add_argument(
        "--retry",
        action="store_true",
        help="Also try records whose PDF was not found last time",
    )
    parser.add_argument(
        "--reextract",
        action="store_true",
        help="Download nothing: extract the text of every PDF already there "
        "again (or of the --record ones), e.g. to mark its pages",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="List the records; download nothing"
    )


def run_fulltext_command(
    args: argparse.Namespace,
    retriever_for: Optional[Callable[[Path, str], Retriever]] = None,
) -> int:
    """Run ``papervisor fulltext``; return the process exit code."""
    out_dir = Path(args.out)
    try:
        protocol = load_protocol(args.protocol)
        if not (out_dir / CORPUS_JSONL).is_file():
            raise FulltextError(f"no corpus in {out_dir}: run 'papervisor dedupe'")
        records = read_jsonl(out_dir / CORPUS_JSONL)
        if args.reextract:
            chosen = with_pdf(records, out_dir, args.record)
        else:
            chosen = select(records, args.select, args.record, args.retry, out_dir)
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.reextract:
        print(f"{len(chosen)} PDF(s) to extract again in {out_dir / FULLTEXT_DIR}")
    else:
        print(f"{len(chosen)} record(s) to fetch into {out_dir / FULLTEXT_DIR}")
    if args.dry_run:
        for record in chosen:
            print(f"  {record['record_id']}  {record.get('title') or ''}")
        print(
            "Nothing was "
            + ("changed" if args.reextract else "downloaded")
            + " (dry run)."
        )
        return 0
    make = retriever_for or (lambda out, pid: Retriever(out, pid, os.environ))
    retriever = make(out_dir, protocol.id)
    attempt = retriever.reextract if args.reextract else retriever.fetch
    outcomes: List[Outcome] = []
    for number, record in enumerate(chosen, start=1):
        print(f"[{number}/{len(chosen)}] {record['record_id']}", flush=True)
        try:
            outcome = attempt(record)
        except FulltextError as exc:  # e.g. the record left the corpus meanwhile
            outcome = Outcome(record["record_id"], ERROR, error=str(exc))
        outcomes.append(outcome)
        print(f"    {outcome.status}" + (f": {outcome.error}" if outcome.error else ""))
    _summary(outcomes, retriever.locator.notes, downloaded=not args.reextract)
    return 1 if any(o.status == ERROR for o in outcomes) else 0


def _summary(outcomes: List[Outcome], notes: List[str], downloaded: bool) -> None:
    """Print how many records ended in each status, and lookup problems."""
    counts: Dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome.status] = counts.get(outcome.status, 0) + 1
    listed = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
    print(f"Done: {listed or 'nothing to do'}.")
    if notes:
        print(f"{len(notes)} lookup(s) failed (the other links were still tried):")
        for note in notes[:10]:
            print(f"  {note}")
    if downloaded and counts.get(EXTRACTED, 0) < len(outcomes):
        print(
            "Records without a PDF can get one in 'papervisor web' "
            "(download from a link, or upload a file)."
        )
