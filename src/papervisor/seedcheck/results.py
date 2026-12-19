"""The latest search results for each query and source of a protocol.

Each (query, source) pair of the current protocol is one column of the seed
check. Its results are those of the latest search run in which that pair
ended ``ok``: a later run that failed does not hide an earlier good one.
Snowball runs and search reviews are not searches and are ignored; a run
without run.json (interrupted) or from another protocol is skipped and
listed.

A column whose stored query or filters differ from what the protocol
generates now is marked ``stale``: the protocol was edited after that run.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ..dedupe.corpus import read_jsonl, upgrade_record
from ..protocol.model import Protocol
from ..protocol.queries import SourceQuery, build_source_queries
from ..search.runner import STATUS_OK


@dataclass
class Column:
    """One query on one source, with the records its latest good run kept."""

    query_id: str
    source: str
    run_id: Optional[str] = None
    stale: bool = False
    records: List[Dict[str, Any]] = field(default_factory=list)
    total_available: Optional[int] = None
    max_results: int = 0

    @property
    def label(self) -> str:
        """``query/source``, as shown in the report."""
        return f"{self.query_id}/{self.source}"

    @property
    def was_run(self) -> bool:
        """Whether a run searched this pair successfully."""
        return self.run_id is not None

    @property
    def capped(self) -> bool:
        """Whether the result cap cut the list short (or may have)."""
        kept = len(self.records)
        if not self.was_run or kept < self.max_results:
            return False
        return self.total_available is None or self.total_available > kept


@dataclass
class SearchResults:
    """Every column of the check, and the runs that were skipped."""

    columns: List[Column]
    skipped: List[str] = field(default_factory=list)


def latest_results(protocol: Protocol, out_dir: Path) -> SearchResults:
    """Read the latest good search results for every query and source."""
    skipped: List[str] = []
    latest = _latest_entries(protocol, Path(out_dir), skipped)
    columns = [
        _column(query, latest.get((query.query_id, query.source)))
        for query in build_source_queries(protocol)
    ]
    return SearchResults(columns=columns, skipped=skipped)


def edited_since_run(protocol: Protocol, out_dir: Path) -> Tuple[int, int]:
    """How many searches the protocol changed since they last ran, of those run.

    Read from each run's run.json alone; no record is read.
    """
    if not (Path(out_dir) / "runs").is_dir():
        return 0, 0
    latest = _latest_entries(protocol, Path(out_dir), [])
    ran = [
        (query, latest[(query.query_id, query.source)][1])
        for query in build_source_queries(protocol)
        if (query.query_id, query.source) in latest
    ]
    return sum(_edited(entry, query) for query, entry in ran), len(ran)


def _latest_entries(
    protocol: Protocol, out_dir: Path, skipped: List[str]
) -> Dict[Tuple[str, str], Tuple[Path, Dict[str, Any]]]:
    """Per (query, source): the run.json entry of its latest good run, and the run."""
    latest: Dict[Tuple[str, str], Tuple[Path, Dict[str, Any]]] = {}
    for run_dir, meta in _search_runs(out_dir, protocol.id, skipped):
        for entry in meta.get("queries") or []:
            if entry.get("status") == STATUS_OK:
                key = (str(entry.get("query_id")), str(entry.get("source")))
                latest[key] = (run_dir, entry)
    return latest


def _edited(entry: Dict[str, Any], query: SourceQuery) -> bool:
    """Whether the protocol now generates another query or other filters."""
    return entry.get("query") != query.query or dict(
        entry.get("filters") or {}
    ) != dict(query.filters)


def _search_runs(
    out_dir: Path, protocol_id: str, skipped: List[str]
) -> Iterator[Tuple[Path, Dict[str, Any]]]:
    """Yield each complete search run of the protocol, oldest first."""
    for run_dir in sorted((out_dir / "runs").glob("*")):
        if not run_dir.is_dir():
            continue
        run_json = run_dir / "run.json"
        if not run_json.is_file():
            skipped.append(f"{run_dir.name} (no run.json: interrupted)")
            continue
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        if meta.get("kind") is not None:  # snowball, search review: not searches
            continue
        run_protocol = (meta.get("protocol") or {}).get("id")
        if run_protocol != protocol_id:
            skipped.append(f"{run_dir.name} (protocol {run_protocol!r})")
            continue
        yield run_dir, meta


def _column(
    query: SourceQuery, latest: Optional[Tuple[Path, Dict[str, Any]]]
) -> Column:
    """Build the column for ``query`` from its latest good run, if any."""
    column = Column(
        query_id=query.query_id, source=query.source, max_results=query.max_results
    )
    if latest is None:
        return column
    run_dir, entry = latest
    path = run_dir / query.source / query.query_id / "records.jsonl"
    column.run_id = run_dir.name
    column.records = [upgrade_record(record) for record in read_jsonl(path)]
    column.total_available = entry.get("total_available")
    column.max_results = int(entry.get("max_results") or query.max_results)
    column.stale = _edited(entry, query)
    return column
