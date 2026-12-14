"""Data model for a review protocol: the run configuration of a review."""

from dataclasses import dataclass, field
from typing import Mapping, Optional

OPENALEX = "openalex"
SEMANTIC_SCHOLAR = "semantic_scholar"
ARXIV = "arxiv"
GSCHOLAR_POP = "gscholar_pop"
SUPPORTED_SOURCES = (OPENALEX, SEMANTIC_SCHOLAR, ARXIV, GSCHOLAR_POP)

DEFAULT_MAX_RESULTS = 1000

FORMAT_PROTOCOL = "protocol"
FORMAT_LEGACY = "legacy_search_queries"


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
    seeds: tuple[Seed, ...] = ()
    validation: tuple[Seed, ...] = ()
    research_questions: Mapping[str, str] = field(default_factory=dict)
    title: Optional[str] = None
    format: str = FORMAT_PROTOCOL

    def max_results_for(self, query_id: str) -> int:
        """Return the result cap for a query: its own, else the protocol's."""
        own = self.queries[query_id].max_results
        return own if own is not None else self.max_results_per_query
