"""arXiv connector (http://export.arxiv.org/api/query, Atom XML).

Authentication: none. arXiv's terms of use ask for no more than one request
every three seconds over a single connection; results come in slices of at
most 2,000 (``start`` / ``max_results``). The response is parsed with
defusedxml.

The year range is part of the query itself (a ``submittedDate`` clause added
by the protocol), and arXiv has no language filter.
"""

from typing import Any, Dict, Iterator, List, Optional

from defusedxml import ElementTree

from ..identifiers import normalize_title
from ..protocol.queries import SourceQuery
from .base import Page, SearchContext
from .http import PoliteClient, SearchError, reading
from .records import Record, clean_text, to_int

API_URL = "https://export.arxiv.org/api/query"
PAGE_SIZE = 200
TITLE_CANDIDATES = 10
NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "opensearch": "http://a9.com/-/spec/opensearch/1.1/",
}


class ArxivConnector:
    """Searches arXiv; every record is a preprint."""

    name = "arxiv"

    def __init__(self, client: Optional[PoliteClient] = None) -> None:
        """Use ``client`` for HTTP; by default one request every 3 seconds."""
        self.client = client or PoliteClient(min_interval=3.0, backoff=5.0)

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        """Yield slices until ``max_results`` records or the results run out."""
        start = 0
        while start < query.max_results:
            params = {
                "search_query": query.query,
                "start": start,
                "max_results": min(PAGE_SIZE, query.max_results - start),
            }
            response = self.client.get(API_URL, params=params)
            request = dict(params)
            with reading(response.content, "xml", request):
                records, total = parse_feed(response.content)
            yield Page(
                raw=response.content,
                raw_ext="xml",
                records=records,
                total_available=total,
                request=request,
            )
            start += len(records)
            if not records or (total is not None and start >= total):
                return

    def find(self, arxiv_id: Optional[str], title: Optional[str]) -> Page:
        """One request for a paper: by arXiv id, else by the words of its title.

        A title search returns up to :data:`TITLE_CANDIDATES` candidates,
        for the caller to compare.
        """
        if arxiv_id:
            params: Dict[str, Any] = {"id_list": arxiv_id, "max_results": 1}
        else:
            params = {
                "search_query": f'ti:"{normalize_title(title or "")}"',
                "max_results": TITLE_CANDIDATES,
            }
        response = self.client.get(API_URL, params=params)
        with reading(response.content, "xml", params):
            records, total = parse_feed(response.content)
        return Page(
            raw=response.content,
            raw_ext="xml",
            records=records,
            total_available=total,
            request=dict(params),
        )


def parse_feed(content: bytes) -> "tuple[List[Record], Optional[int]]":
    """Return the records in an arXiv Atom feed and its total result count."""
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise SearchError(f"arXiv returned malformed XML: {exc}") from exc
    total = to_int(root.findtext("opensearch:totalResults", namespaces=NS))
    entries = root.findall("atom:entry", NS)
    for entry in entries:
        _raise_if_error(entry)
    return [entry_to_record(entry) for entry in entries], total


def _raise_if_error(entry: Any) -> None:
    """Raise SearchError for arXiv's error entry (id under /api/errors)."""
    entry_id = entry.findtext("atom:id", default="", namespaces=NS)
    if "/api/errors" in entry_id:
        summary = clean_text(entry.findtext("atom:summary", namespaces=NS))
        raise SearchError(f"arXiv reported an error: {summary or entry_id}")


def entry_to_record(entry: Any) -> Record:
    """Map one Atom ``entry`` to a Record."""
    links = _links(entry)
    arxiv_id = _arxiv_id(entry.findtext("atom:id", default="", namespaces=NS))
    published = entry.findtext("atom:published", default="", namespaces=NS)
    journal_ref = clean_text(entry.findtext("arxiv:journal_ref", namespaces=NS))
    published_doi = clean_text(entry.findtext("arxiv:doi", namespaces=NS))
    return Record(
        title=entry.findtext("atom:title", default="", namespaces=NS),
        # The preprint's own DOI: the published version is a separate report,
        # linked through ``related`` (see #33).
        doi=arxiv_doi(arxiv_id) if arxiv_id else None,
        authors=[
            name
            for name in (
                clean_text(author.findtext("atom:name", namespaces=NS))
                for author in entry.findall("atom:author", NS)
            )
            if name
        ],
        year=to_int(published[:4]),
        venue=journal_ref or "arXiv",
        venue_type="repository",
        abstract=clean_text(entry.findtext("atom:summary", namespaces=NS)),
        url=links.get("alternate"),
        oa_pdf_url=links.get("pdf"),
        is_preprint=True,
        source_ids={"arxiv": arxiv_id} if arxiv_id else {},
        related=(
            [{"relation": "preprint_of", "doi": published_doi}] if published_doi else []
        ),
    )


def arxiv_doi(arxiv_id: str) -> str:
    """Return the DOI arXiv registers for every paper (DataCite, 10.48550)."""
    return f"10.48550/arxiv.{arxiv_id.lower()}"


def _links(entry: Any) -> Dict[str, str]:
    """Return the entry's abstract page (``alternate``) and PDF (``pdf``) links."""
    links: Dict[str, str] = {}
    for link in entry.findall("atom:link", NS):
        if link.get("title") == "pdf":
            links["pdf"] = link.get("href", "")
        elif link.get("rel") == "alternate":
            links["alternate"] = link.get("href", "")
    return links


def _arxiv_id(entry_id: str) -> str:
    """Return the arXiv id without the URL prefix and version suffix."""
    identifier = entry_id.rsplit("/abs/", 1)[-1]
    base, sep, version = identifier.rpartition("v")
    return base if sep and version.isdigit() else identifier
