"""One review's corpus, as the web UI reads and changes it.

The web UI holds no state of its own: every page reads ``corpus.jsonl``
(re-read whenever the file changes, so CLI commands show up at once), and
every decision is written through the same path as ``import-decisions``,
holding the corpus lock, with ``prisma.json`` recomputed after it.
"""

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..corpus.decisions import (
    DecisionsError,
    ImportResult,
    apply_decisions,
    load_corpus,
    record_index,
    write_import,
)
from ..corpus.prisma import compute_prisma, write_prisma
from ..corpus.screening import (
    EXCLUDE,
    FULL_TEXT,
    STAGES,
    current_decisions,
    furthest,
)
from ..dedupe.corpus import CORPUS_JSONL, corpus_lock, read_jsonl
from ..fulltext.files import resolve_inside
from ..llmscreen.runner import LLM_SCREEN
from ..protocol.loader import load_protocol
from ..protocol.model import Protocol

WEB_SOURCE = "web"
DEFAULT_REVIEWER = "web"

# List filters: what a record's current decisions must look like.
FILTERS = ("all", "to_screen", "include", "exclude", "borderline", "disagree")


@dataclass(frozen=True)
class Decision:
    """One decision made in the browser."""

    record_id: str
    stage: str
    decision: str
    criterion: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Snapshot:
    """The corpus as read once, with its index: replaced whole, never changed.

    A request works on one snapshot, so a corpus rewritten meanwhile (a
    dedupe that moves records) cannot pair one version's index with
    another's records.
    """

    records: List[Dict[str, Any]] = field(default_factory=list)
    index: Dict[str, int] = field(default_factory=dict)
    version: Optional[Tuple[int, int]] = None

    def find(self, record_id: str) -> Optional[Dict[str, Any]]:
        """The record with this id, or with it among its ``aliases``."""
        position = self.index.get(record_id)
        return None if position is None else self.records[position]


class ReviewStore:
    """Reads one review's corpus and records decisions made in the browser."""

    def __init__(
        self, protocol_path: Path, out_dir: Path, reviewer: Optional[str] = None
    ) -> None:
        """Serve the review of ``protocol_path`` whose files are in ``out_dir``."""
        self.protocol_path = Path(protocol_path)
        self.protocol: Protocol = load_protocol(self.protocol_path)
        self.out_dir = Path(out_dir)
        self.reviewer = (reviewer or "").strip() or DEFAULT_REVIEWER
        self._snapshot = Snapshot()
        self._reading = threading.Lock()

    @property
    def corpus_path(self) -> Path:
        """Where the corpus is."""
        return self.out_dir / CORPUS_JSONL

    def has_corpus(self) -> bool:
        """Whether ``papervisor dedupe`` has written a corpus yet."""
        return self.corpus_path.is_file()

    def snapshot(self) -> Snapshot:
        """The corpus as it is now, re-read only when the file changed."""
        with self._reading:  # one request re-reads; the others wait for it
            try:
                stat = os.stat(self.corpus_path)
            except FileNotFoundError:
                self._snapshot = Snapshot()
                return self._snapshot
            version = (stat.st_mtime_ns, stat.st_size)
            if version != self._snapshot.version:
                records = read_jsonl(self.corpus_path)
                self._snapshot = Snapshot(records, record_index(records), version)
            return self._snapshot

    def records(self) -> List[Dict[str, Any]]:
        """The corpus records."""
        return self.snapshot().records

    def find(self, record_id: str) -> Optional[Dict[str, Any]]:
        """The record with this id, or with it among its ``aliases``."""
        return self.snapshot().find(record_id)

    def summary(self) -> Dict[str, Any]:
        """Record count, count per list filter and PRISMA, from one read."""
        records = self.snapshot().records
        return {
            "total": len(records),
            "counts": {
                show: sum(_shown(record, show) for record in records)
                for show in FILTERS
            },
            "prisma": compute_prisma(records),
            "llm_screened": sum(has_llm_answer(record) for record in records),
        }

    def llm_screened(self) -> bool:
        """Whether an LLM has answered for any record (``papervisor screen``)."""
        return any(has_llm_answer(record) for record in self.records())

    def listed(self, show: str = "all", query: str = "") -> List[Dict[str, Any]]:
        """Records matching a list filter and a text search, in corpus order."""
        words = query.lower().split()
        return [
            record
            for record in self.records()
            if _shown(record, show) and _matches(record, words)
        ]

    def next_to_screen(self, after: str) -> Optional[Dict[str, Any]]:
        """The first record without a decision after ``after``, wrapping round."""
        snapshot = self.snapshot()
        records = snapshot.records
        start = snapshot.index.get(after, -1) + 1
        for record in records[start:] + records[:start]:
            if record["record_id"] != after and _shown(record, "to_screen"):
                return record
        return None

    def decide(self, decision: Decision) -> ImportResult:
        """Record a person's decision; raise DecisionsError if it is invalid.

        Read, changed and written under the corpus lock, through the import
        path: the decision is validated, kept in ``screening_history`` with
        ``source: web``, marked ``human_override``, and counted in PRISMA.
        """
        row = {
            "record_id": decision.record_id,
            "screen_stage": decision.stage,
            "screen_decision": decision.decision,
            "screen_criterion": decision.criterion.strip(),
            "screen_reason": decision.reason.strip(),
            "screened_by": self.reviewer,
            "human_override": True,
        }
        with corpus_lock(self.out_dir):
            records = load_corpus(self.out_dir)
            result = apply_decisions(records, [(1, row)], list(row), WEB_SOURCE)
            if result.applied:
                write_import(self.out_dir, result)
                write_prisma(self.out_dir, result.records, self.protocol.id)
        return result


def stages_open(record: Dict[str, Any], out_dir: Path) -> List[str]:
    """Stages a decision can be made at: full text once its PDF is there.

    The PDF must be in the review's full-text folder, not only named in the
    corpus: a path to a file since removed opens nothing.
    """
    has_pdf = resolve_inside(out_dir, record.get("fulltext_path")) is not None
    return [
        stage
        for stage in STAGES
        if stage != FULL_TEXT or has_pdf or FULL_TEXT in current_decisions(record)
    ]


def current_decision(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The record's current decision, at the furthest stage it reached.

    Resolved from the history and the ``screen_*`` fields together, as on
    the record page and in PRISMA, not from the fields alone.
    """
    return furthest(current_decisions(record))


def person_decision(record: Dict[str, Any], stage: str) -> Optional[Dict[str, Any]]:
    """The record's current decision at ``stage``, if a person made it.

    Only a decision marked ``human_override`` counts: one a tool imported
    is not the person's, so it neither reveals the LLM's answer nor makes
    a disagreement.
    """
    current = current_decisions(record).get(stage)
    return current if current is not None and current.get("human_override") else None


def llm_answer(record: Dict[str, Any], stage: str) -> Optional[Dict[str, Any]]:
    """The LLM's answer at ``stage`` (from ``papervisor screen``), if any."""
    answers = record.get(LLM_SCREEN)
    answer = answers.get(stage) if isinstance(answers, dict) else None
    return answer if isinstance(answer, dict) and answer.get("decision") else None


def has_llm_answer(record: Dict[str, Any]) -> bool:
    """Whether the LLM has answered for this record at any stage."""
    return any(llm_answer(record, stage) for stage in STAGES)


def disagrees(record: Dict[str, Any], stage: str) -> bool:
    """Whether the person and the LLM fall on different sides at ``stage``.

    Include and borderline are one side (the record goes on), exclude the
    other: an LLM borderline beside a person's include is not a
    disagreement, an LLM include beside a person's exclude is.
    """
    person = person_decision(record, stage)
    answer = llm_answer(record, stage)
    if person is None or answer is None:
        return False
    return bool((person.get("decision") == EXCLUDE) != (answer["decision"] == EXCLUDE))


def disagreeing_stages(record: Dict[str, Any]) -> List[str]:
    """The stages at which the person and the LLM disagree."""
    return [stage for stage in STAGES if disagrees(record, stage)]


def _shown(record: Dict[str, Any], show: str) -> bool:
    """Whether a record passes a list filter (on its current decision)."""
    if show == "all":
        return True
    if show == "disagree":
        return bool(disagreeing_stages(record))
    current = current_decision(record)
    if show == "to_screen":
        return current is None
    return current is not None and current.get("decision") == show


def _matches(record: Dict[str, Any], words: List[str]) -> bool:
    """Whether every word appears in the title, authors, venue or record id."""
    if not words:
        return True
    text = " ".join(
        [
            str(record.get("title") or ""),
            " ".join(record.get("authors") or []),
            str(record.get("venue") or ""),
            str(record.get("record_id") or ""),
        ]
    ).lower()
    return all(word in text for word in words)


__all__ = [
    "DEFAULT_REVIEWER",
    "Decision",
    "DecisionsError",
    "FILTERS",
    "ReviewStore",
    "Snapshot",
    "current_decision",
    "disagreeing_stages",
    "disagrees",
    "has_llm_answer",
    "llm_answer",
    "person_decision",
    "stages_open",
]
