"""Why a known paper was missed by every search, where that can be told.

- **Blocks:** a query ANDs its blocks, so a block none of whose terms is in
  the paper's title or abstract rules the paper out. Terms are matched as
  whole words after the same normalisation as titles (lowercase, accents and
  punctuation removed). Sources also match word stems, so this is a strict
  check: a block reported here may still have matched on a source.
- **Filters:** a year outside ``year_from``-``year_to``; a language other
  than ``language`` (only OpenAlex filters by language).
- **Result cap:** a query and source that returned as many records as the
  cap allowed may have ranked the paper below it.
- **Indexing:** a source that does not find the paper by DOI or title.

Anything else is reported as unknown: a source's indexing or ranking.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..identifiers import normalize_title
from ..protocol.model import ARXIV, OPENALEX, Protocol

BLOCK, YEAR, LANGUAGE, CAP, NOT_INDEXED, RAW, NO_TEXT, UNKNOWN = (
    "block",
    "year",
    "language",
    "cap",
    "not_indexed",
    "raw_query",
    "no_text",
    "unknown",
)
# Reasons that rule a paper out; the others only make a miss possible.
DEFINITE = frozenset({BLOCK, YEAR, LANGUAGE, NOT_INDEXED})


@dataclass
class Metadata:
    """What is known about a missed paper, and where it came from."""

    title: Optional[str] = None
    abstract: Optional[str] = None
    year: Optional[int] = None
    language: Optional[str] = None
    origins: List[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        """The title and abstract, normalised for term matching."""
        return normalize_title(f"{self.title or ''} {self.abstract or ''}")


@dataclass
class Reason:
    """One cause of a miss; ``scope`` names the queries or sources it concerns."""

    kind: str
    text: str
    scope: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        """A JSON-ready dict."""
        return {"kind": self.kind, "text": self.text, "scope": list(self.scope)}


def term_in(term: str, text: str) -> bool:
    """Whether ``term`` occurs in normalised ``text`` as whole words."""
    words = normalize_title(term)
    return bool(words) and f" {words} " in f" {text} "


def explain(
    protocol: Protocol,
    meta: Metadata,
    indexed: Dict[str, bool],
    capped: List[str],
) -> List[Reason]:
    """Every reason that can be told for a paper no search found.

    ``indexed`` maps the sources looked up to whether they have the paper;
    ``capped`` lists the ``query/source`` columns that hit their cap.
    """
    reasons = _block_reasons(protocol, meta)
    reasons += _filter_reasons(protocol, meta)
    reasons += [
        Reason(NOT_INDEXED, f"not found on {source} by DOI or title", [source])
        for source, found in indexed.items()
        if not found
    ]
    if capped:
        reasons.append(
            Reason(CAP, "result cap reached: the paper may rank below it", capped)
        )
    if not any(reason.kind in DEFINITE for reason in reasons):
        reasons.append(
            Reason(UNKNOWN, "cause unknown: a source's indexing or ranking, perhaps")
        )
    return reasons


def _block_reasons(protocol: Protocol, meta: Metadata) -> List[Reason]:
    """The blocks with no term in the title or abstract, per query."""
    raw = [q.id for q in protocol.queries.values() if q.raw]
    reasons = (
        [Reason(RAW, "raw queries: their terms cannot be checked", raw)] if raw else []
    )
    text = meta.text
    if not text:
        if len(raw) < len(protocol.queries):
            reasons.append(
                Reason(NO_TEXT, "no title or abstract known: blocks not checked")
            )
        return reasons
    where = "title or abstract" if meta.abstract else "title (no abstract known)"
    for block, terms in protocol.blocks.items():
        users = [q.id for q in protocol.queries.values() if block in q.blocks]
        if users and not any(term_in(term, text) for term in terms):
            message = f"block '{block}': none of its terms is in the {where}"
            reasons.append(Reason(BLOCK, message, users))
    return reasons


def _filter_reasons(protocol: Protocol, meta: Metadata) -> List[Reason]:
    """A year outside the range, or a language other than the protocol's."""
    reasons = []
    year_problem = _year_problem(protocol, meta.year)
    if year_problem:
        if ARXIV in protocol.sources:
            year_problem += " (arXiv filters by submission date)"
        reasons.append(Reason(YEAR, year_problem, list(protocol.sources)))
    wanted = protocol.language
    if wanted and meta.language and meta.language != wanted:
        if OPENALEX in protocol.sources:
            message = f"language '{meta.language}' is not '{wanted}'"
            reasons.append(Reason(LANGUAGE, message, [OPENALEX]))
    return reasons


def _year_problem(protocol: Protocol, year: Optional[int]) -> str:
    """Why ``year`` is outside the protocol's range, or ''."""
    if year is None:
        return ""
    if protocol.year_from is not None and year < protocol.year_from:
        return f"year {year} is before year_from {protocol.year_from}"
    if protocol.year_to is not None and year > protocol.year_to:
        return f"year {year} is after year_to {protocol.year_to}"
    return ""
