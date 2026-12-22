"""Citation lookups for snowballing, on OpenAlex and Semantic Scholar (#34).

A source finds a publication (by DOI, arXiv id or exact title) and pages
through its references (backward) or the works citing it (forward). Every
response comes back as a :class:`~papervisor.search.base.Page`, so the run
saves it as received, as a search run does.

OpenAlex: the ``cited_by:`` filter lists a work's references and ``cites:``
the works citing it, both through the search connector (same paging, API
key and order: most cited first, so a cap keeps the most cited).
Semantic Scholar: ``/paper/{id}/references`` and ``/citations`` (offset +
limit must stay below 10,000), ``/paper/search/match`` for titles.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Mapping, Optional, Protocol
from urllib.parse import quote

from ..identifiers import normalize_title
from ..protocol.model import OPENALEX, SEMANTIC_SCHOLAR
from ..protocol.queries import SourceQuery
from ..search.base import Page, SearchContext
from ..search.http import PoliteClient, reading, required
from ..search.openalex import OpenAlexConnector
from ..search.records import Record
from ..search.semantic_scholar import FIELDS, auth_headers, paper_to_record

BACKWARD, FORWARD = "backward", "forward"
DIRECTIONS = (BACKWARD, FORWARD)
CITATION_SOURCES = (OPENALEX, SEMANTIC_SCHOLAR)
TITLE_CANDIDATES = 10
S2_URL = "https://api.semanticscholar.org/graph/v1/paper"
S2_PAGE = 1000
S2_OFFSET_LIMIT = 10_000  # Semantic Scholar: offset + limit must stay below
S2_WITHHELD = "withheld by the publisher (Semantic Scholar returned no list)"
ARXIV_DOI_PREFIX = "10.48550/arxiv."


@dataclass(frozen=True)
class Work:
    """What is known about a publication to look up."""

    doi: Optional[str] = None
    title: Optional[str] = None
    year: Optional[int] = None
    source_ids: Mapping[str, str] = field(default_factory=dict)

    @property
    def arxiv_id(self) -> Optional[str]:
        """The arXiv id, from the source ids or arXiv's own DOI."""
        if self.source_ids.get("arxiv"):
            return str(self.source_ids["arxiv"])
        if self.doi and self.doi.startswith(ARXIV_DOI_PREFIX):
            return self.doi[len(ARXIV_DOI_PREFIX) :]
        return None


@dataclass
class Lookup:
    """A publication found on a source (or None), and the responses read."""

    record: Optional[Record]
    pages: List[Page] = field(default_factory=list)


class CitationSource(Protocol):
    """A source that finds publications and follows their citations."""

    name: str

    def lookup(self, work: Work, context: SearchContext) -> Lookup:
        """Find ``work`` on this source."""
        ...  # pragma: no cover

    def neighbours(
        self, source_id: str, direction: str, limit: int, context: SearchContext
    ) -> Iterator[Page]:
        """Yield pages of references or citations, about ``limit`` records."""
        ...  # pragma: no cover


def title_matches(record: Record, work: Work) -> bool:
    """The same normalised title, years at most one apart when both known, and
    no other DOI (two DOIs are two reports, as in dedupe)."""
    if not work.title or normalize_title(record.title) != normalize_title(work.title):
        return False
    if work.doi and record.doi and work.doi.lower() != record.doi.lower():
        return False
    return work.year is None or record.year is None or abs(record.year - work.year) <= 1


class OpenAlexCitations:
    """References and citations from OpenAlex."""

    name = OPENALEX

    def __init__(self, client: Optional[PoliteClient] = None) -> None:
        """Use ``client`` for HTTP; by default at most 5 requests a second."""
        self.connector = OpenAlexConnector(client)

    @property
    def client(self) -> PoliteClient:
        """The HTTP client, shared with the search connector."""
        return self.connector.client

    def lookup(self, work: Work, context: SearchContext) -> Lookup:
        """Find the work by DOI, else by exact title."""
        result = Lookup(record=None)
        if work.doi:
            pages = list(self._pages(f"doi:{work.doi}", 1, context))
            result.pages += pages
            result.record = next((r for p in pages for r in p.records), None)
        title = normalize_title(work.title or "")
        if result.record is None and title:
            pages = list(
                self._pages(f"title.search:{title}", TITLE_CANDIDATES, context)
            )
            result.pages += pages
            matches = (r for p in pages for r in p.records if title_matches(r, work))
            result.record = next(matches, None)
        return result

    def neighbours(
        self, source_id: str, direction: str, limit: int, context: SearchContext
    ) -> Iterator[Page]:
        """Pages of the works ``source_id`` cites (backward) or that cite it."""
        relation = "cited_by" if direction == BACKWARD else "cites"
        return self._pages(f"{relation}:{source_id}", limit, context)

    def _pages(
        self, filter_: str, limit: int, context: SearchContext
    ) -> Iterator[Page]:
        """Run one OpenAlex filter through the search connector."""
        query = SourceQuery(
            source=OPENALEX,
            query_id="snowball",
            query="",
            filters={"filter": filter_},
            not_applied=(),
            max_results=limit,
            rq=(),
        )
        return self.connector.search(query, context)


class SemanticScholarCitations:
    """References and citations from Semantic Scholar."""

    name = SEMANTIC_SCHOLAR

    def __init__(self, client: Optional[PoliteClient] = None) -> None:
        """Use ``client`` for HTTP; by default about 1 request a second."""
        self.client = client or PoliteClient(min_interval=1.1, backoff=5.0)

    def lookup(self, work: Work, context: SearchContext) -> Lookup:
        """Find the work by DOI, then arXiv id, then exact title."""
        result = Lookup(record=None)
        ids = [f"DOI:{work.doi}"] if work.doi else []
        ids += [f"ARXIV:{work.arxiv_id}"] if work.arxiv_id else []
        for paper_id in ids:
            page = self._get(f"{S2_URL}/{quote(paper_id, safe=':/')}", {}, context)
            result.pages.append(page)
            if page.records:
                result.record = page.records[0]
                return result
        if work.title:
            page = self._get(f"{S2_URL}/search/match", {"query": work.title}, context)
            result.pages.append(page)
            result.record = next(
                (r for r in page.records if title_matches(r, work)), None
            )
        return result

    def neighbours(
        self, source_id: str, direction: str, limit: int, context: SearchContext
    ) -> Iterator[Page]:
        """Pages of the papers ``source_id`` cites (backward) or that cite it."""
        endpoint, key = (
            ("references", "citedPaper")
            if direction == BACKWARD
            else ("citations", "citingPaper")
        )
        url = f"{S2_URL}/{quote(source_id, safe='')}/{endpoint}"
        offset, read = 0, 0
        while read < limit:
            size = min(S2_PAGE, limit - read, S2_OFFSET_LIMIT - 1 - offset)
            if size <= 0:
                return
            params = {"fields": FIELDS, "offset": offset, "limit": size}
            response = self.client.get(
                url, params=params, headers=auth_headers(context)
            )
            with reading(response.content, "json", params):
                data: Dict[str, Any] = response.json()
                # Present but null when the publisher withholds the list.
                entries = required(data, "data", "Semantic Scholar") or []
                papers = [entry.get(key) or {} for entry in entries]
                records = [paper_to_record(p) for p in papers if p.get("paperId")]
                after = None if data.get("next") is None else int(data["next"])
            read += len(entries)
            yield Page(
                raw=response.content,
                raw_ext="json",
                records=records,
                request=params,
                note=S2_WITHHELD if data.get("data") is None else None,
            )
            if not entries or after is None:
                return
            offset = after

    def _get(self, url: str, params: Dict[str, Any], context: SearchContext) -> Page:
        """One lookup request; a 404 (nothing found) is a page without records."""
        params = {**params, "fields": FIELDS}
        response = self.client.get(
            url, params=params, headers=auth_headers(context), not_found_ok=True
        )
        request = {"url": url, **params}
        records: List[Record] = []
        if response.status_code != 404:
            with reading(response.content, "json", request):
                data: Dict[str, Any] = response.json()
                # /search/match answers a list; /paper/{id}, the paper itself.
                if isinstance(data, dict) and "data" in data:
                    papers = data["data"]
                else:
                    papers = (
                        [data] if required(data, "paperId", "Semantic Scholar") else []
                    )
                records = [paper_to_record(p) for p in papers or [] if p.get("paperId")]
        return Page(
            raw=response.content,
            raw_ext="json",
            records=records,
            request=request,
        )


def default_citation_source(name: str) -> CitationSource:
    """Return a new citation source with its default rate limits."""
    sources: Dict[str, Any] = {
        OPENALEX: OpenAlexCitations,
        SEMANTIC_SCHOLAR: SemanticScholarCitations,
    }
    source: CitationSource = sources[name]()
    return source
