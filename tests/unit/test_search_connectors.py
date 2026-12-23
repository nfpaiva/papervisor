"""Connectors against responses recorded from the live APIs (no network)."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from papervisor.protocol import load_protocol, parse_protocol
from papervisor.protocol.queries import SourceQuery, build_source_queries
from papervisor.search import (
    ArxivConnector,
    MissingImportError,
    OpenAlexConnector,
    PoliteClient,
    PublishOrPerishConnector,
    SearchContext,
    SearchError,
    SemanticScholarConnector,
    SerpApiScholarConnector,
)
from papervisor.search.gscholar_serpapi import parse_summary
from papervisor.search.openalex import abstract_from_index
from papervisor.search.runner import run_search
from papervisor.search.semantic_scholar import paper_to_record

FIXTURES = Path(__file__).parent.parent / "fixtures" / "search"
EXAMPLES = Path(__file__).parent.parent.parent / "examples"


class FakeResponse:
    """A canned HTTP 200 response."""

    def __init__(self, body: Any) -> None:
        self.status_code = 200
        self.headers: Dict[str, str] = {}
        self._body = body
        # Indented, like a real server's bytes and unlike a re-serialisation.
        self.content = (
            body if isinstance(body, bytes) else json.dumps(body, indent=1).encode()
        )
        self.text = self.content.decode("utf-8")

    def json(self) -> Any:
        if isinstance(self._body, bytes):  # parsed as requests would
            return json.loads(self._body)
        return self._body


class FakeSession:
    """Serves canned bodies in order and records every request."""

    def __init__(self, bodies: List[Any]) -> None:
        self.bodies = list(bodies)
        self.calls: List[Dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        params = dict(kwargs.get("params") or {})  # callers reuse the dict
        self.calls.append({"url": url, **kwargs, "params": params})
        return FakeResponse(self.bodies.pop(0))


def client_for(bodies: List[Any]) -> "tuple[PoliteClient, FakeSession]":
    """A PoliteClient that never sleeps, over a fake session."""
    session = FakeSession(bodies)
    client = PoliteClient(min_interval=0, session=session, sleep=lambda s: None)
    return client, session


def source_query(source: str, max_results: int = 100, **protocol: Any) -> SourceQuery:
    """Build the SourceQuery a small protocol generates for ``source``."""
    data: Dict[str, Any] = {
        "id": "t",
        "version": "1",
        "sources": [source],
        "blocks": {"a": ["call center", "contact center"], "b": ["machine learning"]},
        "queries": {"q1": {"blocks": ["a", "b"]}},
        "max_results_per_query": max_results,
        **protocol,
    }
    return build_source_queries(parse_protocol(data))[0]


def context(env: Optional[Dict[str, str]] = None, **kwargs: Any) -> SearchContext:
    """A SearchContext with the given environment."""
    return SearchContext(env=env or {}, **kwargs)


# --- OpenAlex -----------------------------------------------------------------


def openalex_pages() -> List[Dict[str, Any]]:
    """The two recorded OpenAlex pages."""
    pages: List[Dict[str, Any]] = json.loads(
        (FIXTURES / "openalex_pages.json").read_text(encoding="utf-8")
    )
    return pages


def test_openalex_without_key_pages_by_number() -> None:
    """Without a key, page numbers are used (cursor paging needs a key)."""
    client, session = client_for(openalex_pages())
    query = source_query("openalex", max_results=6, year_from=2015, language="en")
    pages = list(OpenAlexConnector(client).search(query, context()))
    assert len(pages) == 2
    first, second = session.calls
    assert first["params"]["page"] == 1 and second["params"]["page"] == 2
    assert "cursor" not in first["params"] and "api_key" not in first["params"]
    assert first["params"]["filter"].startswith(
        'title_and_abstract.search:("call center" OR "contact center")'
    )
    assert first["params"]["per-page"] == 6
    assert pages[0].total_available == 278


def test_openalex_without_key_stops_at_the_reported_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No page is requested past meta.count, even below max_results."""
    monkeypatch.setattr("papervisor.search.openalex.PER_PAGE", 3)
    bodies = openalex_pages()
    for body in bodies:
        body["meta"]["count"] = 6
    client, session = client_for(bodies)
    query = source_query("openalex", max_results=100)
    pages = list(OpenAlexConnector(client).search(query, context()))
    assert len(pages) == 2 and len(session.calls) == 2


def test_raw_pages_are_the_bytes_received() -> None:
    """Raw archives keep each response exactly as the server sent it."""
    bodies = openalex_pages()
    client, session = client_for(bodies[:1])
    page = next(OpenAlexConnector(client).search(source_query("openalex"), context()))
    assert page.raw == json.dumps(bodies[0], indent=1).encode()
    s2 = s2_pages()[1]
    client, _ = client_for([s2])
    page = next(
        SemanticScholarConnector(client).search(
            source_query("semantic_scholar"), context()
        )
    )
    assert page.raw == json.dumps(s2, indent=1).encode()


def test_arxiv_malformed_feed_is_a_search_error() -> None:
    """A truncated Atom response fails the query, not the whole run."""
    client, _ = client_for([b"<feed><entry>"])
    with pytest.raises(SearchError, match="malformed XML"):
        list(ArxivConnector(client).search(source_query("arxiv"), context()))


ARXIV_ERROR_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <opensearch:totalResults>1</opensearch:totalResults>
  <entry>
    <id>http://arxiv.org/api/errors#incorrect_id_format_for_1234.12345</id>
    <title>Error</title>
    <summary>incorrect id format for 1234.12345</summary>
  </entry>
</feed>"""


def test_arxiv_error_entry_is_a_search_error() -> None:
    """arXiv's error entry fails the query instead of becoming a record."""
    client, _ = client_for([ARXIV_ERROR_FEED])
    with pytest.raises(SearchError, match="incorrect id format for 1234.12345"):
        list(ArxivConnector(client).search(source_query("arxiv"), context()))


def test_openalex_with_key_uses_cursor_and_hides_key(monkeypatch: Any) -> None:
    """With a key, cursor paging is used; the key never reaches the run record."""
    bodies = openalex_pages()
    bodies[0]["meta"]["next_cursor"] = "NEXT"
    bodies[1]["meta"]["next_cursor"] = None
    client, session = client_for(bodies)
    env = {"OPENALEX_API_KEY": "secret", "PAPERVISOR_CONTACT_EMAIL": "a@b.c"}
    pages = list(
        OpenAlexConnector(client).search(source_query("openalex"), context(env))
    )
    assert [c["params"]["cursor"] for c in session.calls] == ["*", "NEXT"]
    assert all(c["params"]["api_key"] == "secret" for c in session.calls)
    assert session.calls[0]["params"]["mailto"] == "a@b.c"
    assert all("api_key" not in p.request and "mailto" not in p.request for p in pages)


def test_openalex_record_mapping() -> None:
    """A recorded work maps to the contract's fields."""
    client, _ = client_for(openalex_pages()[:1])
    page = next(
        OpenAlexConnector(client).search(source_query("openalex", 3), context())
    )
    record = page.records[1]
    assert record.doi == "10.1007/978-3-030-04726-9_19"
    assert record.record_id == "doi:10.1007/978-3-030-04726-9_19"
    assert record.title == "Predicting Call Center Performance with Machine Learning"
    assert record.authors[0] == "Siqiao Li"
    assert record.year == 2018
    assert record.venue_type == "book series"
    assert record.abstract is None  # closed Springer chapter: no abstract
    with_abstract = [r for r in page.records if r.abstract]
    assert with_abstract and all(len(r.abstract.split()) > 20 for r in with_abstract)
    assert record.source_ids["openalex"].startswith("W")
    assert record.is_preprint is False
    oa = page.records[2]
    assert oa.oa_pdf_url and oa.oa_pdf_url.endswith(".pdf")


def test_openalex_abstract_from_inverted_index() -> None:
    """Words are put back in position order."""
    assert abstract_from_index({"world": [1], "hello": [0, 2]}) == "hello world hello"
    assert abstract_from_index(None) is None


# --- Semantic Scholar ------------------------------------------------------------


def s2_pages() -> List[Dict[str, Any]]:
    """The two recorded Semantic Scholar pages (page 1 has a token)."""
    pages: List[Dict[str, Any]] = json.loads(
        (FIXTURES / "s2_pages.json").read_text(encoding="utf-8")
    )
    return pages


def test_semantic_scholar_follows_token_and_sends_key() -> None:
    """The bulk token is followed; the key goes in the x-api-key header."""
    client, session = client_for(s2_pages())
    query = source_query("semantic_scholar", year_from=2015, year_to=2025)
    env = {"SEMANTIC_SCHOLAR_API_KEY": "k"}
    pages = list(SemanticScholarConnector(client).search(query, context(env)))
    assert [len(p.records) for p in pages] == [3, 2]
    first, second = session.calls
    assert first["params"]["query"] == (
        '("call center" | "contact center") + "machine learning"'
    )
    assert first["params"]["year"] == "2015-2025"
    assert second["params"]["token"] == "FIXTURE_TOKEN_PAGE2"
    assert first["headers"]["x-api-key"] == "k"
    assert pages[0].total_available == 225


def test_semantic_scholar_stops_at_max_results() -> None:
    """No further page is requested once max_results is reached."""
    client, session = client_for(s2_pages())
    query = source_query("semantic_scholar", max_results=3)
    list(SemanticScholarConnector(client).search(query, context()))
    assert len(session.calls) == 1


def test_semantic_scholar_record_mapping() -> None:
    """A recorded paper maps to the contract's fields."""
    client, _ = client_for(s2_pages()[:1])
    page = next(
        SemanticScholarConnector(client).search(
            source_query("semantic_scholar", 3), context()
        )
    )
    record = page.records[0]
    assert record.doi == "10.22214/ijraset.2024.60806"
    assert record.venue_type == "journal"
    assert record.authors[:2] == ["Ankit Kumar", "Kshitiz Singh"]
    assert record.source_ids["semantic_scholar"]
    assert record.oa_pdf_url == "http://dx.doi.org/10.22214/ijraset.2024.60806"
    assert page.records[1].oa_pdf_url is None  # empty openAccessPdf url


# --- arXiv ------------------------------------------------------------------------


def arxiv_pages() -> List[bytes]:
    """The two recorded arXiv slices (3 entries each, 88 in total)."""
    return [(FIXTURES / f"arxiv_page{i}.xml").read_bytes() for i in (1, 2)]


def test_arxiv_slices_and_parses_entries() -> None:
    """Slices advance by the entries received; dates are in the query."""
    client, session = client_for(arxiv_pages())
    query = source_query("arxiv", max_results=6, year_from=2015, year_to=2025)
    pages = list(ArxivConnector(client).search(query, context()))
    assert [c["params"]["start"] for c in session.calls] == [0, 3]
    assert session.calls[0]["params"]["search_query"].endswith(
        "AND submittedDate:[201501010000 TO 202512312359]"
    )
    assert pages[0].total_available == 88
    assert pages[0].raw_ext == "xml" and pages[0].raw == arxiv_pages()[0]
    record = pages[0].records[0]
    assert record.is_preprint and record.venue_type == "repository"
    assert record.source_ids["arxiv"] and "v" not in record.source_ids["arxiv"][-2:]
    assert record.oa_pdf_url and "/pdf/" in record.oa_pdf_url
    assert record.url and "/abs/" in record.url
    assert record.year and 2015 <= record.year <= 2025
    assert record.authors


def test_arxiv_entry_with_published_doi() -> None:
    """A preprint keeps arXiv's DOI; the published DOI becomes a related link."""
    client, _ = client_for(arxiv_pages()[:1])
    records = [
        r
        for p in ArxivConnector(client).search(source_query("arxiv", 3), context())
        for r in p.records
    ]
    assert all(r.doi == f"10.48550/arxiv.{r.source_ids['arxiv']}" for r in records)
    linked = [r for r in records if r.related]
    assert linked and linked[0].related == [
        {"relation": "preprint_of", "doi": "10.1007/978-3-031-34111-3_19"}
    ]


# --- Publish or Perish import -----------------------------------------------------


def test_publish_or_perish_reads_the_export() -> None:
    """The example's q1 export becomes records, keeping the raw CSV."""
    query = source_query("gscholar_pop")
    ctx = context(protocol_dir=EXAMPLES, pop_csv="pop/q1.csv")
    page = next(PublishOrPerishConnector().search(query, ctx))
    assert page.raw_ext == "csv"
    assert page.raw == (EXAMPLES / "pop" / "q1.csv").read_bytes()
    first = page.records[0]
    assert first.title == "Predicting call center performance with machine learning"
    assert first.authors == ["S Li", "Q Wang", "G Koole"]
    assert first.doi == "10.1007/978-3-030-04726-9_19"
    assert first.cited_by_count == 10 and first.year == 2018
    assert all(r.abstract != "nan" for r in page.records)


def test_publish_or_perish_leaves_out_rows_outside_the_years(tmp_path: Path) -> None:
    """The protocol's years apply to an export; an undated row is kept (#87)."""
    (tmp_path / "pop.csv").write_text(
        "Title,Year\nOld,2011\nIn range,2018\nUndated,\nNew,2026\n",
        encoding="utf-8",
    )
    ctx = context(protocol_dir=tmp_path, pop_csv="pop.csv")
    query = source_query("gscholar_pop", year_from=2015, year_to=2025)
    page = next(PublishOrPerishConnector().search(query, ctx))
    assert [r.title for r in page.records] == ["In range", "Undated"]
    assert page.total_available == 4 and page.request["outside_years"] == 2
    assert page.note == "2 rows outside the protocol's years 2015-2025 left out"
    open_ended = source_query("gscholar_pop", year_from=2015)
    page = next(PublishOrPerishConnector().search(open_ended, ctx))
    assert [r.title for r in page.records] == ["In range", "Undated", "New"]
    assert page.note == "1 row outside the protocol's years 2015- left out"
    page = next(PublishOrPerishConnector().search(source_query("gscholar_pop"), ctx))
    assert len(page.records) == 4 and page.note is None


def test_publish_or_perish_export_without_title_column(tmp_path: Path) -> None:
    """A CSV that is not a Publish or Perish export fails the query."""
    (tmp_path / "notes.csv").write_text("Notes\nexample\n", encoding="utf-8")
    query = source_query("gscholar_pop")
    ctx = context(protocol_dir=tmp_path, pop_csv="notes.csv")
    with pytest.raises(ValueError, match="no 'Title' column"):
        list(PublishOrPerishConnector().search(query, ctx))


@pytest.mark.parametrize("pop_csv", [None, "pop/absent.csv"])
def test_publish_or_perish_missing_export(pop_csv: Optional[str]) -> None:
    """A missing export is reported as such, not as a failed search."""
    ctx = context(protocol_dir=EXAMPLES, pop_csv=pop_csv)
    with pytest.raises(MissingImportError):
        list(PublishOrPerishConnector().search(source_query("gscholar_pop"), ctx))


def test_semantic_scholar_arxiv_doi_is_still_a_preprint() -> None:
    """A paper whose only DOI is arXiv's (10.48550) is a preprint."""
    paper = {
        "paperId": "P",
        "title": "T",
        "venue": "arXiv.org",
        "externalIds": {"ArXiv": "2101.1", "DOI": "10.48550/arXiv.2101.1"},
    }
    assert paper_to_record(paper).is_preprint


# --- responses that arrive but cannot be read (#39) ---------------------------

SECRETS = {"OPENALEX_API_KEY": "s3cr3t-key", "PAPERVISOR_CONTACT_EMAIL": "me@x.org"}
PROXY_PAGE = b"<html>bad gateway for ?api_key=s3cr3t-key&mailto=me%40x.org</html>"


@pytest.mark.parametrize(
    "connector, source, body, ext, match",
    [
        (OpenAlexConnector, "openalex", PROXY_PAGE, "json", "JSONDecodeError"),
        (OpenAlexConnector, "openalex", [1, 2], "json", "without 'results'"),
        (OpenAlexConnector, "openalex", {"results": 5}, "json", "could not be read"),
        (SemanticScholarConnector, "semantic_scholar", b"{", "json", "could not"),
        (OpenAlexConnector, "openalex", {"error": "s3cr3t-key"}, "json", "'results'"),
        (
            SemanticScholarConnector,
            "semantic_scholar",
            {"message": "x"},
            "json",
            "'data'",
        ),
        (ArxivConnector, "arxiv", b"<feed><entry>", "xml", "malformed XML"),
        (ArxivConnector, "arxiv", ARXIV_ERROR_FEED, "xml", "incorrect id format"),
    ],
)
def test_an_unreadable_response_travels_with_its_error(
    connector: Any, source: str, body: Any, ext: str, match: str
) -> None:
    """The error carries the body as received and the request, without secrets."""
    client, _ = client_for([body])
    with pytest.raises(SearchError, match=match) as raised:
        list(connector(client).search(source_query(source), context(SECRETS)))
    error = raised.value
    assert error.raw == FakeResponse(body).content and error.raw_ext == ext
    assert error.request and "api_key" not in error.request
    assert "mailto" not in error.request
    assert "s3cr3t-key" not in json.dumps(error.request)


def test_a_run_keeps_the_unreadable_page_and_its_request(tmp_path: Path) -> None:
    """The body is saved as page_NNN.failed (redacted) and listed in run.json."""
    first = openalex_pages()[0]
    first["meta"]["next_cursor"] = "NEXT"
    client, _ = client_for([first, PROXY_PAGE])
    protocol_path = tmp_path / "protocol.yaml"
    protocol = {
        "id": "demo",
        "version": "1",
        "sources": ["openalex"],
        "max_results_per_query": 6,
        "blocks": {"a": ["call center"]},
        "queries": {"q1": {"blocks": ["a"]}},
    }
    protocol_path.write_text(yaml.safe_dump(protocol), encoding="utf-8")
    result = run_search(
        load_protocol(protocol_path),
        protocol_path,
        tmp_path / "out",
        lambda source: OpenAlexConnector(client),
        env=SECRETS,
    )
    query_dir = result.run_dir / "openalex" / "q1"
    assert sorted(p.name for p in query_dir.iterdir()) == [
        "page_001.json",
        "page_002.failed.json",
        "records.jsonl",
    ]
    saved = (query_dir / "page_002.failed.json").read_bytes()
    assert saved == b"<html>bad gateway for ?api_key=***&mailto=***</html>"
    run_json = (result.run_dir / "run.json").read_text(encoding="utf-8")
    outcome = json.loads(run_json)["queries"][0]
    assert outcome["status"] == "error" and "JSONDecodeError" in outcome["error"]
    assert outcome["pages"] == 1 and outcome["records"] == 3
    assert [r["cursor"] for r in outcome["requests"]] == ["*", "NEXT"]
    assert "s3cr3t-key" not in run_json and "me@x.org" not in run_json


# --- Google Scholar through SerpApi -------------------------------------------

SERPAPI_ENV = {"SERPAPI_API_KEY": "s3rp-key"}


def serpapi_pages() -> List[Dict[str, Any]]:
    """Two pages shaped as SerpApi documents its Google Scholar answers."""
    pages: List[Dict[str, Any]] = json.loads(
        (FIXTURES / "serpapi_scholar_pages.json").read_text(encoding="utf-8")
    )
    return pages


def test_serpapi_pages_by_twenty_and_hides_the_key() -> None:
    """Pages are asked for 20 at a time; the key is sent but not recorded."""
    client, session = client_for(serpapi_pages())
    query = source_query(
        "gscholar_serpapi", year_from=2015, year_to=2025, language="en"
    )
    connector = SerpApiScholarConnector(client)
    pages = list(connector.search(query, context(SERPAPI_ENV)))
    assert [len(p.records) for p in pages] == [3, 2]
    first, second = session.calls
    assert first["url"] == "https://serpapi.com/search"
    assert first["params"] == {
        "engine": "google_scholar",
        "q": '("call center" OR "contact center") AND "machine learning"',
        "as_ylo": "2015",
        "as_yhi": "2025",
        "lr": "lang_en",
        "hl": "en",
        "num": 20,
        "start": 0,
        "api_key": "s3rp-key",
    }
    assert second["params"]["start"] == 20
    assert pages[0].total_available == 45
    assert query.not_applied == ()
    assert all("api_key" not in page.request for page in pages)
    assert pages[1].request["start"] == 20


def test_serpapi_stops_at_max_results() -> None:
    """No further page (no further paid search) once max_results is reached."""
    client, session = client_for(serpapi_pages())
    query = source_query("gscholar_serpapi", max_results=3)
    list(SerpApiScholarConnector(client).search(query, context(SERPAPI_ENV)))
    assert len(session.calls) == 1


def test_serpapi_record_mapping() -> None:
    """Scholar's line under the title gives authors, venue and year."""
    client, _ = client_for(serpapi_pages())
    query = source_query("gscholar_serpapi")
    pages = list(SerpApiScholarConnector(client).search(query, context(SERPAPI_ENV)))
    article, book, preprint = pages[0].records
    assert article.authors == ["PJ DiMaggio", "WW Powell"]
    assert article.venue == "American sociological review" and article.year == 2019
    assert article.oa_pdf_url == "https://example.org/1.pdf"
    assert article.cited_by_count == 10 and article.doi is None
    assert article.source_ids == {"gscholar": "RID01"}
    assert article.abstract and "excerpt 1" in article.abstract
    assert (book.venue, book.year, book.oa_pdf_url) == (None, 2021, None)
    assert preprint.authors == ["A Silva", "B Costa", "C Dias"]
    assert preprint.is_preprint and not article.is_preprint
    assert preprint.venue == "arXiv preprint arXiv:2001.01234"


@pytest.mark.parametrize(
    "summary, expected",
    [
        (
            "M Lee - Proceedings of the 2018 Conference on …, 2018 - dl.acm.org",
            (["M Lee"], "Proceedings of the 2018 Conference on", 2018, "dl.acm.org"),
        ),
        ("K Ito - example.org", (["K Ito"], None, None, "example.org")),
        ("K Ito - 2020", (["K Ito"], None, 2020, None)),
        ("K Ito - Some journal - host", (["K Ito"], "Some journal", None, "host")),
        (None, ([], None, None, None)),
    ],
)
def test_serpapi_summary_line(summary: Optional[str], expected: Any) -> None:
    """The year is the last one before the host; a cut venue loses its dots."""
    assert parse_summary(summary) == expected


def test_serpapi_without_a_key_sends_nothing() -> None:
    """The source cannot be used without a key: say which variable to set."""
    client, session = client_for([])
    query = source_query("gscholar_serpapi")
    with pytest.raises(SearchError, match="SERPAPI_API_KEY"):
        list(SerpApiScholarConnector(client).search(query, context()))
    assert session.calls == []


def test_serpapi_no_results_is_an_empty_page() -> None:
    """SerpApi reports a search that found nothing as an error: it is not one."""
    body = {"error": "Google hasn't returned any results for this query."}
    client, _ = client_for([body])
    query = source_query("gscholar_serpapi")
    pages = list(SerpApiScholarConnector(client).search(query, context(SERPAPI_ENV)))
    assert [p.records for p in pages] == [[]]


def test_serpapi_error_is_a_search_error_without_the_key() -> None:
    """Any other error in the body fails the query and keeps the response."""
    client, _ = client_for([{"error": "Your account is not active."}])
    query = source_query("gscholar_serpapi")
    with pytest.raises(SearchError, match="SerpApi: Your account") as raised:
        list(SerpApiScholarConnector(client).search(query, context(SERPAPI_ENV)))
    assert raised.value.raw is not None
    assert "api_key" not in raised.value.request


def test_serpapi_used_up_plan_is_explained() -> None:
    """HTTP 429 means the month's or the hour's searches are gone."""

    class Refused(FakeResponse):
        def __init__(self, body: Any) -> None:
            super().__init__(body)
            self.status_code = 429

    class RefusingSession(FakeSession):
        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            self.calls.append({"url": url, **kwargs})
            return Refused({"error": "Your account has run out of searches."})

    session = RefusingSession([])
    client = PoliteClient(
        min_interval=0, session=session, sleep=lambda s: None, max_retries=1
    )
    query = source_query("gscholar_serpapi")
    with pytest.raises(SearchError, match="HTTP 429.*used up") as raised:
        list(SerpApiScholarConnector(client).search(query, context(SERPAPI_ENV)))
    assert len(session.calls) == 2 and "s3rp-key" not in str(raised.value)
