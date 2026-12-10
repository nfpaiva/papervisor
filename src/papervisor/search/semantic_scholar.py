"""Semantic Scholar connector (bulk search, /graph/v1/paper/search/bulk).

Authentication: optional. Without a key, requests share a rate limit with
all anonymous users and HTTP 429 is common, so the client retries with
backoff. With a key (``SEMANTIC_SCHOLAR_API_KEY``, sent as ``x-api-key``)
the introductory limit is 1 request per second.

Bulk search returns up to 1,000 papers per call and a ``token`` for the next
call. Its query syntax: ``+`` AND, ``|`` OR, ``"..."`` phrase, parentheses
(checked against the live API while building #32).
"""

from typing import Any, Dict, Iterator, Optional

from ..protocol.queries import SourceQuery
from .base import Page, SearchContext
from .http import PoliteClient, reading, required
from .records import Record, clean_text, to_int

API_URL = "https://api.semanticscholar.org/graph/v1/paper/search/bulk"
FIELDS = (
    "paperId,externalIds,title,authors,year,venue,publicationVenue,abstract,"
    "url,openAccessPdf,citationCount,publicationTypes"
)


class SemanticScholarConnector:
    """Searches Semantic Scholar papers by title and abstract."""

    name = "semantic_scholar"

    def __init__(self, client: Optional[PoliteClient] = None) -> None:
        """Use ``client`` for HTTP; by default about 1 request a second."""
        self.client = client or PoliteClient(min_interval=1.1, backoff=5.0)

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        """Yield pages until ``max_results`` records or no next token."""
        params: Dict[str, Any] = {"query": query.query, "fields": FIELDS}
        params.update(query.filters)
        headers = auth_headers(context)
        returned = 0
        while returned < query.max_results:
            response = self.client.get(API_URL, params=params, headers=headers)
            request = dict(params)
            with reading(response.content, "json", request):
                data: Dict[str, Any] = response.json()
                papers = required(data, "data", "Semantic Scholar") or []
                records = [paper_to_record(p) for p in papers]
                total = to_int(data.get("total"))
                token = data.get("token")
            returned += len(records)
            yield Page(
                raw=response.content,
                raw_ext="json",
                records=records,
                total_available=total,
                request=request,
            )
            if not records or not token:
                return
            params["token"] = token


def auth_headers(context: SearchContext) -> Dict[str, str]:
    """Return the API key header when a key is configured."""
    key = context.env.get("SEMANTIC_SCHOLAR_API_KEY", "").strip()
    return {"x-api-key": key} if key else {}


def paper_to_record(paper: Dict[str, Any]) -> Record:
    """Map a Semantic Scholar paper to a Record."""
    external = paper.get("externalIds") or {}
    venue = paper.get("publicationVenue") or {}
    oa_pdf = paper.get("openAccessPdf") or {}
    source_ids = {"semantic_scholar": str(paper.get("paperId", ""))}
    if external.get("ArXiv"):
        source_ids["arxiv"] = str(external["ArXiv"])
    return Record(
        title=paper.get("title") or "",
        doi=external.get("DOI"),
        authors=[a["name"] for a in paper.get("authors") or [] if a.get("name")],
        year=to_int(paper.get("year")),
        venue=clean_text(venue.get("name") or paper.get("venue")),
        venue_type=clean_text(venue.get("type")),
        abstract=clean_text(paper.get("abstract")),
        url=paper.get("url"),
        oa_pdf_url=oa_pdf.get("url") or None,
        cited_by_count=to_int(paper.get("citationCount")),
        is_preprint=_is_preprint(paper, external),
        source_ids=source_ids,
    )


def _is_preprint(paper: Dict[str, Any], external: Dict[str, Any]) -> bool:
    """An arXiv paper with no DOI but arXiv's, and no other venue, is a preprint."""
    venue = str(paper.get("venue") or "").lower()
    doi = str(external.get("DOI") or "").lower()
    return (
        bool(external.get("ArXiv"))
        and (not doi or doi.startswith("10.48550/arxiv."))
        and (not venue or "arxiv" in venue)
    )
