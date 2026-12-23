"""Google Scholar through SerpApi, the ``gscholar_serpapi`` source.

Google Scholar has no API and refuses automated requests; SerpApi
(https://serpapi.com/google-scholar-api) is a paid service that returns its
result pages as JSON. Authentication: ``SERPAPI_API_KEY``, required, sent
as the ``api_key`` parameter and never recorded.

Cost: SerpApi counts one search per request, and a request returns at most
20 results, so a query costs ``max_results / 20`` searches of the plan's
monthly quota (50 for 1,000 results). An answer SerpApi still has cached
(for one hour) is free. HTTP 429 means the month's searches or the plan's
searches per hour are used up; the query then fails with what it has.

Google Scholar gives less than the other sources: no DOI, an excerpt in
place of the abstract, abbreviated author names, and venue and year only as
one line of text (``authors - venue, year - host``), which is parsed here.
"""

import re
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ..protocol.queries import SourceQuery
from .base import Page, SearchContext
from .http import PoliteClient, SearchError, reading
from .records import Record, clean_text, to_int

API_URL = "https://serpapi.com/search"
ENV_KEY = "SERPAPI_API_KEY"
PER_PAGE = 20
SOURCE_ID = "gscholar"
_YEAR = re.compile(r"\b(1[89]|20)\d\d\b")
_NO_RESULTS = "returned any results"


class SerpApiScholarConnector:
    """Searches Google Scholar by sending the query to SerpApi."""

    name = "gscholar_serpapi"

    def __init__(self, client: Optional[PoliteClient] = None) -> None:
        """Use ``client`` for HTTP; by default 1 request a second, 2 retries."""
        self.client = client or PoliteClient(
            min_interval=1.0, max_retries=2, backoff=5.0
        )

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        """Yield pages until ``max_results`` records or the results run out."""
        api_key = context.env.get(ENV_KEY, "").strip()
        if not api_key:
            raise SearchError(
                f"no SerpApi key: set {ENV_KEY} (https://serpapi.com/manage-api-key)"
            )
        params: Dict[str, Any] = {
            "engine": "google_scholar",
            "q": query.query,
            **query.filters,
            "hl": "en",
            "num": PER_PAGE,
            "start": 0,
        }
        returned = 0
        while returned < query.max_results:
            response = self._fetch(params, api_key)
            request = dict(params)
            with reading(response.content, "json", request):
                data: Dict[str, Any] = response.json()
                results = _results(data)
                records = [result_to_record(result) for result in results]
                information = data.get("search_information") or {}
                has_next = bool((data.get("pagination") or {}).get("next"))
            returned += len(records)
            yield Page(
                raw=response.content,
                raw_ext="json",
                records=records,
                total_available=to_int(information.get("total_results")),
                request=request,
            )
            if not records or not has_next:
                return
            params["start"] += PER_PAGE

    def _fetch(self, params: Dict[str, Any], api_key: str) -> Any:
        """Request one page, adding the API key only to the request itself."""
        try:
            return self.client.get(API_URL, params={**params, "api_key": api_key})
        except SearchError as exc:
            if "HTTP 429" not in str(exc):
                raise
            raise SearchError(
                "SerpApi refused the request (HTTP 429): the plan's searches for "
                "this month or this hour are used up; see https://serpapi.com/dashboard"
            ) from None


def _results(data: Any) -> List[Dict[str, Any]]:
    """Return the page's results, or raise SearchError for SerpApi's error.

    A search that found nothing comes as an ``error`` too ("Google hasn't
    returned any results for this query."): that one is an empty page.
    """
    if not isinstance(data, Mapping):
        raise SearchError("SerpApi sent a response that is not a JSON object")
    if "organic_results" in data:
        return list(data["organic_results"] or [])
    error = clean_text(data.get("error"))
    if error and _NO_RESULTS in error:
        return []
    raise SearchError(
        f"SerpApi: {error}" if error else "SerpApi sent a response without results"
    )


def result_to_record(result: Dict[str, Any]) -> Record:
    """Map one of SerpApi's ``organic_results`` to a Record."""
    publication = result.get("publication_info") or {}
    authors, venue, year, host = parse_summary(publication.get("summary"))
    links = result.get("inline_links") or {}
    result_id = clean_text(result.get("result_id"))
    return Record(
        title=result.get("title") or "",
        authors=authors,
        year=year,
        venue=venue,
        abstract=clean_text(result.get("snippet")),
        url=clean_text(result.get("link")),
        oa_pdf_url=_pdf_link(result.get("resources")),
        cited_by_count=to_int((links.get("cited_by") or {}).get("total")),
        is_preprint="arxiv" in f"{venue or ''} {host or ''}".lower(),
        source_ids={SOURCE_ID: result_id} if result_id else {},
    )


def parse_summary(
    summary: Any,
) -> Tuple[List[str], Optional[str], Optional[int], Optional[str]]:
    """Split Scholar's line under a title into authors, venue, year and host.

    The line reads ``authors - venue, year - host``; the venue may be
    missing (``ZH Zhou - 2021 - books.google.com``) and Scholar cuts long
    author lists and venues with an ellipsis, which is dropped.
    """
    text = clean_text(summary)
    if not text:
        return [], None, None, None
    parts = [part.strip() for part in text.split(" - ")]
    authors = [name for name in (_uncut(n) for n in parts[0].split(",")) if name]
    middle = parts[1] if len(parts) > 2 else ""
    host = parts[-1] if len(parts) > 1 else None
    if len(parts) == 2 and _YEAR.search(parts[1]):  # no host: "authors - year"
        middle, host = parts[1], None
    years = list(_YEAR.finditer(middle))
    if not years:
        return authors, _uncut(middle), None, host
    last = years[-1]
    return authors, _uncut(middle[: last.start()]), int(last.group()), host


def _uncut(text: str) -> Optional[str]:
    """Text without the ellipsis and commas Scholar leaves at its ends."""
    return clean_text(text.replace("…", " ").replace("...", " ").strip(" ,")) or None


def _pdf_link(resources: Any) -> Optional[str]:
    """The first PDF among a result's side links, if there is one."""
    for resource in resources or []:
        if str(resource.get("file_format") or "").upper() == "PDF":
            return clean_text(resource.get("link"))
    return None
