"""Run every protocol query on every source and record the run.

Layout under the output directory (see #30)::

    runs/{run_id}/run.json
    runs/{run_id}/{source}/{query_id}/page_001.json   raw responses, as received
    runs/{run_id}/{source}/{query_id}/page_002.failed.json   one that could not be read
    runs/{run_id}/{source}/{query_id}/records.jsonl   parsed records, one per line

A failing query does not stop the run: its error is recorded in run.json and
the next query starts. Each search's records are checked against the terms
of its query (:mod:`.termmatch`): the figures are in run.json, with a
warning when most records lack the terms. A response that arrived but could not be read is kept
as ``page_NNN.failed.{ext}`` (secrets redacted) and its request is listed with
the others. Deduplication across queries and runs is #33.
"""

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from .. import __version__
from ..progress import (
    QUERY_FINISHED,
    QUERY_PAGE,
    QUERY_STARTED,
    RETRY,
    RUN_STARTED,
    ProgressFn,
    emit,
)
from ..protocol.model import Protocol
from ..protocol.queries import SourceQuery, build_source_queries, run_metadata
from .base import Connector, MissingImportError, SearchContext
from .http import SearchError, env_secrets, redact, redact_bytes, redact_request
from .records import Record
from .termmatch import TermMatch, match_terms, warnings_of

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
    term_match: Optional[TermMatch] = None
    note: Optional[str] = None

    @property
    def label(self) -> str:
        """``q7/openalex``."""
        return f"{self.query.query_id}/{self.query.source}"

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
            "term_match": self.term_match.to_dict() if self.term_match else None,
            "note": self.note,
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

    @property
    def term_warnings(self) -> List[str]:
        """A line per search whose records mostly lack the query's terms."""
        return [
            o.term_match.warning(o.label)
            for o in self.outcomes
            if o.term_match is not None and o.term_match.low
        ]


def run_search(
    protocol: Protocol,
    protocol_path: Path,
    out_dir: Path,
    connector_for: ConnectorFactory,
    sources: Optional[Iterable[str]] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    progress: Optional[ProgressFn] = None,
) -> RunResult:
    """Run the protocol's searches and write the run under ``out_dir/runs``.

    ``progress`` is told when the run folder is created, when each query
    starts on a source, each page it reads, how it ended, and each retry
    after HTTP 429, a server error or a timeout.
    """
    started = now or datetime.now(timezone.utc)
    if sources is not None:
        sources = list(dict.fromkeys(sources))  # --source a --source a runs a once
    # Hash the protocol file now: it may be edited while a long run goes on.
    metadata = run_metadata(protocol, protocol_path, sources)
    run_id, run_dir = new_run_dir(Path(out_dir), started)
    queries = build_source_queries(protocol, sources)
    environment = dict(os.environ if env is None else env)
    connectors = _Connectors(connector_for, progress)
    emit(
        progress,
        RUN_STARTED,
        f"Run {run_id}: {len(queries)} searches, written to {run_dir}",
        run_id=run_id,
        run_dir=str(run_dir),
        total=len(queries),
    )
    job = _Job(protocol, protocol_path, run_dir, run_id, connectors.get, environment)
    outcomes = []
    try:
        for number, query in enumerate(queries, start=1):
            step = _Step(number, len(queries), progress)
            step.started(query)
            outcome = _run_query(query, job, step)
            step.finished(outcome)
            outcomes.append(outcome)
    finally:  # also when interrupted: a connector may outlive this run
        connectors.release()
    _write_run_json(run_dir, run_id, started, metadata, outcomes)
    return RunResult(run_id=run_id, run_dir=run_dir, outcomes=outcomes)


@dataclass(frozen=True)
class _Job:
    """What every query of one run shares."""

    protocol: Protocol
    protocol_path: Path
    run_dir: Path
    run_id: str
    connector_for: ConnectorFactory
    env: Mapping[str, str]


@dataclass(frozen=True)
class _Step:
    """One query's place in the run, and how to report on it."""

    number: int
    total: int
    progress: Optional[ProgressFn]

    def _data(self, query: SourceQuery) -> Dict[str, Any]:
        """What every event of this query says about it."""
        return {
            "source": query.source,
            "query_id": query.query_id,
            "number": self.number,
            "total": self.total,
        }

    def _label(self, query: SourceQuery) -> str:
        """``[3/21] openalex q3``."""
        return f"[{self.number}/{self.total}] {query.source} {query.query_id}"

    def started(self, query: SourceQuery) -> None:
        """The query is about to be sent."""
        emit(
            self.progress,
            QUERY_STARTED,
            f"{self._label(query)} ...",
            **self._data(query),
        )

    def page(self, outcome: QueryOutcome, records: int) -> None:
        """One more page of the query's results was read."""
        query = outcome.query
        emit(
            self.progress,
            QUERY_PAGE,
            f"{self._label(query)} ... page {outcome.pages}, {records} records",
            detail=True,
            **self._data(query),
            page=outcome.pages,
            records=min(records, query.max_results),
            total_available=outcome.total_available,
            max_results=query.max_results,
        )

    def finished(self, outcome: QueryOutcome) -> None:
        """The query ended: with records, or with an error."""
        query = outcome.query
        pages = "1 page" if outcome.pages == 1 else f"{outcome.pages} pages"
        line = f"{self._label(query)} ... {outcome.records} records ({pages})"
        if outcome.status != STATUS_OK:
            line += f"  [{outcome.status}] {outcome.error}"
        emit(
            self.progress,
            QUERY_FINISHED,
            line,
            **self._data(query),
            status=outcome.status,
            records=outcome.records,
            pages=outcome.pages,
            total_available=outcome.total_available,
            error=outcome.error,
            note=outcome.note,
            term_match=outcome.term_match.to_dict() if outcome.term_match else None,
        )


class _Connectors:
    """One connector per source for a run, so rate limits hold across queries.

    While the run lasts, each connector's HTTP client reports its retries to
    the run's ``progress``. :meth:`release` gives every client back the hook
    it had, so a connector used again later (another run, with or without
    progress) does not keep reporting to this one.
    """

    def __init__(
        self, connector_for: ConnectorFactory, progress: Optional[ProgressFn]
    ) -> None:
        """Create connectors with ``connector_for``, as they are asked for."""
        self.connector_for = connector_for
        self.progress = progress
        self.cache: Dict[str, Connector] = {}
        self.hooked: List[Tuple[Any, Any]] = []

    def get(self, source: str) -> Connector:
        """Return the run's connector for ``source``, creating it once."""
        if source not in self.cache:
            self.cache[source] = self.connector_for(source)
            self._report_retries(self.cache[source], source)
        return self.cache[source]

    def release(self) -> None:
        """Put back the retry hook each client had before the run."""
        while self.hooked:
            client, previous = self.hooked.pop()
            client.on_retry = previous

    def _report_retries(self, connector: Connector, source: str) -> None:
        """Send the retries of ``connector``'s HTTP client to ``progress``.

        A connector without one (an import from a file) has nothing to retry.
        """
        client = getattr(connector, "client", None)
        progress = self.progress
        if progress is None or client is None or not hasattr(client, "on_retry"):
            return

        def retrying(problem: str, wait: float) -> None:
            """Say what failed and how long the client waits."""
            emit(
                progress,
                RETRY,
                f"  {source}: {problem}, retrying in {wait:.0f} s",
                source=source,
                problem=problem,
                wait=wait,
            )

        self.hooked.append((client, client.on_retry))
        client.on_retry = retrying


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


def _run_query(query: SourceQuery, job: _Job, step: _Step) -> QueryOutcome:
    """Run one query on one source, saving raw pages and records."""
    env, run_id = job.env, job.run_id
    outcome = QueryOutcome(query=query)
    query_dir = job.run_dir / query.source / query.query_id
    query_dir.mkdir(parents=True, exist_ok=True)
    context = SearchContext(
        env=env,
        protocol_dir=Path(job.protocol_path).resolve().parent,
        pop_csv=job.protocol.queries[query.query_id].pop_csv,
    )
    records: List[Record] = []
    try:
        for page in job.connector_for(query.source).search(query, context):
            outcome.pages += 1
            _write_bytes(
                query_dir / f"page_{outcome.pages:03d}.{page.raw_ext}", page.raw
            )
            outcome.requests.append(page.request)
            outcome.total_available = page.total_available
            outcome.note = page.note or outcome.note
            records.extend(page.records)
            step.page(outcome, len(records))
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
    if outcome.status == STATUS_OK:
        outcome.term_match = match_terms(_blocks_of(job.protocol, query), kept)
    return outcome


def _blocks_of(protocol: Protocol, query: SourceQuery) -> Dict[str, List[str]]:
    """The blocks a query ANDs, each with its terms (none for a raw query)."""
    return {
        name: list(protocol.blocks[name])
        for name in protocol.queries[query.query_id].blocks
    }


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
        "term_warnings": warnings_of(metadata["queries"]),
    }
    # Written whole or not at all: an interrupt while writing must not leave
    # half a run.json, which would stop 'dedupe' instead of being skipped.
    partial = run_dir / "run.json.tmp"
    try:
        with open(partial, "w", encoding="utf-8") as handle:
            json.dump(run, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(partial, run_dir / "run.json")
    finally:
        partial.unlink(missing_ok=True)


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
