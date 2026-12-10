"""One review's corpus, as the web UI reads and changes it.

The web UI holds no state of its own: every page reads ``corpus.jsonl``
(re-read whenever the file changes, so CLI commands show up at once), and
every decision is written through the same path as ``import-decisions``,
holding the corpus lock, with ``prisma.json`` recomputed after it.
"""

import os
from dataclasses import dataclass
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
from ..corpus.screening import FULL_TEXT, STAGES, current_decisions
from ..dedupe.corpus import CORPUS_JSONL, corpus_lock, read_jsonl
from ..protocol.loader import load_protocol
from ..protocol.model import Protocol

WEB_SOURCE = "web"
DEFAULT_REVIEWER = "web"

# List filters: what a record's current decisions must look like.
FILTERS = ("all", "to_screen", "include", "exclude", "borderline")


@dataclass(frozen=True)
class Decision:
    """One decision made in the browser."""

    record_id: str
    stage: str
    decision: str
    criterion: str = ""
    reason: str = ""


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
        self._records: List[Dict[str, Any]] = []
        self._index: Dict[str, int] = {}
        self._version: Optional[Tuple[int, int]] = None

    @property
    def corpus_path(self) -> Path:
        """Where the corpus is."""
        return self.out_dir / CORPUS_JSONL

    def has_corpus(self) -> bool:
        """Whether ``papervisor dedupe`` has written a corpus yet."""
        return self.corpus_path.is_file()

    def records(self) -> List[Dict[str, Any]]:
        """The corpus records, re-read when the file changed."""
        try:
            stat = os.stat(self.corpus_path)
        except FileNotFoundError:
            self._records, self._index, self._version = [], {}, None
            return self._records
        version = (stat.st_mtime_ns, stat.st_size)
        if version != self._version:
            self._records = read_jsonl(self.corpus_path)
            self._index = record_index(self._records)
            self._version = version
        return self._records

    def find(self, record_id: str) -> Optional[Dict[str, Any]]:
        """The record with this id, or with it among its ``aliases``."""
        records = self.records()
        position = self._index.get(record_id)
        return None if position is None else records[position]

    def prisma(self) -> Dict[str, Any]:
        """PRISMA counts for the corpus as it is now."""
        return compute_prisma(self.records())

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
        records = self.records()
        start = self._index.get(after, -1) + 1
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


def stages_open(record: Dict[str, Any]) -> List[str]:
    """Stages a decision can be made at: full text once the text is there."""
    return [
        stage
        for stage in STAGES
        if stage != FULL_TEXT
        or record.get("fulltext_path")
        or FULL_TEXT in current_decisions(record)
    ]


def _shown(record: Dict[str, Any], show: str) -> bool:
    """Whether a record passes a list filter (on its current decision)."""
    if show == "to_screen":
        return not current_decisions(record)
    if show in ("include", "exclude", "borderline"):
        return record.get("screen_decision") == show
    return True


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
    "stages_open",
]
