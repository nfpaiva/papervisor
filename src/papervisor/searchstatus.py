"""What each query returned: per source, after merging, and at screening (#62).

``papervisor search-status`` and the web UI's search page show the same
table, built here:

- **per query and source**, the records of the latest run that ended well,
  the count of the run before it (so the effect of a protocol change
  shows), and whether the query was edited since, hit its result cap, or
  failed last time. Read from each run's run.json; no record is read.
- **per query, from the corpus**: the records the query found, those only
  it found (what the query adds), and of its records how many were screened
  and how many included.
"""

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .corpus.screening import current_decisions, furthest
from .dedupe.corpus import CORPUS_JSONL, read_jsonl
from .protocol.loader import load_protocol
from .protocol.model import Protocol
from .protocol.queries import SourceQuery, build_source_queries
from .search.runner import STATUS_OK
from .seedcheck.results import _edited, _search_runs

NOT_RUN = "not_run"
INCLUDE = "include"


@dataclass
class Cell:
    """One query on one source.

    ``status`` is how its latest run ended (``not_run`` if none did);
    ``records`` and ``run_id`` are those of the latest run that ended well,
    and ``previous`` the count of the good run before that one. Of that
    latest good run too: ``available``, how many records the source said it
    has, and ``term_match``, how many of the records contain the query's
    terms (#67), when the run kept them.
    """

    query_id: str
    source: str
    status: str = NOT_RUN
    error: Optional[str] = None
    records: Optional[int] = None
    previous: Optional[int] = None
    run_id: Optional[str] = None
    edited: bool = False
    capped: bool = False
    available: Optional[int] = None
    term_match: Optional[Dict[str, Any]] = None

    @property
    def failed(self) -> bool:
        """Whether the latest run of this search did not end well."""
        return self.status not in (STATUS_OK, NOT_RUN)

    @property
    def changed(self) -> bool:
        """Whether the count differs from the run before."""
        return self.previous is not None and self.previous != self.records


@dataclass
class QueryRow:
    """One query: its cells, and what it brought to the corpus."""

    query_id: str
    title: Optional[str]
    cells: Dict[str, Cell] = field(default_factory=dict)
    in_corpus: int = 0
    only: int = 0
    screened: int = 0
    included: int = 0

    @property
    def precision(self) -> Optional[float]:
        """The share of the query's screened records that were included."""
        return self.included / self.screened if self.screened else None


@dataclass
class SearchStatus:
    """The table: a row per query, a column per source."""

    sources: List[str]
    rows: List[QueryRow]
    runs: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    has_corpus: bool = False

    @property
    def edited(self) -> int:
        """How many searches were edited since their last good run."""
        return sum(c.edited for row in self.rows for c in row.cells.values())


def search_status(
    protocol: Protocol,
    out_dir: Path,
    records: Optional[Iterable[Dict[str, Any]]] = None,
) -> SearchStatus:
    """Build the table for ``protocol`` from the runs and corpus in ``out_dir``.

    ``records`` are the corpus records, when the caller has them already
    (None: read corpus.jsonl).
    """
    out_dir = Path(out_dir)
    status = SearchStatus(sources=list(protocol.sources), rows=[])
    history = _history(protocol, out_dir, status)
    rows = {
        query.id: QueryRow(query_id=query.id, title=query.title)
        for query in protocol.queries.values()
    }
    for query in build_source_queries(protocol):
        entries = history.get((query.query_id, query.source), [])
        rows[query.query_id].cells[query.source] = _cell(query, entries)
    status.has_corpus = records is not None or (out_dir / CORPUS_JSONL).is_file()
    if records is None:
        records = read_jsonl(out_dir / CORPUS_JSONL)
    for record in records:
        _count_record(rows, record)
    status.rows = list(rows.values())
    return status


def found_by_queries(record: Dict[str, Any]) -> "set[str]":
    """The queries whose searches found a record."""
    return {
        str(found.get("query_id"))
        for found in record.get("found_by") or []
        if isinstance(found, dict) and found.get("query_id")
    }


def _history(
    protocol: Protocol, out_dir: Path, status: SearchStatus
) -> Dict[Tuple[str, str], List[Tuple[str, Dict[str, Any]]]]:
    """Per (query, source): its run.json entry in each search run, oldest first."""
    history: Dict[Tuple[str, str], List[Tuple[str, Dict[str, Any]]]] = {}
    if not (out_dir / "runs").is_dir():
        return history
    for run_dir, meta in _search_runs(out_dir, protocol.id, status.skipped):
        status.runs.append(run_dir.name)
        for entry in meta.get("queries") or []:
            key = (str(entry.get("query_id")), str(entry.get("source")))
            history.setdefault(key, []).append((run_dir.name, entry))
    return history


def _cell(query: SourceQuery, entries: List[Tuple[str, Dict[str, Any]]]) -> Cell:
    """One cell from a search's entries, oldest first."""
    cell = Cell(query_id=query.query_id, source=query.source)
    if not entries:
        return cell
    last = entries[-1][1]
    cell.status = str(last.get("status") or STATUS_OK)
    cell.error = last.get("error")
    good = [(run, e) for run, e in entries if e.get("status") == STATUS_OK]
    if not good:
        return cell
    cell.run_id, entry = good[-1]
    cell.records = int(entry.get("records") or 0)
    if len(good) > 1:
        cell.previous = int(good[-2][1].get("records") or 0)
    cell.edited = _edited(entry, query)
    cell.capped = _capped(entry, cell.records, query)
    cell.available = entry.get("total_available")
    match = entry.get("term_match")
    cell.term_match = dict(match) if isinstance(match, dict) else None
    return cell


def _capped(entry: Dict[str, Any], kept: int, query: SourceQuery) -> bool:
    """Whether the result cap cut the list short (or may have)."""
    if kept < int(entry.get("max_results") or query.max_results):
        return False
    available = entry.get("total_available")
    return available is None or available > kept


def _count_record(rows: Dict[str, QueryRow], record: Dict[str, Any]) -> None:
    """Add one corpus record to the rows of the queries that found it."""
    queries = found_by_queries(record)
    current = furthest(current_decisions(record))
    for query_id in queries:
        row = rows.get(query_id)
        if row is None:  # a query since removed from the protocol
            continue
        row.in_corpus += 1
        row.only += len(queries) == 1
        row.screened += current is not None
        row.included += bool(current and current.get("decision") == INCLUDE)


# --- the command --------------------------------------------------------------


def register_search_status_parser(subparsers: Any) -> None:
    """Add the ``search-status`` command to the CLI."""
    parser = subparsers.add_parser(
        "search-status",
        help="Show what each query returned, per source and in the corpus",
    )
    parser.add_argument("--protocol", required=True, help="Path to protocol.yaml")
    parser.add_argument(
        "--out", required=True, help="The directory given to 'papervisor search --out'"
    )


def run_search_status_command(args: argparse.Namespace) -> int:
    """Run ``papervisor search-status`` and return the process exit code."""
    try:
        protocol = load_protocol(args.protocol)
        status = search_status(protocol, Path(args.out))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(to_text(status))
    return 0


def to_text(status: SearchStatus) -> str:
    """The table as plain text, with its legend."""
    if not status.runs:
        return "No search run yet: run 'papervisor search' first."
    header = ["query", *status.sources, "in corpus", "only this", "included/screened"]
    table = [header] + [_text_row(row, status) for row in status.rows]
    widths = [max(len(line[i]) for line in table) for i in range(len(header))]
    lines = [
        "  ".join(text.ljust(width) for text, width in zip(line, widths)).rstrip()
        for line in table
    ]
    lines += ["", f"Latest of {len(status.runs)} search run(s): {status.runs[-1]}."]
    lines.append(
        "(was N): the count of the run before. *: edited since its last run. "
        "cap: hit the result cap. FAILED: its latest run failed."
    )
    if not status.has_corpus:
        lines.append("No corpus yet: run 'papervisor dedupe' for the last columns.")
    if status.skipped:
        lines.append("Runs skipped: " + ", ".join(status.skipped) + ".")
    return "\n".join(lines)


def _text_row(row: QueryRow, status: SearchStatus) -> List[str]:
    """One query's line."""
    cells = [cell_text(row.cells[source]) for source in status.sources]
    if not status.has_corpus:
        return [row.query_id, *cells, "", "", ""]
    share = "" if row.precision is None else f" ({row.precision:.0%})"
    included = f"{row.included}/{row.screened}{share}"
    return [row.query_id, *cells, str(row.in_corpus), str(row.only), included]


def cell_text(cell: Cell) -> str:
    """One cell: ``13 (was 280) * cap FAILED``."""
    if cell.records is None:
        return "FAILED" if cell.failed else "-"
    text = str(cell.records)
    if cell.changed:
        text += f" (was {cell.previous})"
    marks = [("*", cell.edited), ("cap", cell.capped), ("FAILED", cell.failed)]
    return " ".join([text, *(mark for mark, shown in marks if shown)])
