"""``papervisor screen``: an LLM screens records as a second screener.

Titles and abstracts by default; with ``--stage full_text``, the extracted
full texts (see :mod:`.fulltext`), which go to an online model only when
the person allows it.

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
lock, so a stopped run loses little and a rerun skips what is answered. Each
answer keeps a fingerprint of the text it was given: when that text changes
(an abstract found later, a reworded question) the record is asked again.

At full text, responses.jsonl keeps the text by reference (its path, hash
and what was cut), not a second copy, and each answer its quotes as
checked.
"""

import hashlib
import json
import threading
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .. import __version__
from ..corpus.decisions import load_corpus, record_index
from ..corpus.screening import (
    EXCLUDE,
    FULL_TEXT,
    TITLE_ABSTRACT,
    current_decisions,
)
from ..dedupe.corpus import atomic_write, corpus_lock, write_corpus
from ..llm import DEFAULT_MODEL, LLMClient, LLMError, LLMRequest
from ..protocol.model import Protocol
from ..protocol.queries import run_metadata
from ..runkinds import LLM_SCREENING
from ..search.runner import new_run_dir
from . import fulltext
from .fulltext import FULLTEXT_PROMPT_VERSION, FULLTEXT_SCHEMA, FullText, NotScreened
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
NO_REMOTE_FULLTEXT = (
    "full texts are sent to an online model only with --allow-remote-fulltext: "
    "a publisher's licence may not allow it, even for a paper you may read"
)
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
    allow_remote_fulltext: bool = False

    @property
    def prompt_version(self) -> str:
        """The version of the stage's prompt, kept with every answer."""
        return FULLTEXT_PROMPT_VERSION if self.stage == FULL_TEXT else PROMPT_VERSION


@dataclass
class Selection:
    """The records to screen, and how many were answered already.

    ``not_screened`` maps the records that should be screened and cannot be
    to the reason (full text only): they are listed, never excluded.
    """

    todo: List[Dict[str, Any]]
    screenable: int
    answered_before: int
    not_screened: Dict[str, str] = field(default_factory=dict)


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
    flagged: List[str] = field(default_factory=list)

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
            "not_screened": dict(self.selection.not_screened),
            "flagged": list(self.flagged),
        }


def plan_screening(
    protocol: Protocol, out_dir: Path, settings: ScreenSettings
) -> Selection:
    """The records a run would screen; ScreeningError without criteria."""
    if not protocol.criteria:
        raise ScreeningError(NO_CRITERIA)
    return select_records(load_corpus(Path(out_dir)), protocol, settings, Path(out_dir))


def select_records(
    records: List[Dict[str, Any]],
    protocol: Protocol,
    settings: ScreenSettings,
    out_dir: Optional[Path] = None,
) -> Selection:
    """Records found by a search or snowballing, not yet answered.

    An answer counts as given when it was made at this stage by the same
    model, from the same text (prompt, criteria and record, as fingerprinted
    by ``input_fingerprint``); ``redo`` asks again anyway.

    At full text (``out_dir`` is then needed, to read the texts) the records
    are those not excluded at title/abstract that have an extracted text.
    One included or borderline there whose text cannot be sent is listed in
    ``not_screened``.
    """
    found = [r for r in records if r.get("found_by") or r.get("snowball")]
    not_screened: Dict[str, str] = {}
    screenable, todo = [], []
    for record in found:
        if settings.stage == FULL_TEXT and not _at_full_text(record):
            continue
        try:
            request, _ = _prepare(protocol, record, settings, out_dir)
        except NotScreened as exc:
            if exc.reason != fulltext.NO_TEXT or _passed_title_abstract(record):
                not_screened[record["record_id"]] = exc.reason
            continue
        screenable.append(record)
        if settings.redo or not _answered(record, settings, request):
            todo.append(record)
    answered = len(screenable) - len(todo)
    if settings.limit is not None:
        todo = todo[: settings.limit]
    return Selection(todo, len(screenable), answered, not_screened)


def _at_full_text(record: Dict[str, Any]) -> bool:
    """Whether the record is one to screen at full text.

    Not one excluded at title/abstract. One not decided there counts when it
    has a full text: the browser opens the full-text stage for it too.
    """
    decision = current_decisions(record).get(TITLE_ABSTRACT, {}).get("decision")
    if decision == EXCLUDE:
        return False
    return bool(decision or record.get("fulltext_text_path"))


def _passed_title_abstract(record: Dict[str, Any]) -> bool:
    """Whether the person included the record at title/abstract, or was unsure."""
    decision = current_decisions(record).get(TITLE_ABSTRACT, {}).get("decision")
    return decision is not None and decision != EXCLUDE


def _answered(
    record: Dict[str, Any], settings: ScreenSettings, request: LLMRequest
) -> bool:
    """Whether this model has answered from the text ``request`` would send."""
    entry = (record.get(LLM_SCREEN) or {}).get(settings.stage)
    return (
        isinstance(entry, dict)
        and entry.get("model") == settings.model
        and entry.get("input") == input_fingerprint(request)
    )


def input_fingerprint(request: LLMRequest) -> str:
    """A short hash of the text a request sends: its system prompt and record."""
    text = json.dumps([request.system, request.user], ensure_ascii=False)
    return "i-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def build_request(
    protocol: Protocol,
    record: Dict[str, Any],
    settings: ScreenSettings,
    out_dir: Optional[Path] = None,
) -> LLMRequest:
    """The exact request sent for one record.

    Raises:
        NotScreened: at full text, when the record's text cannot be sent.
    """
    return _prepare(protocol, record, settings, out_dir)[0]


def _prepare(
    protocol: Protocol,
    record: Dict[str, Any],
    settings: ScreenSettings,
    out_dir: Optional[Path],
) -> Tuple[LLMRequest, Optional[FullText]]:
    """The request for one record and, at full text, the text it sends."""
    text: Optional[FullText] = None
    if settings.stage == FULL_TEXT:
        if out_dir is None:
            raise ValueError("the review folder is needed to read full texts")
        text = fulltext.load_text(record, out_dir)
        system = fulltext.system_prompt(protocol)
        user, schema = fulltext.user_content(record, text), FULLTEXT_SCHEMA
    else:
        system, user, schema = (
            system_prompt(protocol),
            user_content(record),
            ANSWER_SCHEMA,
        )
    request = LLMRequest(
        model=settings.model,
        system=system,
        user=user,
        schema=schema,
        effort=settings.effort,
        max_tokens=MAX_TOKENS,
    )
    return request, text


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
    if settings.stage == FULL_TEXT and not settings.allow_remote_fulltext:
        raise ScreeningError(NO_REMOTE_FULLTEXT)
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
        self.seen: Set[Future[Optional[Dict[str, Any]]]] = set()

    def run(self) -> None:
        """Ask in parallel; save the answers whatever stops the run.

        Once stopped, requests not yet sent are dropped, but those already
        sent are waited for and kept: they are paid for. A second Ctrl-C
        stops the wait.
        """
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
                self._stop(futures)
                self._collect(futures, log)
            finally:
                self._stop(futures)
                self._save()

    def _collect(
        self, futures: List[Future[Optional[Dict[str, Any]]]], log: Any
    ) -> None:
        """Log and keep each answer in the order they arrive."""
        for future in as_completed(futures):
            if future in self.seen or future.cancelled():
                continue
            self.seen.add(future)
            line = future.result()
            if line is None:  # not sent: the run is stopping
                continue
            log.write(json.dumps(line, ensure_ascii=False) + "\n")
            log.flush()
            self._keep(line)
            if self.progress is not None:
                self.progress(self.result)
            if not self.halt.is_set() and self._give_up():
                self._stop(futures)

    def _stop(self, futures: List[Future[Optional[Dict[str, Any]]]]) -> None:
        """Send no more requests; those already sent still finish."""
        self.halt.set()
        for future in futures:
            future.cancel()

    def _ask(self, record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Ask about one record; the line for responses.jsonl (None: not sent)."""
        if self.halt.is_set():
            return None
        line: Dict[str, Any] = {"record_id": record["record_id"]}
        try:
            request, text = _prepare(self.protocol, record, self.settings, self.out_dir)
        except NotScreened as exc:  # the text changed since the records were chosen
            line.update(error=f"not screened: {exc}", at=_now())
            return line
        line["input"] = input_fingerprint(request)
        if text is None:
            line.update(user=request.user, title_only=title_only(record))
        else:  # the text itself stays where it is: no second copy
            line.update(user=fulltext.user_header(record), text=text.reference())
        try:
            response = self.client.complete(request)
            line["response"] = response.to_record()
            line["answer"] = self._read(response.text, text)
        except LLMError as exc:
            if exc.response is not None:
                line["response"] = exc.response.to_record()
            line["error"] = str(exc)
        except AnswerError as exc:
            line["error"] = str(exc)
        line["at"] = _now()
        return line

    def _read(self, answer: str, text: Optional[FullText]) -> Dict[str, Any]:
        """The answer as kept: at full text, with its quotes checked."""
        criteria = self.protocol.criteria
        if text is None:
            return asdict(parse_answer(answer, criteria))
        return fulltext.parse_fulltext_answer(answer, criteria, text.pages)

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
        if answer.get("flags"):
            self.result.flagged.append(line["record_id"])
        self.pending[line["record_id"]] = {
            **answer,
            "model": self.settings.model,
            "answered_by": response.get("model"),
            "effort": self.settings.effort,
            "prompt_version": self.settings.prompt_version,
            "criteria_version": self.protocol.criteria.version,
            "input": line["input"],
            "run": self.result.run_id,
            "at": line["at"],
            "title_only": line.get("title_only", False),
            **({"text": line["text"]} if "text" in line else {}),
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
    full_text = settings.stage == FULL_TEXT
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
        "prompt_version": settings.prompt_version,
        "criteria": {
            "version": criteria.version,
            "include": dict(criteria.include),
            "exclude": dict(criteria.exclude),
        },
        "request": {
            "system": (
                fulltext.system_prompt(protocol)
                if full_text
                else system_prompt(protocol)
            ),
            "schema": FULLTEXT_SCHEMA if full_text else ANSWER_SCHEMA,
        },
        "sent_per_record": (
            "title, year, venue and the extracted full text with a mark per "
            "page; responses.jsonl names each text by path and hash"
            if full_text
            else "title, year, venue and abstract (see responses.jsonl)"
        ),
        **(
            {
                "allow_remote_fulltext": settings.allow_remote_fulltext,
                "text_limit_chars": fulltext.MAX_TEXT_CHARS,
            }
            if full_text
            else {}
        ),
    }


def _write_run(run_dir: Path, run: Dict[str, Any]) -> None:
    """Write run.json."""
    with atomic_write(run_dir / "run.json") as handle:
        json.dump(run, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def _now() -> str:
    """The time now, as stored in the run and the corpus."""
    return datetime.now(timezone.utc).isoformat()
