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
    BORDERLINE,
    FULL_TEXT,
    INCLUDE,
    STAGES,
    TITLE_ABSTRACT,
    current_decisions,
    furthest,
)
from ..dedupe.corpus import CORPUS_JSONL, corpus_lock, read_jsonl
from ..fulltext.files import resolve_inside
from ..llmscreen.agreement import (
    compare,
    disagreeing_stages,
    disagrees,
    has_llm_answer,
    llm_answer,
    person_decision,
)
from ..protocol.loader import load_protocol
from ..protocol.model import Protocol
from ..searchstatus import found_by_queries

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
class Found:
    """A filter on who found a record: a query, a source, a run, or all at once.

    One search (a query on a source in a run) must match everything given.
    With ``only``, the record must have been found by ``query`` and by no
    other query: what that query alone adds.
    """

    query: str = ""
    source: str = ""
    only: bool = False
    run: str = ""

    def __bool__(self) -> bool:
        """Whether the filter asks for anything."""
        return bool(self.query or self.source or self.run)

    def by(self, record: Dict[str, Any]) -> bool:
        """Whether a search matching the filter found ``record``."""
        if not self:
            return True
        if self.only and self.query and found_by_queries(record) != {self.query}:
            return False
        return any(
            isinstance(entry, dict)
            and self.query in ("", entry.get("query_id"))
            and self.source in ("", entry.get("source"))
            and self.run in ("", entry.get("run"))
            for entry in record.get("found_by") or []
        )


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

    def reload_protocol(self) -> None:
        """Read the protocol file again, after it was changed.

        Raises:
            ProtocolError: if the file is not a valid protocol as it is now;
                the protocol read before stays in use.
        """
        self.protocol = load_protocol(self.protocol_path)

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
            "agreement": [
                agreement
                for agreement in (
                    compare(records, stage, self._criteria_version())
                    for stage in STAGES
                )
                if agreement.compared
            ],
        }

    def _criteria_version(self) -> Optional[str]:
        """The criteria LLM answers must match to be compared, if any."""
        criteria = self.protocol.criteria
        return criteria.version if criteria else None

    def llm_screened(self) -> bool:
        """Whether an LLM has answered for any record (``papervisor screen``)."""
        return any(has_llm_answer(record) for record in self.records())

    def listed(
        self, show: str = "all", query: str = "", found: Optional["Found"] = None
    ) -> List[Dict[str, Any]]:
        """Records matching a list filter, a text search and who found them.

        The three combine: "to screen, found only by q3" is one list.
        """
        words = query.lower().split()
        found = found or Found()
        return [
            record
            for record in self.records()
            if _shown(record, show) and _matches(record, words) and found.by(record)
        ]

    def next_to_screen(
        self, after: str, stage: str = TITLE_ABSTRACT
    ) -> Optional[Dict[str, Any]]:
        """The first record awaiting a decision at ``stage`` after ``after``.

        At title/abstract, a record with no decision; at full text, one
        included or borderline at title/abstract with no full-text decision
        yet, whose full text is there to decide on. The search wraps round to
        the start of the corpus.
        """
        snapshot = self.snapshot()
        records = snapshot.records
        start = snapshot.index.get(after, -1) + 1
        for record in records[start:] + records[:start]:
            if record["record_id"] != after and self._awaits(record, stage):
                return record
        return None

    def _awaits(self, record: Dict[str, Any], stage: str) -> bool:
        """Whether ``record`` awaits a decision that can be made at ``stage``."""
        if stage != FULL_TEXT:
            return _awaits_screening(record)
        return _awaits_full_text(record) and has_pdf(record, self.out_dir)

    def waiting_for_full_text(self) -> int:
        """Records awaiting a full-text decision whose full text is not there."""
        return sum(
            _awaits_full_text(record) and not has_pdf(record, self.out_dir)
            for record in self.records()
        )

    def sources_found(self) -> List[str]:
        """The sources that found a record in the corpus: the protocol's first."""
        found = {
            str(entry["source"])
            for record in self.records()
            for entry in record.get("found_by") or []
            if isinstance(entry, dict) and entry.get("source")
        }
        listed = [source for source in self.protocol.sources if source in found]
        return listed + sorted(found - set(listed))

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
    pdf = has_pdf(record, out_dir)
    return [
        stage
        for stage in STAGES
        if stage != FULL_TEXT or pdf or FULL_TEXT in current_decisions(record)
    ]


def has_pdf(record: Dict[str, Any], out_dir: Path) -> bool:
    """Whether the record's PDF is in the review's full-text folder."""
    return resolve_inside(out_dir, record.get("fulltext_path")) is not None


def current_decision(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The record's current decision, at the furthest stage it reached.

    Resolved from the history and the ``screen_*`` fields together, as on
    the record page and in PRISMA, not from the fields alone.
    """
    return furthest(current_decisions(record))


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


def _awaits_screening(record: Dict[str, Any]) -> bool:
    """Whether a record has no decision yet, at any stage."""
    return _shown(record, "to_screen")


def _awaits_full_text(record: Dict[str, Any]) -> bool:
    """Whether a record passed title/abstract and has no full-text decision."""
    decisions = current_decisions(record)
    passed = decisions.get(TITLE_ABSTRACT, {}).get("decision") in (INCLUDE, BORDERLINE)
    return passed and FULL_TEXT not in decisions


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
    "Found",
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
