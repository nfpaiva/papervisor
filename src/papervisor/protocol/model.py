"""Data model for a review protocol: the run configuration of a review."""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Mapping, Optional

OPENALEX = "openalex"
SEMANTIC_SCHOLAR = "semantic_scholar"
ARXIV = "arxiv"
GSCHOLAR_POP = "gscholar_pop"
GSCHOLAR_SERPAPI = "gscholar_serpapi"
SUPPORTED_SOURCES = (
    OPENALEX,
    SEMANTIC_SCHOLAR,
    ARXIV,
    GSCHOLAR_POP,
    GSCHOLAR_SERPAPI,
)
# Sources that charge for each request: the web UI leaves them unticked.
PAID_SOURCES = (GSCHOLAR_SERPAPI,)

DEFAULT_MAX_RESULTS = 1000

FORMAT_PROTOCOL = "protocol"
FORMAT_LEGACY = "legacy_search_queries"


def term_key(term: str) -> str:
    """A search term reduced to tell whether two are the same term.

    Case, spacing and hyphens are ignored (``Call-Center`` is ``call
    center``: the sources match them alike). Other punctuation and accents
    are kept, since ``C++`` and ``C#`` are different terms.
    """
    return " ".join(str(term).replace("-", " ").split()).casefold()


@dataclass(frozen=True)
class Seed:
    """A known publication, given by a DOI or a title (and maybe a year).

    Used for the protocol's ``seeds`` (snowball starting points) and its
    ``validation`` papers (known in advance, for the seed check, #52).
    """

    doi: Optional[str] = None
    title: Optional[str] = None
    year: Optional[int] = None


@dataclass(frozen=True)
class Composition:
    """One search: named blocks AND-ed together, or raw per-source strings.

    Exactly one of ``blocks`` and ``raw`` is set. ``raw`` maps a source to the
    exact query string to send to it; it exists so that queries written by
    hand (such as the legacy Publish or Perish queries) keep working.

    ``pop_csv`` is the Publish or Perish export holding this query's results
    for the ``gscholar_pop`` source, relative to the protocol file.
    """

    id: str
    blocks: tuple[str, ...] = ()
    raw: Mapping[str, str] = field(default_factory=dict)
    rq: tuple[str, ...] = ()
    title: Optional[str] = None
    max_results: Optional[int] = None
    pop_csv: Optional[str] = None


@dataclass(frozen=True)
class Criteria:
    """The eligibility criteria records are screened against (#49).

    Each maps a code (``IC1``, ``EC2``...) to one sentence. The person and
    the LLM screen against the same text, and every LLM answer records
    :attr:`version`, which changes whenever a code or a sentence does.
    """

    include: Mapping[str, str] = field(default_factory=dict)
    exclude: Mapping[str, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        """Whether any criterion is given."""
        return bool(self.include or self.exclude)

    @property
    def codes(self) -> tuple[str, ...]:
        """Every code, inclusion criteria first."""
        return (*self.include, *self.exclude)

    @property
    def version(self) -> str:
        """``c-`` and 8 hex digits of the criteria's SHA-256 (order ignored)."""
        text = json.dumps(
            {"include": dict(self.include), "exclude": dict(self.exclude)},
            sort_keys=True,
            ensure_ascii=False,
        )
        return "c-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


@dataclass(frozen=True)
class Protocol:
    """A validated review protocol."""

    id: str
    version: str
    sources: tuple[str, ...]
    blocks: Mapping[str, tuple[str, ...]]
    queries: Mapping[str, Composition]
    year_from: Optional[int] = None
    year_to: Optional[int] = None
    language: Optional[str] = None
    max_results_per_query: int = DEFAULT_MAX_RESULTS
    max_results_per_source: Mapping[str, int] = field(default_factory=dict)
    seeds: tuple[Seed, ...] = ()
    validation: tuple[Seed, ...] = ()
    research_questions: Mapping[str, str] = field(default_factory=dict)
    criteria: Criteria = field(default_factory=Criteria)
    title: Optional[str] = None
    format: str = FORMAT_PROTOCOL

    def max_results_for(self, query_id: str, source: Optional[str] = None) -> int:
        """Return the result cap for a query: its own, else the protocol's.

        On ``source``, never more than that source's cap in
        ``max_results_per_source`` (for a source that charges per request).
        """
        own = self.queries[query_id].max_results
        cap = own if own is not None else self.max_results_per_query
        source_cap = self.max_results_per_source.get(source) if source else None
        return cap if source_cap is None else min(cap, source_cap)
