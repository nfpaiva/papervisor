"""Where a record's PDF might be: candidate URLs, cheapest first.

1. the record's own open-access PDF link (``oa_pdf_url``);
2. arXiv, for a record with an arXiv id or arXiv's DOI;
3. by DOI: OpenAlex's open-access locations, then Semantic Scholar's
   ``openAccessPdf``, then Unpaywall (only with ``PAPERVISOR_CONTACT_EMAIL``,
   since Unpaywall asks for a real address);
4. the record's landing page (``url``), which some publishers serve as PDF.

Lookups run only when the cheaper candidates did not give a PDF, through
the search connectors' polite HTTP client (rate limits, retries, secrets
kept out of errors). API keys and the contact address come from the
environment, as for ``papervisor search``.
"""

from typing import Any, Dict, Iterator, List, Mapping, Optional
from urllib.parse import quote, urlsplit, urlunsplit

from ..search.http import PoliteClient, SearchError, env_secrets, redact
from ..search.semantic_scholar import auth_headers
from ..search.base import SearchContext

SERVICES = ("OpenAlex", "Semantic Scholar", "Unpaywall")
ARXIV_PDF = "https://arxiv.org/pdf/{}"
ARXIV_DOI_PREFIX = "10.48550/arxiv."
OPENALEX_WORK = "https://api.openalex.org/works/doi:{}"
S2_PAPER = "https://api.semanticscholar.org/graph/v1/paper/DOI:{}"
UNPAYWALL = "https://api.unpaywall.org/v2/{}"


class Locator:
    """Finds candidate PDF URLs for a record."""

    def __init__(
        self,
        env: Mapping[str, str],
        client: Optional[PoliteClient] = None,
        notes: Optional[List[str]] = None,
    ) -> None:
        """Use ``env`` for keys and contact.

        Each service gets its own HTTP client, kept for the Locator's life,
        so one service's rate limit or long ``Retry-After`` never holds up
        the others. ``client``, if given, serves all of them (for tests).
        """
        self.env = env
        self.secrets = env_secrets(env)  # also as URL-encoded
        self.clients = {
            name: client or PoliteClient(min_interval=1.0, max_retries=2)
            for name in SERVICES
        }
        self.notes = notes if notes is not None else []

    def candidates(self, record: Mapping[str, Any]) -> Iterator[str]:
        """Yield candidate URLs, each once; lookups only as far as needed."""
        seen = set()
        for url in self._all(record):
            if url and url.startswith(("http://", "https://")) and url not in seen:
                seen.add(url)
                yield url

    def _all(self, record: Mapping[str, Any]) -> Iterator[str]:
        """Every candidate, possibly repeated, in order of cost."""
        oa_link = str(record.get("oa_pdf_url") or "")
        yield from _pdf_variants(oa_link)
        yield oa_link
        arxiv_id = _arxiv_id(record)
        if arxiv_id:
            yield ARXIV_PDF.format(arxiv_id)
        doi = _doi(record)
        if doi:
            for lookup in (self._openalex, self._semantic_scholar, self._unpaywall):
                yield from lookup(doi)
        yield str(record.get("url") or "")

    def _openalex(self, doi: str) -> List[str]:
        """Open-access PDF links OpenAlex knows for a DOI."""
        params: Dict[str, Any] = {"select": "best_oa_location,locations"}
        key = self.env.get("OPENALEX_API_KEY", "").strip()
        if key:
            params["api_key"] = key
        contact = self.env.get("PAPERVISOR_CONTACT_EMAIL", "").strip()
        if contact:
            params["mailto"] = contact
        data = self._get("OpenAlex", OPENALEX_WORK.format(quote(doi, safe="/")), params)
        locations = [data.get("best_oa_location")] + list(data.get("locations") or [])
        return _links(locations, "pdf_url")

    def _semantic_scholar(self, doi: str) -> List[str]:
        """Semantic Scholar's open-access PDF link for a DOI."""
        headers = auth_headers(SearchContext(env=self.env))
        url = S2_PAPER.format(quote(doi, safe="/"))
        data = self._get("Semantic Scholar", url, {"fields": "openAccessPdf"}, headers)
        return _links([data.get("openAccessPdf")], "url")

    def _unpaywall(self, doi: str) -> List[str]:
        """Unpaywall's PDF links for a DOI, if a contact address is set."""
        contact = self.env.get("PAPERVISOR_CONTACT_EMAIL", "").strip()
        if not contact:
            return []
        url = UNPAYWALL.format(quote(doi, safe="/"))
        data = self._get("Unpaywall", url, {"email": contact})
        locations = [data.get("best_oa_location")] + list(
            data.get("oa_locations") or []
        )
        return _links(locations, "url_for_pdf")

    def _get(
        self,
        name: str,
        url: str,
        params: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """A lookup's JSON object; nothing (with a note) if it failed."""
        try:
            response = self.clients[name].get(
                url, params=params, headers=headers, not_found_ok=True
            )
            if response.status_code == 404:
                return {}
            data = response.json()
        except (SearchError, ValueError) as exc:
            # errors may echo the request URL, with the key or contact encoded
            self.notes.append(redact(f"{name}: {exc}", self.secrets))
            return {}
        return data if isinstance(data, dict) else {}


def _links(locations: List[Any], key: str) -> List[str]:
    """The non-empty ``key`` values of the location objects among ``locations``."""
    return [
        str(location[key])
        for location in locations
        if isinstance(location, dict) and location.get(key)
    ]


def _pdf_variants(url: str) -> List[str]:
    """PDF links a landing-page URL implies (HAL serves it at ``/document``)."""
    parts = urlsplit(url)
    host, path = parts.netloc.lower(), parts.path.rstrip("/")
    is_hal = host == "hal.science" or host.startswith("hal.") or ".hal." in host
    if is_hal and path.count("/") == 1 and not path.endswith((".pdf", "/document")):
        return [urlunsplit((parts.scheme, parts.netloc, f"{path}/document", "", ""))]
    return []


def _doi(record: Mapping[str, Any]) -> Optional[str]:
    """The record's DOI, bare and lower-case, unless it is arXiv's own."""
    doi = str(record.get("doi") or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.startswith(prefix):
            doi = doi[len(prefix) :]
    return doi if doi and not doi.startswith(ARXIV_DOI_PREFIX) else None


def _arxiv_id(record: Mapping[str, Any]) -> Optional[str]:
    """The record's arXiv id, from its source ids or arXiv's DOI."""
    arxiv = (record.get("source_ids") or {}).get("arxiv")
    if arxiv:
        return str(arxiv)
    doi = str(record.get("doi") or "").strip().lower()
    return doi[len(ARXIV_DOI_PREFIX) :] if doi.startswith(ARXIV_DOI_PREFIX) else None
