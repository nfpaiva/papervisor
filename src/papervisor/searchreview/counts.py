"""How many results a suggestion would bring (``--count``).

For a suggestion that adds terms to a block, each query using that block is
counted on OpenAlex as generated now, then with the block plus one term.
The difference is how many more records the term would find, with the
protocol's year and language filters applied. For a suggestion that adds a
query made of existing blocks, that query is counted (#66). Only counts are
asked for (one record per request), so this is cheap; results are not kept.

A count more than :data:`FAR_ABOVE` times ``max_results_per_query`` is
noted: a search keeps only the first ``max_results_per_query`` records, so
such a query would mostly be cut.
"""

import os
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, List, Mapping, Optional, Tuple

from ..progress import COUNT, ProgressFn, emit
from ..protocol.loader import _term_problem
from ..protocol.model import OPENALEX, Composition, Protocol, term_key
from ..protocol.queries import SourceQuery, build_source_queries
from ..search.base import SearchContext
from ..search.http import SearchError, env_secrets, redact
from ..search.openalex import OpenAlexConnector
from .schema import ADD_QUERY, ADD_TERMS, Suggestion

CountFn = Callable[[SourceQuery], int]
FAR_ABOVE = 10
NEW_QUERY = "new"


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
    """The counts for one suggestion, and what could not be counted.

    ``new_query`` is the count of the query the suggestion adds, if it adds
    one.
    """

    rows: List[TermCount] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    new_query: Optional[int] = None

    def to_dict(self) -> Dict[str, object]:
        """A JSON-ready dict."""
        return {
            "rows": [r.to_dict() for r in self.rows],
            "notes": list(self.notes),
            "new_query": self.new_query,
        }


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
    progress: Optional[ProgressFn] = None,
) -> Dict[str, SuggestionCounts]:
    """Counts for every suggestion that adds terms or a query of existing
    blocks, keyed by suggestion id.

    ``progress`` is told of each count request and its answer.
    """
    counter = _Counter(protocol, count, env_secrets(dict(env or os.environ)))
    counter.progress = progress
    counts = {}
    for suggestion in suggestions:
        if suggestion.action == ADD_TERMS and suggestion.terms:
            counts[suggestion.id] = counter.suggestion(suggestion)
        elif suggestion.action == ADD_QUERY and suggestion.query_blocks:
            counts[suggestion.id] = counter.new_query(suggestion)
    return counts


@dataclass
class BlockTermCount:
    """One term of a block, alone, on OpenAlex: its results, or why not."""

    term: str
    results: Optional[int] = None
    error: str = ""


def count_block_terms(
    protocol: Protocol,
    block: str,
    count: CountFn,
    env: Optional[Mapping[str, str]] = None,
    progress: Optional[ProgressFn] = None,
) -> List[BlockTermCount]:
    """How many results each term of ``block`` has on OpenAlex, on its own.

    Each term is searched alone, under the protocol's year range and
    language: what the term would bring by itself, before any other block
    narrows it. One request per term; ``progress`` is told of each.

    Raises:
        ValueError: if the protocol has no such block.
    """
    if block not in protocol.blocks:
        raise ValueError(f"the protocol has no block {block!r}")
    secrets = env_secrets(dict(env or os.environ))
    counts = []
    for number, term in enumerate(protocol.blocks[block], start=1):
        alone = replace(
            protocol,
            sources=(OPENALEX,),
            blocks={block: (term,)},
            queries={"term": Composition(id="term", blocks=(block,))},
        )
        (query,) = build_source_queries(alone)
        row = BlockTermCount(term)
        try:
            row.results = count(query)
        except (SearchError, ValueError, OSError) as exc:
            row.error = redact(f"{type(exc).__name__}: {exc}", secrets)
        answer = f"failed: {row.error}" if row.error else f"{row.results} results"
        emit(
            progress,
            COUNT,
            f"  count {number}: {term!r} alone ... {answer}",
            number=number,
            term=term,
            results=row.results,
            error=row.error or None,
        )
        counts.append(row)
    return counts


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
        self.progress: Optional[ProgressFn] = None
        self.requests = 0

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
        known = {term_key(term) for term in terms}
        for term in suggestion.terms:
            problem = _term_problem(term)
            if problem or term_key(term) in known:
                result.notes.append(
                    f"{term!r} not counted: {problem or 'already in the block'}"
                )
                continue
            for query_id in users:
                result.rows.append(self._row(suggestion.block, term, query_id, result))
        for row in result.rows:
            # The term's doing only: not a query that was far above already.
            if self._far_above(row.with_term) and not self._far_above(row.base):
                result.notes.append(
                    f"{row.query_id} with {row.term!r}: "
                    + self._far_note(row.with_term or 0)
                )
        return result

    def new_query(self, suggestion: Suggestion) -> SuggestionCounts:
        """Count the query ``suggestion`` adds, made of existing blocks."""
        result = SuggestionCounts()
        blocks = tuple(dict.fromkeys(suggestion.query_blocks))
        unknown = [block for block in blocks if block not in self.protocol.blocks]
        if unknown:
            names = ", ".join(repr(block) for block in unknown)
            result.notes.append(f"no block named {names}: not counted")
            return result
        added = replace(
            self.protocol,
            queries={NEW_QUERY: Composition(id=NEW_QUERY, blocks=blocks)},
        )
        label = "a new query of " + " AND ".join(blocks)
        result.new_query, error = self._count(added, NEW_QUERY, label=label)
        if error:
            result.notes.append(f"new query: count failed: {error}")
        if self._far_above(result.new_query):
            result.notes.append("new query: " + self._far_note(result.new_query or 0))
        return result

    def _far_above(self, results: Optional[int]) -> bool:
        """Whether a count is far above what a search would keep."""
        cap = self.protocol.max_results_per_query
        return results is not None and results > FAR_ABOVE * cap

    def _far_note(self, results: int) -> str:
        """What a count far above the cap means."""
        cap = self.protocol.max_results_per_query
        return (
            f"{results:,} results on OpenAlex, far above max_results_per_query "
            f"({cap:,}): a search would keep only the first {cap:,}"
        )

    def _row(
        self, block: str, term: str, query_id: str, result: SuggestionCounts
    ) -> TermCount:
        """Count one query with and without ``term`` in ``block``."""
        base, error = self._base(query_id)
        blocks = dict(self.protocol.blocks)
        blocks[block] = (*blocks[block], term)
        with_term, term_error = self._count(
            replace(self.protocol, blocks=blocks), query_id, term
        )
        for problem in dict.fromkeys(e for e in (error, term_error) if e):
            result.notes.append(f"{query_id} / {term!r}: count failed: {problem}")
        return TermCount(query_id=query_id, term=term, base=base, with_term=with_term)

    def _base(self, query_id: str) -> Tuple[Optional[int], str]:
        """The query's count as the protocol stands, counted once."""
        if query_id not in self.bases:
            self.bases[query_id] = self._count(self.protocol, query_id)
        return self.bases[query_id]

    def _count(
        self,
        protocol: Protocol,
        query_id: str,
        term: Optional[str] = None,
        label: Optional[str] = None,
    ) -> Tuple[Optional[int], str]:
        """The OpenAlex count of one query, or None and why it failed.

        ``term`` is the term added to the query, and ``label`` what is
        counted when it is not a query of the protocol, for the progress
        line.
        """
        # Only this query: another (a raw one) may have no OpenAlex string.
        alone = replace(protocol, queries={query_id: protocol.queries[query_id]})
        (query,) = build_source_queries(alone)
        result: Optional[int] = None
        error = ""
        try:
            result = self.count(query)
        except (SearchError, ValueError, OSError) as exc:
            error = redact(f"{type(exc).__name__}: {exc}", self.secrets)
        self._tell(query_id, term, result, error, label)
        return result, error

    def _tell(
        self,
        query_id: str,
        term: Optional[str],
        result: Optional[int],
        error: str,
        label: Optional[str] = None,
    ) -> None:
        """Report one count request and its answer."""
        self.requests += 1
        what = f"{query_id} with {term!r}" if term else f"{query_id} as it is"
        what = label or what
        answer = f"failed: {error}" if result is None else f"{result} results"
        emit(
            self.progress,
            COUNT,
            f"  count {self.requests}: {what} ... {answer}",
            number=self.requests,
            query_id=query_id,
            term=term,
            results=result,
            error=error or None,
        )
