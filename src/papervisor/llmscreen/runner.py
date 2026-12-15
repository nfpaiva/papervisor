"""``papervisor screen``: an LLM screens titles and abstracts as a second screener.

The LLM never decides a record (#49). Its answer goes into the record's
``llm_screen`` field, keyed by stage, which PRISMA, the decision fields and
"to screen" ignore; the person's decisions stay the only ones. Each run is a
run folder, as a search is::

    runs/{run_id}/run.json          kind "llm_screening": protocol identity,
                                    model, effort, prompt and criteria versions,
                                    the system prompt, counts and token usage
    runs/{run_id}/responses.jsonl   per record: the text sent, the answer as
                                    received, the answer read or the error

A rerun can give other answers, so responses.jsonl is the record of what
was answered. Answers reach the corpus every few records, under the corpus
lock, so a stopped run loses little and a rerun skips what is answered.
"""

import json
import threading
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .. import __version__
from ..corpus.decisions import load_corpus, record_index
from ..corpus.screening import TITLE_ABSTRACT
from ..dedupe.corpus import atomic_write, corpus_lock, write_corpus
from ..llm import DEFAULT_MODEL, LLMClient, LLMError, LLMRequest
from ..protocol.model import Protocol
from ..protocol.queries import run_metadata
from ..runkinds import LLM_SCREENING
from ..search.runner import new_run_dir
from .prompt import PROMPT_VERSION, system_prompt, title_only, user_content
from .schema import ANSWER_SCHEMA, AnswerError, parse_answer

LLM_SCREEN = "llm_screen"
RESPONSES = "responses.jsonl"
DEFAULT_EFFORT = "low"
DEFAULT_WORKERS = 4
MAX_TOKENS = 16_000
SAVE_EVERY = 25
# Failures before any answer: no credentials, a wrong model name...
GIVE_UP_AFTER = 5
NO_CRITERIA = (
    "the protocol has no 'criteria': add the inclusion and exclusion criteria "
    "with their codes (see examples/protocol.example.yaml)"
)


class ScreeningError(ValueError):
    """The records cannot be screened; the message says why."""


@dataclass(frozen=True)
class ScreenSettings:
    """How to screen: which model, how hard, how many records at once."""

    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    workers: int = DEFAULT_WORKERS
    limit: Optional[int] = None
    redo: bool = False
    stage: str = TITLE_ABSTRACT


@dataclass
class Selection:
    """The records to screen, and how many were answered already."""

    todo: List[Dict[str, Any]]
    screenable: int
    answered_before: int


@dataclass
class ScreenResult:
    """What a run did."""

    run_id: str
    run_dir: Path
    selection: Selection
    decisions: Counter[str] = field(default_factory=Counter)
    errors: Dict[str, str] = field(default_factory=dict)
    missing: List[str] = field(default_factory=list)
    usage: Counter[str] = field(default_factory=Counter)
    stopped: Optional[str] = None

    @property
    def done(self) -> int:
        """Records with an answer or an error so far."""
        return sum(self.decisions.values()) + len(self.errors)

    def counts(self) -> Dict[str, Any]:
        """The counts kept in run.json."""
        return {
            "screenable": self.selection.screenable,
            "answered_before": self.selection.answered_before,
            "sent": self.done,
            "answered": dict(self.decisions),
            "errors": len(self.errors),
            "not_in_corpus": self.missing,
        }


def plan_screening(
    protocol: Protocol, out_dir: Path, settings: ScreenSettings
) -> Selection:
    """The records a run would screen; ScreeningError without criteria."""
    if not protocol.criteria:
        raise ScreeningError(NO_CRITERIA)
    return select_records(load_corpus(Path(out_dir)), protocol, settings)


def select_records(
    records: List[Dict[str, Any]], protocol: Protocol, settings: ScreenSettings
) -> Selection:
    """Records found by a search or snowballing, not yet answered.

    An answer counts as given when it was made at this stage with the same
    model, prompt version and criteria version; ``redo`` asks again anyway.
    """
    version = protocol.criteria.version
    screenable = [r for r in records if r.get("found_by") or r.get("snowball")]
    todo = [
        r for r in screenable if settings.redo or not _answered(r, settings, version)
    ]
    answered = len(screenable) - len(todo)
    if settings.limit is not None:
        todo = todo[: settings.limit]
    return Selection(todo=todo, screenable=len(screenable), answered_before=answered)


def _answered(record: Dict[str, Any], settings: ScreenSettings, version: str) -> bool:
    """Whether the record has an answer from this model, prompt and criteria."""
    entry = (record.get(LLM_SCREEN) or {}).get(settings.stage)
    return (
        isinstance(entry, dict)
        and entry.get("model") == settings.model
        and entry.get("prompt_version") == PROMPT_VERSION
        and entry.get("criteria_version") == version
    )


def build_request(
    protocol: Protocol, record: Dict[str, Any], settings: ScreenSettings
) -> LLMRequest:
    """The exact request sent for one record."""
    return LLMRequest(
        model=settings.model,
        system=system_prompt(protocol),
        user=user_content(record),
        schema=ANSWER_SCHEMA,
        effort=settings.effort,
        max_tokens=MAX_TOKENS,
    )


def run_screening(
    protocol: Protocol,
    protocol_path: Path,
    out_dir: Path,
    client: LLMClient,
    settings: ScreenSettings = ScreenSettings(),
    now: Optional[datetime] = None,
    progress: Optional[Callable[[ScreenResult], None]] = None,
) -> ScreenResult:
    """Screen the selected records and store each answer in ``llm_screen``.

    run.json is written first (so ``dedupe`` knows the folder holds no
    records) and again at the end, also when the run is stopped.
    """
    out_dir = Path(out_dir)
    selection = plan_screening(protocol, out_dir, settings)
    started = now or datetime.now(timezone.utc)
    run_id, run_dir = new_run_dir(out_dir, started)
    result = ScreenResult(run_id=run_id, run_dir=run_dir, selection=selection)
    run = _run_record(protocol, protocol_path, settings, started, result)
    _write_run(run_dir, run)
    try:
        _Session(protocol, out_dir, client, settings, result, progress).run()
    finally:
        run.update(
            counts=result.counts(),
            usage=dict(result.usage),
            stopped=result.stopped,
            finished_at=_now(),
        )
        _write_run(run_dir, run)
    return result


class _Session:
    """One run: asks for each record and keeps every answer as it arrives."""

    def __init__(
        self,
        protocol: Protocol,
        out_dir: Path,
        client: LLMClient,
        settings: ScreenSettings,
        result: ScreenResult,
        progress: Optional[Callable[[ScreenResult], None]],
    ) -> None:
        """Hold what every answer needs."""
        self.protocol, self.out_dir, self.client = protocol, out_dir, client
        self.settings, self.result, self.progress = settings, result, progress
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.halt = threading.Event()  # set: requests not yet sent are not sent

    def run(self) -> None:
        """Ask in parallel; save the answers whatever stops the run."""
        records = self.result.selection.todo
        log_path = self.result.run_dir / RESPONSES
        with (
            open(log_path, "a", encoding="utf-8") as log,
            ThreadPoolExecutor(max_workers=self.settings.workers) as pool,
        ):
            futures = [pool.submit(self._ask, record) for record in records]
            try:
                self._collect(futures, log)
            except KeyboardInterrupt:
                self.result.stopped = "interrupted"
            finally:
                self.halt.set()
                for future in futures:
                    future.cancel()
                self._save()

    def _collect(
        self, futures: List[Future[Optional[Dict[str, Any]]]], log: Any
    ) -> None:
        """Log and keep each answer in the order they arrive."""
        for future in as_completed(futures):
            line = future.result()
            if line is None:  # not sent: the run is stopping
                continue
            log.write(json.dumps(line, ensure_ascii=False) + "\n")
            log.flush()
            self._keep(line)
            if self.progress is not None:
                self.progress(self.result)
            if self._give_up():
                return

    def _ask(self, record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Ask about one record; the line for responses.jsonl (None: not sent)."""
        if self.halt.is_set():
            return None
        request = build_request(self.protocol, record, self.settings)
        line: Dict[str, Any] = {
            "record_id": record["record_id"],
            "user": request.user,
            "title_only": title_only(record),
        }
        try:
            response = self.client.complete(request)
            line["response"] = response.to_record()
            answer = parse_answer(response.text, self.protocol.criteria)
        except LLMError as exc:
            if exc.response is not None:
                line["response"] = exc.response.to_record()
            line["error"] = str(exc)
        except AnswerError as exc:
            line["error"] = str(exc)
        else:
            line["answer"] = asdict(answer)
        line["at"] = _now()
        return line

    def _keep(self, line: Dict[str, Any]) -> None:
        """Count a line, and queue its answer for the corpus."""
        response = line.get("response") or {}
        for key, value in (response.get("usage") or {}).items():
            if isinstance(value, int) and not isinstance(value, bool):
                self.result.usage[key] += value
        if "error" in line:
            self.result.errors[line["record_id"]] = line["error"]
            return
        answer = line["answer"]
        self.result.decisions[answer["decision"]] += 1
        self.pending[line["record_id"]] = {
            **answer,
            "model": self.settings.model,
            "answered_by": response.get("model"),
            "effort": self.settings.effort,
            "prompt_version": PROMPT_VERSION,
            "criteria_version": self.protocol.criteria.version,
            "run": self.result.run_id,
            "at": line["at"],
            "title_only": line["title_only"],
        }
        if len(self.pending) >= SAVE_EVERY:
            self._save()

    def _give_up(self) -> bool:
        """Stop when the first requests all fail: they would all fail."""
        errors = self.result.errors
        if self.result.decisions or len(errors) < GIVE_UP_AFTER:
            return False
        last = next(reversed(errors.values()))
        self.result.stopped = f"the first {len(errors)} requests failed ({last})"
        self.halt.set()
        return True

    def _save(self) -> None:
        """Write the queued answers into the corpus."""
        if self.pending:
            self.result.missing += save_answers(
                self.out_dir, self.settings.stage, self.pending
            )
            self.pending = {}


def save_answers(
    out_dir: Path, stage: str, answers: Dict[str, Dict[str, Any]]
) -> List[str]:
    """Set ``llm_screen[stage]`` on each record; return ids no longer found.

    The corpus is read and written under its lock, so a decision made in
    the browser meanwhile is kept. Ids resolve through ``aliases``.
    """
    with corpus_lock(out_dir):
        records = load_corpus(out_dir)
        index = record_index(records)
        missing = []
        for record_id, answer in answers.items():
            position = index.get(record_id)
            if position is None:
                missing.append(record_id)
                continue
            record = records[position]
            record[LLM_SCREEN] = {**(record.get(LLM_SCREEN) or {}), stage: answer}
        write_corpus(out_dir, records)
    return missing


def _run_record(
    protocol: Protocol,
    protocol_path: Path,
    settings: ScreenSettings,
    started: datetime,
    result: ScreenResult,
) -> Dict[str, Any]:
    """run.json before any answer: what is asked, of which model."""
    criteria = protocol.criteria
    return {
        "kind": LLM_SCREENING,
        "run_id": result.run_id,
        "papervisor_version": __version__,
        "started_at": started.isoformat(),
        "protocol": run_metadata(protocol, protocol_path, sources=[])["protocol"],
        "stage": settings.stage,
        "model": settings.model,
        "effort": settings.effort,
        "max_tokens": MAX_TOKENS,
        "workers": settings.workers,
        "limit": settings.limit,
        "redo": settings.redo,
        "prompt_version": PROMPT_VERSION,
        "criteria": {
            "version": criteria.version,
            "include": dict(criteria.include),
            "exclude": dict(criteria.exclude),
        },
        "request": {"system": system_prompt(protocol), "schema": ANSWER_SCHEMA},
        "sent_per_record": "title, year, venue and abstract (see responses.jsonl)",
    }


def _write_run(run_dir: Path, run: Dict[str, Any]) -> None:
    """Write run.json."""
    with atomic_write(run_dir / "run.json") as handle:
        json.dump(run, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def _now() -> str:
    """The time now, as stored in the run and the corpus."""
    return datetime.now(timezone.utc).isoformat()
