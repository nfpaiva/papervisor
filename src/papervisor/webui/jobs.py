"""The search job of the web UI: search, merge, seed check, in the background (#62).

One job at a time per review. It runs in a thread of the server and calls
the same functions as ``papervisor search``, ``dedupe`` and ``protocol
check-seeds``, with a progress callback (:mod:`papervisor.progress`) that
keeps the job's state for the page to show. The state is in memory, so a
page reload shows the running job, and it is written to ``job.json`` in the
run folder when the job ends.

Stopping ends the job after the request in flight: the run folder is then
left without run.json and ``dedupe`` skips it, as after Ctrl-C on the
command line. A job can be stopped while it searches; once the run is
written, the merge and the seed check finish.
"""

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .. import search
from ..dedupe.corpus import atomic_write, corpus_lock
from ..dedupe.runner import run_dedupe
from ..progress import (
    LOOKUP,
    QUERY_FINISHED,
    QUERY_PAGE,
    QUERY_STARTED,
    RETRY,
    RUN_STARTED,
    ProgressEvent,
)
from ..protocol.model import Protocol
from ..protocol.queries import build_source_queries
from ..search.base import Connector
from ..search.runner import STATUS_OK, RunResult, run_search
from ..seedcheck.lookup import ApiLookup, SeedLookup
from ..seedcheck.report import write_report
from ..seedcheck.runner import SeedCheckError, run_seed_check

WAITING, RUNNING, DONE, FAILED, STOPPED, SKIPPED = (
    "waiting",
    "running",
    "done",
    "failed",
    "stopped",
    "skipped",
)
SEARCH, MERGE, SEEDS = "search", "merge", "seed_check"
STEP_LABELS = {
    SEARCH: "Search",
    MERGE: "Merge into the corpus",
    SEEDS: "Seed check",
}
JOB_JSON = "job.json"
# Events of the search after which a stop takes effect: each follows a
# request, also one that failed (it ends its query without a page).
_STOP_AFTER = frozenset({RUN_STARTED, QUERY_STARTED, QUERY_PAGE, QUERY_FINISHED, RETRY})
MAX_NOTES = 20


class JobRunning(RuntimeError):
    """A job is already running for this review."""


class JobStopped(Exception):
    """Raised inside a running job when the person stopped it."""


@dataclass
class Line:
    """One query on one source, as the job goes."""

    source: str
    query_id: str
    state: str = WAITING
    text: str = "waiting"


@dataclass
class Step:
    """One step of the job and how it went."""

    name: str
    state: str = WAITING
    text: str = ""

    @property
    def label(self) -> str:
        """The step's name for the page."""
        return STEP_LABELS[self.name]


@dataclass
class Job:
    """A search job: its steps, a line per search, and how it ended."""

    sources: List[str]
    lines: Dict[Tuple[str, str], Line]
    started_at: str
    state: str = RUNNING
    steps: List[Step] = field(
        default_factory=lambda: [Step(SEARCH), Step(MERGE), Step(SEEDS)]
    )
    notes: List[str] = field(default_factory=list)
    run_id: str = ""
    run_dir: str = ""
    finished_at: str = ""
    error: str = ""
    stopping: bool = False

    @property
    def running(self) -> bool:
        """Whether the job is still going."""
        return self.state == RUNNING

    @property
    def can_stop(self) -> bool:
        """Whether the job is still searching: only then can it be stopped."""
        return self.running and self.step(SEARCH).state in (WAITING, RUNNING)

    def step(self, name: str) -> Step:
        """The step called ``name``."""
        return next(step for step in self.steps if step.name == name)

    def to_dict(self) -> Dict[str, Any]:
        """The job as written to job.json."""
        return {
            "kind": "web_search_job",
            "state": self.state,
            "sources": self.sources,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "steps": [
                {"name": s.name, "state": s.state, "text": s.text} for s in self.steps
            ],
        }


ConnectorFor = Callable[[str], Connector]
LookupFor = Callable[[Mapping[str, str]], Optional[SeedLookup]]


def _default_connector(source: str) -> Connector:
    """The connector ``papervisor search`` uses for ``source``."""
    return search.default_connector(source)


class JobRunner:
    """Starts, follows and stops the one search job of a review.

    ``store`` gives the protocol and the review folder. ``connector_for``
    and ``lookup_for`` are those of the commands by default; tests give
    fakes. ``background`` False runs the job in the calling thread.
    """

    def __init__(
        self,
        store: Any,
        connector_for: ConnectorFor = _default_connector,
        lookup_for: LookupFor = ApiLookup,
        background: bool = True,
    ) -> None:
        """Start with no job."""
        self.store = store
        self.connector_for = connector_for
        self.lookup_for = lookup_for
        self.background = background
        self.job: Optional[Job] = None
        self.thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def start(self, sources: Optional[List[str]] = None) -> Job:
        """Start a job on ``sources`` (None: all of the protocol's).

        Raises:
            JobRunning: if a job is running; nothing is started.
            ValueError: if the protocol cannot be read or a source is not its.
        """
        with self._lock:
            if self.job is not None and self.job.running:
                raise JobRunning("A search is already running for this review.")
            self.store.reload_protocol()
            protocol: Protocol = self.store.protocol
            queries = build_source_queries(protocol, sources)
            job = Job(
                sources=list(dict.fromkeys(q.source for q in queries)),
                lines={
                    (q.source, q.query_id): Line(q.source, q.query_id) for q in queries
                },
                started_at=_now(),
            )
            self.job = job
        if self.background:
            self.thread = threading.Thread(
                target=self._run, args=(job, protocol), daemon=True
            )
            self.thread.start()
        else:
            self._run(job, protocol)
        return job

    def stop(self) -> bool:
        """Ask the job to stop searching; False if none is searching.

        Once the searches are done the run is complete: the merge and the
        seed check finish, so that what the page says matches the corpus.
        """
        with self._lock:
            if self.job is None or not self.job.can_stop:
                return False
            self.job.stopping = True
            return True

    def wait(self, timeout: Optional[float] = None) -> None:
        """Wait for the running job's thread to end."""
        if self.thread is not None:
            self.thread.join(timeout)

    # --- the job, in its thread ---------------------------------------------

    def _run(self, job: Job, protocol: Protocol) -> None:
        """Run the three steps and record how the job ended."""
        try:
            result = self._search(job, protocol)
            if any(o.status == STATUS_OK for o in result.outcomes):
                self._merge(job, protocol)
                self._seed_check(job, protocol)
            else:
                self._skip(job, "no search ended well")
            state = DONE
        except JobStopped:
            state = STOPPED
            self._skip(job, "the job was stopped")
        except Exception as exc:  # the thread must record any failure
            state = FAILED
            with self._lock:
                job.error = f"{type(exc).__name__}: {exc}"
            self._skip(job, "an earlier step failed")
        with self._lock:
            job.state, job.finished_at = state, _now()
        _write_job(job)

    def _search(self, job: Job, protocol: Protocol) -> RunResult:
        """Step 1: run the searches, as ``papervisor search``."""
        self._set(job, SEARCH, RUNNING, "")
        result = run_search(
            protocol,
            self.store.protocol_path,
            self.store.out_dir,
            self.connector_for,
            sources=job.sources,
            progress=lambda event: self._on_event(job, event),
        )
        with self._lock:  # a stop that came with the last event is too late
            job.stopping = False
        failed = len(result.failed)
        found = sum(o.records for o in result.outcomes)
        text = f"{found} records from {len(result.outcomes)} searches"
        if failed:
            text += f"; {failed} failed"
        self._set(job, SEARCH, DONE, text)
        return result

    def _merge(self, job: Job, protocol: Protocol) -> None:
        """Step 2: merge every run into the corpus, as ``papervisor dedupe``."""
        self._set(job, MERGE, RUNNING, "")
        with corpus_lock(self.store.out_dir):
            result = run_dedupe(protocol.id, self.store.out_dir)
        counts = result.counts
        self._set(
            job,
            MERGE,
            DONE,
            f"corpus {counts['corpus_before']} → {counts['corpus_after']} records "
            f"({counts['new_records']} new, {counts['duplicates_merged']} "
            "duplicates merged)",
        )

    def _seed_check(self, job: Job, protocol: Protocol) -> None:
        """Step 3: check the known papers, as ``protocol check-seeds``."""
        self._set(job, SEEDS, RUNNING, "")
        try:
            check = run_seed_check(
                protocol,
                self.store.out_dir,
                lookup=self.lookup_for(os.environ),
                progress=lambda event: self._on_event(job, event),
            )
        except SeedCheckError as exc:
            self._set(job, SEEDS, SKIPPED, str(exc))
            return
        write_report(check, self.store.out_dir, datetime.now(timezone.utc))
        self._set(
            job, SEEDS, DONE, f"found {check.found} of {len(check.papers)} known papers"
        )

    def _set(self, job: Job, name: str, state: str, text: str) -> None:
        """Set one step's state."""
        with self._lock:
            step = job.step(name)
            step.state, step.text = state, text

    def _skip(self, job: Job, why: str) -> None:
        """Mark the steps not finished as failed (the running one) or skipped."""
        with self._lock:
            for step in job.steps:
                if step.state == RUNNING:
                    step.state = STOPPED if job.stopping else FAILED
                    step.text = job.error or why
                elif step.state == WAITING:
                    step.state, step.text = SKIPPED, f"skipped: {why}"

    def _on_event(self, job: Job, event: ProgressEvent) -> None:
        """Keep a progress event in the job; stop here if asked to."""
        with self._lock:
            _record(job, event)
            stop = job.stopping and event.kind in _STOP_AFTER
        if stop:
            raise JobStopped()


def _record(job: Job, event: ProgressEvent) -> None:
    """Update the job's lines and notes from one event."""
    data = event.data
    if event.kind == RUN_STARTED:
        job.run_id, job.run_dir = str(data["run_id"]), str(data["run_dir"])
        return
    line = job.lines.get((str(data.get("source")), str(data.get("query_id"))))
    if event.kind in (RETRY, LOOKUP):
        job.notes = [*job.notes, event.message.strip()][-MAX_NOTES:]
    elif line is None:
        return
    elif event.kind == QUERY_STARTED:
        line.state, line.text = RUNNING, "running"
    elif event.kind == QUERY_PAGE:
        line.text = _page_text(data)
    elif event.kind == QUERY_FINISHED:
        _finish_line(line, data)


def _page_text(data: Mapping[str, Any]) -> str:
    """``running (page 2, 400 of 1234 records)``."""
    available = data.get("total_available")
    wanted = min(int(available), int(data["max_results"])) if available else None
    of = f" of {wanted}" if wanted else ""
    return f"running (page {data['page']}, {data['records']}{of} records)"


def _finish_line(line: Line, data: Mapping[str, Any]) -> None:
    """Set a line from the event that ends its search."""
    if data.get("status") == STATUS_OK:
        note = f"; {data['note']}" if data.get("note") else ""
        line.state, line.text = DONE, f"done ({data.get('records')} records{note})"
    else:
        line.state = FAILED
        line.text = f"{data.get('status')}: {data.get('error')}"


def _write_job(job: Job) -> None:
    """Keep the job's outcome in its run folder, if it got one."""
    if not job.run_dir or not Path(job.run_dir).is_dir():
        return
    with atomic_write(Path(job.run_dir) / JOB_JSON) as handle:
        json.dump(job.to_dict(), handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def _now() -> str:
    """The time now, as text."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
