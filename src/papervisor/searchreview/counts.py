"""How many extra results a suggested term would bring (``--count``).

For a suggestion that adds terms to a block, each query using that block is
counted on OpenAlex as generated now, then with the block plus one term.
The difference is how many more records the term would find, with the
protocol's year and language filters applied. Only counts are asked for
(one record per request), so this is cheap; results are not kept.
"""

import os
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, List, Mapping, Optional, Tuple

from ..identifiers import normalize_title
from ..protocol.loader import _term_problem
from ..protocol.model import OPENALEX, Protocol
from ..protocol.queries import SourceQuery, build_source_queries
from ..search.base import SearchContext
from ..search.http import SearchError, env_secrets, redact
from ..search.openalex import OpenAlexConnector
from .schema import ADD_TERMS, Suggestion

CountFn = Callable[[SourceQuery], int]


@dataclass
class TermCount:
    """One term on one query: results now, and with the term added."""

    query_id: str
    term: str
    base: Optional[int]
    with_term: Optional[int]

    @property
    def extra(self) -> Optional[int]:
        """How many more results the term brings, when both counts are known."""
        if self.base is None or self.with_term is None:
            return None
        return self.with_term - self.base

    def to_dict(self) -> Dict[str, object]:
        """A JSON-ready dict."""
        return {
            "query_id": self.query_id,
            "term": self.term,
            "base": self.base,
            "with_term": self.with_term,
            "extra": self.extra,
        }


@dataclass
class SuggestionCounts:
    """The counts for one suggestion, and what could not be counted."""

    rows: List[TermCount] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        """A JSON-ready dict."""
        return {"rows": [r.to_dict() for r in self.rows], "notes": list(self.notes)}


def openalex_count(env: Optional[Mapping[str, str]] = None) -> CountFn:
    """Count a query's results on OpenAlex, reading one record."""
    connector = OpenAlexConnector()
    context = SearchContext(env=dict(os.environ if env is None else env))

    def count(query: SourceQuery) -> int:
        """The number of results OpenAlex reports for ``query``."""
        for page in connector.search(replace(query, max_results=1), context):
            return int(page.total_available or 0)
        return 0

    return count


def count_terms(
    protocol: Protocol,
    suggestions: List[Suggestion],
    count: CountFn,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, SuggestionCounts]:
    """Counts for every suggestion that adds terms, keyed by suggestion id."""
    counter = _Counter(protocol, count, env_secrets(dict(env or os.environ)))
    return {
        s.id: counter.suggestion(s)
        for s in suggestions
        if s.action == ADD_TERMS and s.terms
    }


class _Counter:
    """Counts queries on OpenAlex, each unchanged query only once."""

    def __init__(
        self, protocol: Protocol, count: CountFn, secrets: "frozenset[str]"
    ) -> None:
        """Count with ``count``; ``secrets`` are removed from error notes."""
        self.protocol = replace(protocol, sources=(OPENALEX,))
        self.count = count
        self.secrets = secrets
        self.bases: Dict[str, Tuple[Optional[int], str]] = {}

    def suggestion(self, suggestion: Suggestion) -> SuggestionCounts:
        """Count each new term of ``suggestion`` on each query using its block."""
        result = SuggestionCounts()
        terms = self.protocol.blocks.get(suggestion.block)
        if terms is None:
            result.notes.append(f"no block named {suggestion.block!r}: not counted")
            return result
        users = [
            q.id for q in self.protocol.queries.values() if suggestion.block in q.blocks
        ]
        if not users:
            result.notes.append(f"no query uses block {suggestion.block!r}")
        known = {normalize_title(term) for term in terms}
        for term in suggestion.terms:
            problem = _term_problem(term)
            if problem or normalize_title(term) in known:
                result.notes.append(
                    f"{term!r} not counted: {problem or 'already in the block'}"
                )
                continue
            for query_id in users:
                result.rows.append(self._row(suggestion.block, term, query_id, result))
        return result

    def _row(
        self, block: str, term: str, query_id: str, result: SuggestionCounts
    ) -> TermCount:
        """Count one query with and without ``term`` in ``block``."""
        base, error = self._base(query_id)
        blocks = dict(self.protocol.blocks)
        blocks[block] = (*blocks[block], term)
        with_term, term_error = self._count(
            replace(self.protocol, blocks=blocks), query_id
        )
        for problem in dict.fromkeys(e for e in (error, term_error) if e):
            result.notes.append(f"{query_id} / {term!r}: count failed: {problem}")
        return TermCount(query_id=query_id, term=term, base=base, with_term=with_term)

    def _base(self, query_id: str) -> Tuple[Optional[int], str]:
        """The query's count as the protocol stands, counted once."""
        if query_id not in self.bases:
            self.bases[query_id] = self._count(self.protocol, query_id)
        return self.bases[query_id]

    def _count(self, protocol: Protocol, query_id: str) -> Tuple[Optional[int], str]:
        """The OpenAlex count of one query, or None and why it failed."""
        # Only this query: another (a raw one) may have no OpenAlex string.
        alone = replace(protocol, queries={query_id: protocol.queries[query_id]})
        (query,) = build_source_queries(alone)
        try:
            return self.count(query), ""
        except (SearchError, ValueError, OSError) as exc:
            return None, redact(f"{type(exc).__name__}: {exc}", self.secrets)
