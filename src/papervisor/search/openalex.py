"""OpenAlex connector (https://api.openalex.org/works).

Authentication: since 13 February 2026 an API key is needed for real use.
It is free and comes with a daily usage budget; set ``OPENALEX_API_KEY``.
Without a key, requests share a small daily budget per IP address and cursor
paging past the first page is refused, so this connector falls back to page
numbers (OpenAlex caps those at 10,000 results).
"""

from typing import Any, Dict, Iterator, List, Optional

from ..protocol.queries import SourceQuery
from .base import Page, SearchContext
from .http import PoliteClient, reading, required
from .records import Record, clean_text, to_int

API_URL = "https://api.openalex.org/works"
PER_PAGE = 200
MAX_PAGE_PAGING_RESULTS = 10_000
SELECT = (
    "id,doi,display_name,publication_year,authorships,primary_location,"
    "best_oa_location,open_access,cited_by_count,type,abstract_inverted_index,"
    "language"
)


class OpenAlexConnector:
    """Searches OpenAlex works by title and abstract."""

    name = "openalex"

    def __init__(self, client: Optional[PoliteClient] = None) -> None:
        """Use ``client`` for HTTP; by default at most 5 requests a second."""
        self.client = client or PoliteClient(min_interval=0.2)

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        """Yield pages until ``max_results`` records or the results run out."""
        api_key = context.env.get("OPENALEX_API_KEY", "").strip()
        params = self._base_params(query, context, api_key)
        returned = 0
        page_number = 1
        while returned < query.max_results:
            response = self._fetch(params, api_key)
            request = _public(params)
            with reading(response.content, "json", request):
                data: Dict[str, Any] = response.json()
                works = required(data, "results", "OpenAlex")
                records = [work_to_record(work) for work in works]
                meta = data.get("meta", {})
                total = to_int(meta.get("count"))
            returned += len(records)
            yield Page(
                raw=response.content,
                raw_ext="json",
                records=records,
                total_available=total,
                request=request,
            )
            page_number += 1
            if not records or not _advance(params, meta, page_number, api_key):
                return

    def _base_params(
        self, query: SourceQuery, context: SearchContext, api_key: str
    ) -> Dict[str, Any]:
        """Build the first page's parameters."""
        params: Dict[str, Any] = {
            **query.filters,
            "per-page": min(PER_PAGE, query.max_results),
            "select": SELECT,
        }
        params["cursor" if api_key else "page"] = "*" if api_key else 1
        contact = context.env.get("PAPERVISOR_CONTACT_EMAIL", "").strip()
        if contact:
            params["mailto"] = contact
        return params

    def _fetch(self, params: Dict[str, Any], api_key: str) -> Any:
        """Request one page, adding the API key only to the request itself."""
        sent = {**params, "api_key": api_key} if api_key else params
        return self.client.get(API_URL, params=sent)


def _advance(
    params: Dict[str, Any], meta: Dict[str, Any], page_number: int, api_key: str
) -> bool:
    """Move ``params`` to the next page; return False when there is none."""
    if api_key:
        cursor = meta.get("next_cursor")
        params["cursor"] = cursor
        return bool(cursor)
    params["page"] = page_number
    offset = (page_number - 1) * int(params["per-page"])
    total = to_int(meta.get("count"))
    if total is not None and offset >= total:
        return False
    return offset < MAX_PAGE_PAGING_RESULTS


def _public(params: Dict[str, Any]) -> Dict[str, Any]:
    """Return the request parameters minus contact details."""
    return {key: value for key, value in params.items() if key != "mailto"}


def work_to_record(work: Dict[str, Any]) -> Record:
    """Map an OpenAlex work to a Record."""
    location = work.get("primary_location") or {}
    source = location.get("source") or {}
    best_oa = work.get("best_oa_location") or {}
    return Record(
        title=work.get("display_name") or "",
        doi=work.get("doi"),
        authors=_authors(work),
        year=to_int(work.get("publication_year")),
        venue=clean_text(source.get("display_name")),
        venue_type=clean_text(source.get("type")),
        abstract=abstract_from_index(work.get("abstract_inverted_index")),
        url=location.get("landing_page_url") or work.get("doi") or work.get("id"),
        oa_pdf_url=best_oa.get("pdf_url"),
        cited_by_count=to_int(work.get("cited_by_count")),
        is_preprint=work.get("type") == "preprint",
        source_ids={"openalex": str(work.get("id", "")).rsplit("/", 1)[-1]},
    )


def _authors(work: Dict[str, Any]) -> List[str]:
    """Return author display names in order."""
    names = (
        (authorship.get("author") or {}).get("display_name")
        for authorship in work.get("authorships") or []
    )
    return [name for name in names if name]


def abstract_from_index(index: Optional[Dict[str, List[int]]]) -> Optional[str]:
    """Rebuild an abstract from OpenAlex's inverted index (word -> positions)."""
    if not index:
        return None
    positioned = sorted(
        (position, word) for word, positions in index.items() for position in positions
    )
    return clean_text(" ".join(word for _, word in positioned))
