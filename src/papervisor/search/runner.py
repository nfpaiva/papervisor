"""Run every protocol query on every source and record the run.

Layout under the output directory (see #30)::

    runs/{run_id}/run.json
    runs/{run_id}/{source}/{query_id}/page_001.json   raw responses, as received
    runs/{run_id}/{source}/{query_id}/page_002.failed.json   one that could not be read
    runs/{run_id}/{source}/{query_id}/records.jsonl   parsed records, one per line

A failing query does not stop the run: its error is recorded in run.json and
the next query starts. A response that arrived but could not be read is kept
as ``page_NNN.failed.{ext}`` (secrets redacted) and its request is listed with
the others. Deduplication across queries and runs is #33.
"""

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from .. import __version__
from ..protocol.model import Protocol
from ..protocol.queries import SourceQuery, build_source_queries, run_metadata
from .base import Connector, MissingImportError, SearchContext
from .http import SearchError, env_secrets, redact, redact_bytes, redact_request
from .records import Record

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_MISSING_IMPORT = "missing_import"

ConnectorFactory = Callable[[str], Connector]


@dataclass
class QueryOutcome:
    """What one query returned from one source."""

    query: SourceQuery
    status: str = STATUS_OK
    records: int = 0
    total_available: Optional[int] = None
    pages: int = 0
    error: Optional[str] = None
    requests: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Return the run.json entry: the generated query plus its outcome."""
        return {
            **self.query.to_dict(),
            "status": self.status,
            "records": self.records,
            "total_available": self.total_available,
            "pages": self.pages,
            "error": self.error,
            "requests": self.requests,
        }


@dataclass
class RunResult:
    """Where a run was written and how each query went."""

    run_id: str
    run_dir: Path
    outcomes: List[QueryOutcome]

    @property
    def failed(self) -> List[QueryOutcome]:
        """Queries that ended in an error."""
        return [o for o in self.outcomes if o.status == STATUS_ERROR]


def run_search(
    protocol: Protocol,
    protocol_path: Path,
    out_dir: Path,
    connector_for: ConnectorFactory,
    sources: Optional[Iterable[str]] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
) -> RunResult:
    """Run the protocol's searches and write the run under ``out_dir/runs``."""
    started = now or datetime.now(timezone.utc)
    if sources is not None:
        sources = list(dict.fromkeys(sources))  # --source a --source a runs a once
    # Hash the protocol file now: it may be edited while a long run goes on.
    metadata = run_metadata(protocol, protocol_path, sources)
    run_id, run_dir = new_run_dir(Path(out_dir), started)
    queries = build_source_queries(protocol, sources)
    environment = dict(os.environ if env is None else env)
    connector_for = _one_per_source(connector_for)
    outcomes = [
        _run_query(
            query, protocol, protocol_path, run_dir, run_id, connector_for, environment
        )
        for query in queries
    ]
    _write_run_json(run_dir, run_id, started, metadata, outcomes)
    return RunResult(run_id=run_id, run_dir=run_dir, outcomes=outcomes)


def _one_per_source(connector_for: ConnectorFactory) -> ConnectorFactory:
    """Reuse one connector per source, so rate limits hold across queries."""
    cache: Dict[str, Connector] = {}

    def cached(source: str) -> Connector:
        """Return the run's connector for ``source``, creating it once."""
        if source not in cache:
            cache[source] = connector_for(source)
        return cache[source]

    return cached


def new_run_dir(out_dir: Path, started: datetime) -> "tuple[str, Path]":
    """Create ``runs/{timestamp}``, adding a suffix if it already exists."""
    base = started.strftime("%Y%m%dT%H%M%SZ")
    runs = out_dir / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    run_id, suffix = base, 1
    while True:
        try:
            (runs / run_id).mkdir()  # atomic: a concurrent run gets another name
        except FileExistsError:
            suffix += 1
            run_id = f"{base}-{suffix}"
            continue
        return run_id, runs / run_id


def _run_query(
    query: SourceQuery,
    protocol: Protocol,
    protocol_path: Path,
    run_dir: Path,
    run_id: str,
    connector_for: ConnectorFactory,
    env: Mapping[str, str],
) -> QueryOutcome:
    """Run one query on one source, saving raw pages and records."""
    outcome = QueryOutcome(query=query)
    query_dir = run_dir / query.source / query.query_id
    query_dir.mkdir(parents=True, exist_ok=True)
    context = SearchContext(
        env=env,
        protocol_dir=Path(protocol_path).resolve().parent,
        pop_csv=protocol.queries[query.query_id].pop_csv,
    )
    records: List[Record] = []
    try:
        for page in connector_for(query.source).search(query, context):
            outcome.pages += 1
            _write_bytes(
                query_dir / f"page_{outcome.pages:03d}.{page.raw_ext}", page.raw
            )
            outcome.requests.append(page.request)
            outcome.total_available = page.total_available
            records.extend(page.records)
            if len(records) >= query.max_results:
                break
    except MissingImportError as exc:
        outcome.status, outcome.error = STATUS_MISSING_IMPORT, str(exc)
    except (SearchError, ValueError, OSError) as exc:
        secrets = env_secrets(env)
        outcome.status = STATUS_ERROR
        outcome.error = redact(f"{type(exc).__name__}: {exc}", secrets)
        if isinstance(exc, SearchError) and exc.raw is not None:
            name = f"page_{outcome.pages + 1:03d}.failed.{exc.raw_ext}"
            _write_bytes(query_dir / name, redact_bytes(exc.raw, secrets))
            outcome.requests.append(redact_request(exc.request, secrets))
    kept = records[: query.max_results]
    _write_records(query_dir / "records.jsonl", kept, query, run_id)
    outcome.records = len(kept)
    return outcome


def _write_records(
    path: Path, records: List[Record], query: SourceQuery, run_id: str
) -> None:
    """Write records as JSON lines, each tagged with where it was found."""
    provenance = {"source": query.source, "query_id": query.query_id, "run": run_id}
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            record.found_by = [dict(provenance)]
            handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")


def _write_bytes(path: Path, content: bytes) -> None:
    """Save a raw response exactly as received."""
    path.write_bytes(content)


def _write_run_json(
    run_dir: Path,
    run_id: str,
    started: datetime,
    metadata: Dict[str, Any],
    outcomes: List[QueryOutcome],
) -> None:
    """Write run.json: protocol identity, exact queries, outcomes and counts."""
    metadata = dict(metadata)
    metadata["queries"] = [outcome.to_dict() for outcome in outcomes]
    run = {
        "run_id": run_id,
        "papervisor_version": __version__,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        **metadata,
        "counts": _counts(outcomes),
    }
    with open(run_dir / "run.json", "w", encoding="utf-8") as handle:
        json.dump(run, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def _counts(outcomes: List[QueryOutcome]) -> Dict[str, Any]:
    """Return records found per source and in total, and failed queries."""
    per_source: Dict[str, int] = {}
    for outcome in outcomes:
        per_source[outcome.query.source] = (
            per_source.get(outcome.query.source, 0) + outcome.records
        )
    return {
        "records_per_source": per_source,
        "records_total": sum(per_source.values()),
        "queries_failed": sum(o.status == STATUS_ERROR for o in outcomes),
        "queries_missing_import": sum(
            o.status == STATUS_MISSING_IMPORT for o in outcomes
        ),
    }
