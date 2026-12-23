"""Generate the exact query each source receives from a protocol.

Each source has its own boolean syntax:

- OpenAlex: ``AND`` / ``OR`` in capitals, quoted phrases, parentheses, sent
  as the ``title_and_abstract.search`` filter (the ``search`` parameter would
  also match full texts) together with the year and language filters.
- Semantic Scholar bulk search (``/paper/search/bulk``): ``+`` for AND, ``|``
  for OR, quoted phrases, parentheses. Years go in the ``year`` parameter;
  there is no language filter.
- arXiv ``search_query``: field-prefixed terms (``all:``), ``AND`` / ``OR``,
  parentheses. The year range becomes a ``submittedDate`` clause in the query
  itself; there is no language filter.
- Publish or Perish (Google Scholar): ``AND`` / ``OR`` with quoted phrases,
  pasted by hand; the year range is entered in its own fields.
- Google Scholar through SerpApi: the same string, sent as ``q``. Years go
  in ``as_ylo`` / ``as_yhi`` and the language in ``lr`` (``lang_en``).

Constraints a source cannot apply are listed in ``not_applied`` so the run
record says so instead of silently dropping them.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Union

from .model import (
    ARXIV,
    GSCHOLAR_POP,
    GSCHOLAR_SERPAPI,
    OPENALEX,
    SEMANTIC_SCHOLAR,
    Composition,
    Protocol,
)

OPENALEX_SEARCH_FILTER = "title_and_abstract.search"
ARXIV_FIRST_YEAR = 1991
ARXIV_LAST_YEAR = 2099
_OPERATOR_WORDS = frozenset({"AND", "OR", "NOT", "ANDNOT"})
_NEEDS_QUOTES = re.compile(r"[\s\-/:+|*~?]")


@dataclass(frozen=True)
class SourceQuery:
    """The exact request one source receives for one protocol query."""

    source: str
    query_id: str
    query: str
    filters: Mapping[str, str]
    not_applied: tuple[str, ...]
    max_results: int
    rq: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-ready dict, as stored in ``run.json``."""
        return {
            "source": self.source,
            "query_id": self.query_id,
            "query": self.query,
            "filters": dict(self.filters),
            "not_applied": list(self.not_applied),
            "max_results": self.max_results,
            "rq": list(self.rq),
        }


@dataclass(frozen=True)
class _Dialect:
    """Boolean syntax of one source."""

    or_op: str
    and_op: str
    field_prefix: str = ""


_DIALECTS = {
    OPENALEX: _Dialect(or_op=" OR ", and_op=" AND "),
    SEMANTIC_SCHOLAR: _Dialect(or_op=" | ", and_op=" + "),
    ARXIV: _Dialect(or_op=" OR ", and_op=" AND ", field_prefix="all:"),
    GSCHOLAR_POP: _Dialect(or_op=" OR ", and_op=" AND "),
    GSCHOLAR_SERPAPI: _Dialect(or_op=" OR ", and_op=" AND "),
}

_Filters = tuple[dict[str, str], tuple[str, ...]]


def build_source_queries(
    protocol: Protocol, sources: Optional[Iterable[str]] = None
) -> list[SourceQuery]:
    """Return one SourceQuery per protocol query and source, query by query.

    Args:
        protocol: A validated protocol.
        sources: Limit to these sources; each must be in ``protocol.sources``.

    Raises:
        ValueError: if a requested source is not in the protocol.
    """
    selected = protocol.sources if sources is None else tuple(dict.fromkeys(sources))
    unknown = [source for source in selected if source not in protocol.sources]
    if unknown:
        raise ValueError(
            f"source(s) {', '.join(unknown)} not in protocol sources "
            f"{list(protocol.sources)}"
        )
    return [
        _build(protocol, composition, source)
        for composition in protocol.queries.values()
        for source in selected
    ]


def run_metadata(
    protocol: Protocol,
    protocol_path: Optional[Union[str, Path]] = None,
    sources: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Return the protocol part of ``run.json``: identity and exact queries.

    When ``protocol_path`` is given, its resolved path and SHA-256 are
    included so a run can be tied to the exact file that produced it.
    """
    info: dict[str, Any] = {
        "id": protocol.id,
        "version": protocol.version,
        "format": protocol.format,
    }
    if protocol_path is not None:
        path = Path(protocol_path)
        info["path"] = str(path.resolve())
        info["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "protocol": info,
        "year_from": protocol.year_from,
        "year_to": protocol.year_to,
        "language": protocol.language,
        "queries": [q.to_dict() for q in build_source_queries(protocol, sources)],
    }


def compose_query(protocol: Protocol, composition: Composition, source: str) -> str:
    """Return the boolean query string for one source, before date clauses."""
    if composition.raw:
        return composition.raw[source]
    dialect = _DIALECTS[source]
    groups = (_any_of(protocol.blocks[name], dialect) for name in composition.blocks)
    return dialect.and_op.join(groups)


def _build(protocol: Protocol, composition: Composition, source: str) -> SourceQuery:
    """Assemble the SourceQuery for one composition and source."""
    query = compose_query(protocol, composition, source)
    if source == ARXIV:
        query = _with_arxiv_dates(query, protocol)
    filters, not_applied = _FILTERS[source](protocol)
    if source == OPENALEX:
        filters = _with_openalex_search(query, filters)
    return SourceQuery(
        source=source,
        query_id=composition.id,
        query=query,
        filters=filters,
        not_applied=not_applied,
        max_results=protocol.max_results_for(composition.id, source),
        rq=composition.rq,
    )


def _term(term: str, dialect: _Dialect) -> str:
    """Render one term, quoting phrases and anything with special characters."""
    needs_quotes = bool(_NEEDS_QUOTES.search(term)) or term.upper() in _OPERATOR_WORDS
    text = f'"{term}"' if needs_quotes else term
    return f"{dialect.field_prefix}{text}"


def _any_of(terms: tuple[str, ...], dialect: _Dialect) -> str:
    """Render a block: its terms OR-ed, in parentheses when there are several."""
    rendered = [_term(term, dialect) for term in terms]
    if len(rendered) == 1:
        return rendered[0]
    return f"({dialect.or_op.join(rendered)})"


def _with_arxiv_dates(query: str, protocol: Protocol) -> str:
    """Add a submittedDate range to an arXiv query when years are set."""
    if protocol.year_from is None and protocol.year_to is None:
        return query
    start = protocol.year_from or ARXIV_FIRST_YEAR
    end = protocol.year_to or ARXIV_LAST_YEAR
    return f"({query}) AND submittedDate:[{start}01010000 TO {end}12312359]"


def _language_not_applied(protocol: Protocol) -> tuple[str, ...]:
    """Report the language constraint for sources that cannot filter by it."""
    return ("language",) if protocol.language else ()


def _openalex_filters(protocol: Protocol) -> _Filters:
    """Return OpenAlex's ``filter`` parameter for years and language."""
    parts = []
    if protocol.year_from is not None:
        parts.append(f"from_publication_date:{protocol.year_from}-01-01")
    if protocol.year_to is not None:
        parts.append(f"to_publication_date:{protocol.year_to}-12-31")
    if protocol.language:
        parts.append(f"language:{protocol.language}")
    return ({"filter": ",".join(parts)} if parts else {}), ()


def _with_openalex_search(query: str, filters: dict[str, str]) -> dict[str, str]:
    """Put the search expression first in OpenAlex's ``filter`` parameter.

    ``title_and_abstract.search`` takes the same boolean syntax as the
    ``search`` parameter but, unlike it, does not match full texts.
    """
    parts = [f"{OPENALEX_SEARCH_FILTER}:{query}"]
    if filters.get("filter"):
        parts.append(filters["filter"])
    return {"filter": ",".join(parts)}


def _semantic_scholar_filters(protocol: Protocol) -> _Filters:
    """Return Semantic Scholar's ``year`` parameter, open-ended if needed."""
    filters = {}
    if protocol.year_from is not None or protocol.year_to is not None:
        start = protocol.year_from or ""
        end = protocol.year_to or ""
        filters["year"] = f"{start}-{end}"
    return filters, _language_not_applied(protocol)


def _arxiv_filters(protocol: Protocol) -> _Filters:
    """arXiv takes years inside the query itself; nothing goes here."""
    return {}, _language_not_applied(protocol)


def _gscholar_pop_filters(protocol: Protocol) -> _Filters:
    """Return the year fields to enter in Publish or Perish."""
    filters = {}
    if protocol.year_from is not None:
        filters["year_from"] = str(protocol.year_from)
    if protocol.year_to is not None:
        filters["year_to"] = str(protocol.year_to)
    return filters, _language_not_applied(protocol)


def _gscholar_serpapi_filters(protocol: Protocol) -> _Filters:
    """Return SerpApi's Google Scholar parameters for years and language."""
    filters = {}
    if protocol.year_from is not None:
        filters["as_ylo"] = str(protocol.year_from)
    if protocol.year_to is not None:
        filters["as_yhi"] = str(protocol.year_to)
    if protocol.language:
        filters["lr"] = f"lang_{protocol.language}"
    return filters, ()


_FILTERS: dict[str, Callable[[Protocol], _Filters]] = {
    OPENALEX: _openalex_filters,
    SEMANTIC_SCHOLAR: _semantic_scholar_filters,
    ARXIV: _arxiv_filters,
    GSCHOLAR_POP: _gscholar_pop_filters,
    GSCHOLAR_SERPAPI: _gscholar_serpapi_filters,
}
