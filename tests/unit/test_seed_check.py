"""The seed check (#52): are the papers known to be relevant found?"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from papervisor.cli import main
from papervisor.protocol import Protocol, Seed, build_source_queries, parse_protocol
from papervisor.search import PoliteClient, SearchError
from papervisor.search.arxiv import ArxivConnector
from papervisor.seedcheck import (
    ApiLookup,
    Found,
    Metadata,
    SeedCheckError,
    explain,
    latest_results,
    methods_sentence,
    run_seed_check,
    term_in,
    to_dict,
    to_markdown,
)
from papervisor.snowball import OpenAlexCitations

from .test_search_connectors import FIXTURES, client_for

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
Q1_OA, Q1_S2 = "q1/openalex", "q1/semantic_scholar"


def protocol_data(**overrides: Any) -> Dict[str, Any]:
    """A protocol with one block query on OpenAlex and Semantic Scholar."""
    data: Dict[str, Any] = {
        "id": "review",
        "version": "1.1",
        "sources": ["openalex", "semantic_scholar"],
        "year_from": 2015,
        "year_to": 2025,
        "language": "en",
        "blocks": {
            "setting": ["call center", "contact center"],
            "method": ["machine learning", "ai"],
        },
        "queries": {"q1": {"blocks": ["setting", "method"]}},
        "validation": [
            "10.1000/known.one",
            {"title": "Routing calls with machine learning", "year": 2020},
        ],
    }
    data.update(overrides)
    return data


def record(
    title: str, doi: Optional[str] = None, year: int = 2020, **fields: Any
) -> Dict[str, Any]:
    """A search record."""
    return {"doi": doi, "title": title, "year": year, "authors": [], **fields}


def write_run(
    out: Path,
    run_id: str,
    protocol: Protocol,
    found: Dict[str, List[Dict[str, Any]]],
    entries: Optional[Dict[str, Dict[str, Any]]] = None,
    **meta: Any,
) -> None:
    """Write a search run: run.json plus records.jsonl for each column in
    ``found`` (``query/source`` -> records). Columns not in ``found`` are
    left out of the run; ``entries`` overrides fields of run.json entries."""
    run_dir = out / "runs" / run_id
    run_dir.mkdir(parents=True)
    queries = []
    for query in build_source_queries(protocol):
        label = f"{query.query_id}/{query.source}"
        if label not in found:
            continue
        records = found[label]
        entry = {**query.to_dict(), "status": "ok", "records": len(records)}
        entry["total_available"] = len(records)
        entry.update((entries or {}).get(label, {}))
        queries.append(entry)
        query_dir = run_dir / query.source / query.query_id
        query_dir.mkdir(parents=True)
        lines = (json.dumps(r) + "\n" for r in records)
        (query_dir / "records.jsonl").write_text("".join(lines), "utf-8")
    run = {"run_id": run_id, "protocol": {"id": protocol.id}, "queries": queries}
    run.update(meta)
    (run_dir / "run.json").write_text(json.dumps(run), "utf-8")


class FakeLookup:
    """Canned OpenAlex, arXiv and Semantic Scholar answers; records the calls."""

    def __init__(
        self,
        openalex: Optional[Found] = None,
        s2: Optional[Found] = None,
        arxiv: Optional[Found] = None,
    ) -> None:
        self.answers = {
            "openalex": openalex or Found(indexed=False),
            "arxiv": arxiv or Found(indexed=False),
            "semantic_scholar": s2 or Found(indexed=False),
        }
        self.calls: List[Tuple[str, Seed]] = []

    def openalex(self, seed: Seed) -> Found:
        self.calls.append(("openalex", seed))
        return self.answers["openalex"]

    def arxiv(self, seed: Seed) -> Found:
        self.calls.append(("arxiv", seed))
        return self.answers["arxiv"]

    def semantic_scholar(self, seed: Seed) -> Found:
        self.calls.append(("semantic_scholar", seed))
        return self.answers["semantic_scholar"]


def kinds(reasons: List[Any]) -> List[str]:
    """The kinds of a list of reasons."""
    return [reason.kind for reason in reasons]


# --- finding the papers -------------------------------------------------------


def test_found_by_doi_and_by_title_and_year(tmp_path: Path) -> None:
    """A DOI matches first; a title with a year matches a record without DOI."""
    protocol = parse_protocol(protocol_data())
    write_run(
        tmp_path,
        "20260101T000000Z",
        protocol,
        {
            Q1_OA: [
                record("Anything at all here", doi="https://doi.org/10.1000/KNOWN.ONE")
            ],
            Q1_S2: [record("Routing Calls with Machine-Learning", year=2020)],
        },
    )
    check = run_seed_check(protocol, tmp_path)
    assert check.checked == "validation"
    assert [p.marks for p in check.papers] == [
        {Q1_OA: True, Q1_S2: False},
        {Q1_OA: False, Q1_S2: True},
    ]
    assert check.found == 2 and check.missed == []


def test_title_with_another_year_is_not_a_match(tmp_path: Path) -> None:
    """A seed's year must match a record's, as dedupe's title rule says."""
    protocol = parse_protocol(protocol_data())
    write_run(
        tmp_path,
        "20260101T000000Z",
        protocol,
        {Q1_OA: [record("Routing calls with machine learning", year=2023)]},
    )
    assert run_seed_check(protocol, tmp_path).found == 0


def test_the_latest_good_run_of_each_column_is_used(tmp_path: Path) -> None:
    """A newer run that did not find the paper wins; a newer failed one does not."""
    protocol = parse_protocol(protocol_data())
    known = [record("Whatever", doi="10.1000/known.one")]
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: known, Q1_S2: known})
    write_run(
        tmp_path,
        "20260201T000000Z",
        protocol,
        {Q1_OA: [], Q1_S2: []},
        entries={Q1_S2: {"status": "error"}},
    )
    check = run_seed_check(protocol, tmp_path)
    assert check.papers[0].marks == {Q1_OA: False, Q1_S2: True}
    runs = {c.label: c.run_id for c in check.columns}
    assert runs == {Q1_OA: "20260201T000000Z", Q1_S2: "20260101T000000Z"}


def test_skipped_runs_unsearched_and_stale_columns(tmp_path: Path) -> None:
    """Snowball runs are ignored; interrupted and foreign runs are listed;
    a pair never searched is 'not run'; an edited query is stale."""
    protocol = parse_protocol(protocol_data())
    known = [record("Whatever", doi="10.1000/known.one")]
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: known}, kind="snowball")
    other = parse_protocol(protocol_data(id="other"))
    write_run(tmp_path, "20260102T000000Z", other, {Q1_OA: known})
    (tmp_path / "runs" / "20260103T000000Z").mkdir()
    write_run(
        tmp_path,
        "20260104T000000Z",
        protocol,
        {Q1_OA: []},
        entries={Q1_OA: {"query": '"call center" AND ai'}},
    )
    check = run_seed_check(protocol, tmp_path)
    assert check.papers[0].marks == {Q1_OA: False, Q1_S2: None}
    assert check.skipped_runs == [
        "20260102T000000Z (protocol 'other')",
        "20260103T000000Z (no run.json: interrupted)",
    ]
    stale = {c.label: c.stale for c in check.columns}
    assert stale == {Q1_OA: True, Q1_S2: False}
    text = to_markdown(check)
    assert "| not run |" in text
    assert "Not searched successfully yet: q1/semantic_scholar." in text
    assert "older version of the query; run the search again: q1/openalex" in text


def test_filters_changed_since_the_run_make_a_column_stale(tmp_path: Path) -> None:
    """The year range is part of the request: changing it makes the run stale."""
    write_run(
        tmp_path, "20260101T000000Z", parse_protocol(protocol_data()), {Q1_OA: []}
    )
    protocol = parse_protocol(protocol_data(year_from=2010))
    columns = latest_results(protocol, tmp_path).columns
    assert [c.stale for c in columns if c.was_run] == [True]


def test_edited_searches_are_counted_without_reading_records(tmp_path: Path) -> None:
    """Of the searches run, how many the protocol changed since: run.json only."""
    from papervisor.seedcheck.results import edited_since_run

    protocol = parse_protocol(protocol_data())
    assert edited_since_run(protocol, tmp_path) == (0, 0)
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: [], Q1_S2: []})
    for records in (tmp_path / "runs").glob("*/*/*/records.jsonl"):
        records.write_text("not json: never read\n", "utf-8")
    assert edited_since_run(protocol, tmp_path) == (0, 2)
    assert edited_since_run(
        parse_protocol(protocol_data(year_from=2010)), tmp_path
    ) == (
        2,
        2,
    )


def test_seeds_are_checked_without_a_validation_list(tmp_path: Path) -> None:
    """Without 'validation' the seeds are checked, with the weaker wording."""
    protocol = parse_protocol(
        protocol_data(validation=None, seeds=["10.1000/known.one"])
    )
    write_run(
        tmp_path,
        "20260101T000000Z",
        protocol,
        {Q1_OA: [record("Whatever", doi="10.1000/known.one")]},
    )
    check = run_seed_check(protocol, tmp_path)
    assert check.checked == "seeds"
    assert "seeds were checked. This is weaker" in to_markdown(check)
    assert methods_sentence(check) == (
        "The search found 1 of 1 seed papers (protocol review version 1.1)."
    )


def test_validation_replaces_the_seeds(tmp_path: Path) -> None:
    """With a validation list the seeds are not checked."""
    protocol = parse_protocol(protocol_data(seeds=["10.1000/seed.only"]))
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: []})
    check = run_seed_check(protocol, tmp_path)
    assert [p.seed.doi for p in check.papers] == ["10.1000/known.one", None]
    assert "weaker" not in to_markdown(check)


def test_nothing_to_check_or_no_runs_is_an_error(tmp_path: Path) -> None:
    """No papers to check, or no runs yet, stop the check."""
    with pytest.raises(SeedCheckError, match="no 'validation' papers"):
        run_seed_check(parse_protocol(protocol_data(validation=None)), tmp_path)
    with pytest.raises(SeedCheckError, match="run 'papervisor search' first"):
        run_seed_check(parse_protocol(protocol_data()), tmp_path)


def test_methods_sentence_names_the_papers_missed(tmp_path: Path) -> None:
    """The sentence counts the papers known in advance and names the misses."""
    protocol = parse_protocol(protocol_data())
    write_run(
        tmp_path,
        "20260101T000000Z",
        protocol,
        {Q1_OA: [record("Whatever", doi="10.1000/known.one")]},
    )
    check = run_seed_check(protocol, tmp_path)
    assert methods_sentence(check) == (
        "The search found 1 of 2 papers known in advance to be relevant "
        "(protocol review version 1.1). Not found: Routing calls with machine "
        "learning."
    )


# --- explaining a miss ----------------------------------------------------------


@pytest.mark.parametrize(
    "term, text, expected",
    [
        ("ai", "it is said to work", False),
        ("ai", "explainable ai for routing", True),
        ("call center", "call-center routing", True),
        ("Réal-time", "real time decisions", True),
        ("machine learning", "machine learned models", False),
    ],
)
def test_terms_match_whole_normalised_words(
    term: str, text: str, expected: bool
) -> None:
    """Terms match as whole words, after accents and punctuation are removed."""
    assert term_in(term, Metadata(title=text).text) is expected


def test_a_block_without_any_term_is_named() -> None:
    """The block with no term in the title or abstract is reported per query."""
    protocol = parse_protocol(
        protocol_data(
            queries={
                "q1": {"blocks": ["setting", "method"]},
                "q2": {"blocks": ["setting"]},
            }
        )
    )
    meta = Metadata(
        title="Staffing a call-center", abstract="It is said to work.", year=2020
    )
    reasons = explain(protocol, meta, {}, [])
    assert kinds(reasons) == ["block"]
    assert reasons[0].text == (
        "block 'method': none of its terms is in the title or abstract"
    )
    assert reasons[0].scope == ["q1"]
    title_only = explain(protocol, Metadata(title="Queueing theory"), {}, [])
    assert title_only[0].text == (
        "block 'setting': none of its terms is in the title (no abstract known)"
    )


def test_raw_queries_and_missing_text_are_said_plainly() -> None:
    """A raw query cannot be checked; without any text no block is checked."""
    raw = {"openalex": "x AND y", "semantic_scholar": "x + y"}
    protocol = parse_protocol(
        protocol_data(queries={"q1": {"blocks": ["setting"]}, "q2": {"raw": raw}})
    )
    reasons = explain(protocol, Metadata(), {}, [])
    assert kinds(reasons) == ["raw_query", "no_text", "unknown"]
    assert reasons[0].scope == ["q2"]


@pytest.mark.parametrize(
    "year, sources, text",
    [
        (2012, ["openalex"], "year 2012 is before year_from 2015"),
        (
            2026,
            ["openalex", "arxiv"],
            "year 2026 is after year_to 2025 (arXiv filters by submission date)",
        ),
    ],
)
def test_a_year_outside_the_range_is_named(
    year: int, sources: List[str], text: str
) -> None:
    """A year outside year_from-year_to concerns every source."""
    protocol = parse_protocol(protocol_data(sources=sources))
    meta = Metadata(title="Machine learning in a call center", year=year)
    reasons = explain(protocol, meta, {}, [])
    assert [(r.kind, r.text, r.scope) for r in reasons] == [("year", text, sources)]


def test_another_language_concerns_openalex_only() -> None:
    """Only OpenAlex filters by language; without it, language explains nothing."""
    meta = Metadata(title="AI no call center", year=2020, language="pt")
    reasons = explain(parse_protocol(protocol_data()), meta, {}, [])
    assert [(r.kind, r.scope) for r in reasons] == [("language", ["openalex"])]
    assert reasons[0].text == "language 'pt' is not 'en'"
    s2_only = parse_protocol(protocol_data(sources=["semantic_scholar"]))
    assert kinds(explain(s2_only, meta, {}, [])) == ["unknown"]


def test_not_indexed_and_capped_columns() -> None:
    """A source that lacks the paper rules it out; a cap only may have."""
    protocol = parse_protocol(protocol_data())
    meta = Metadata(title="AI in a call center", year=2020)
    reasons = explain(protocol, meta, {"openalex": False}, [Q1_S2])
    assert [(r.kind, r.scope) for r in reasons] == [
        ("not_indexed", ["openalex"]),
        ("cap", [Q1_S2]),
    ]
    capped_only = explain(protocol, meta, {"openalex": True}, [Q1_S2])
    assert kinds(capped_only) == ["cap", "unknown"]


def test_a_full_column_is_capped(tmp_path: Path) -> None:
    """A column that kept max_results records, of more available, is capped."""
    protocol = parse_protocol(protocol_data(max_results_per_query=2))
    two = [record("One paper on it"), record("Another paper on it")]
    write_run(
        tmp_path,
        "20260101T000000Z",
        protocol,
        {Q1_OA: two, Q1_S2: two},
        entries={Q1_OA: {"total_available": 50}},
    )
    columns = {c.label: c.capped for c in latest_results(protocol, tmp_path).columns}
    assert columns == {Q1_OA: True, Q1_S2: False}
    check = run_seed_check(protocol, tmp_path)
    assert check.missed[0].reasons[-2].scope == [Q1_OA]


def test_details_come_from_the_corpus_then_openalex(tmp_path: Path) -> None:
    """A snowballed corpus record gives the abstract; OpenAlex the language
    and whether it indexes the paper; the protocol the rest."""
    protocol = parse_protocol(protocol_data(validation=["10.1000/known.one"]))
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: [], Q1_S2: []})
    corpus = record(
        "Staffing a call center",
        doi="10.1000/known.one",
        abstract="We plan shifts with queueing models.",
    )
    (tmp_path / "corpus.jsonl").write_text(json.dumps(corpus) + "\n", "utf-8")
    lookup = FakeLookup(
        openalex=Found(indexed=True, title="Other title", language="en")
    )
    check = run_seed_check(protocol, tmp_path, lookup=lookup)
    paper = check.missed[0]
    assert paper.meta is not None
    assert paper.meta.title == "Staffing a call center"
    assert paper.meta.abstract == "We plan shifts with queueing models."
    assert paper.meta.language == "en"
    assert paper.meta.origins == ["corpus", "openalex"]
    assert paper.indexed == {"openalex": True}
    assert [(r.kind, r.scope) for r in paper.reasons] == [("block", ["q1"])]
    assert lookup.calls == [("openalex", Seed(doi="10.1000/known.one"))]


def test_found_papers_are_not_looked_up(tmp_path: Path) -> None:
    """Only missed papers cost a lookup."""
    protocol = parse_protocol(protocol_data(validation=["10.1000/known.one"]))
    write_run(
        tmp_path,
        "20260101T000000Z",
        protocol,
        {Q1_OA: [record("Whatever", doi="10.1000/known.one")]},
    )
    lookup = FakeLookup()
    run_seed_check(protocol, tmp_path, lookup=lookup)
    assert lookup.calls == []


def test_semantic_scholar_is_asked_only_on_request(tmp_path: Path) -> None:
    """``semantic_scholar`` adds its indexing, when it is a protocol source.
    Without it, a paper whose abstract is known costs no such request."""
    protocol = parse_protocol(protocol_data(validation=["10.1000/known.one"]))
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: [], Q1_S2: []})
    lookup = FakeLookup(
        openalex=Found(indexed=True, abstract="We route calls."),
        s2=Found(indexed=False),
    )
    plain = run_seed_check(protocol, tmp_path, lookup=lookup).missed[0]
    assert plain.indexed == {"openalex": True}
    asked = run_seed_check(protocol, tmp_path, lookup, semantic_scholar=True)
    assert asked.missed[0].indexed == {"openalex": True, "semantic_scholar": False}
    oa_only = parse_protocol(
        protocol_data(sources=["openalex"], validation=["10.1000/known.one"])
    )
    lookup.calls.clear()
    run_seed_check(oa_only, tmp_path, lookup, semantic_scholar=True)
    assert [source for source, _ in lookup.calls] == ["openalex"]


def test_a_failed_lookup_is_a_note_not_an_answer(tmp_path: Path) -> None:
    """A lookup error leaves the indexing unknown and says why."""
    protocol = parse_protocol(protocol_data(validation=["10.1000/known.one"]))
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: []})
    lookup = FakeLookup(openalex=Found(indexed=None, error="SearchError: down"))
    paper = run_seed_check(protocol, tmp_path, lookup=lookup).missed[0]
    assert "openalex" not in paper.indexed
    assert paper.notes == ["openalex lookup failed: SearchError: down"]
    assert "- note: openalex lookup failed: SearchError: down" in to_markdown(
        run_seed_check(protocol, tmp_path, lookup=lookup)
    )


# --- the abstract of a missed paper (#66) -------------------------------------

ARXIV_DOI = "10.48550/arxiv.2305.08594"


def test_an_arxiv_preprint_gets_its_abstract_from_arxiv(tmp_path: Path) -> None:
    """OpenAlex has the preprint without an abstract: arXiv is asked, and the
    reasons then test the abstract, block by block."""
    protocol = parse_protocol(protocol_data(validation=[ARXIV_DOI]))
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: [], Q1_S2: []})
    lookup = FakeLookup(
        openalex=Found(indexed=True, title="Pairing customers and agents"),
        arxiv=Found(indexed=True, abstract="We use machine learning to pair them."),
    )
    paper = run_seed_check(protocol, tmp_path, lookup=lookup).missed[0]
    assert [source for source, _ in lookup.calls] == ["openalex", "arxiv"]
    assert paper.meta is not None
    assert paper.meta.abstract == "We use machine learning to pair them."
    assert paper.meta.origins == ["openalex", "arxiv"]
    assert [r.text for r in paper.reasons] == [
        "block 'setting': none of its terms is in the title or abstract"
    ]
    # arXiv is not one of the protocol's sources: its answer is no indexing.
    assert paper.indexed == {"openalex": True}


def test_without_arxiv_semantic_scholar_is_asked_for_the_abstract(
    tmp_path: Path,
) -> None:
    """A DOI that is not arXiv's skips arXiv; a title without DOI tries it
    first. Semantic Scholar is asked while no abstract is known."""
    protocol = parse_protocol(protocol_data())
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: [], Q1_S2: []})
    lookup = FakeLookup(
        openalex=Found(indexed=True),
        s2=Found(indexed=True, abstract="Call center staffing with AI."),
    )
    with_doi, by_title = run_seed_check(protocol, tmp_path, lookup=lookup).missed
    asked = [(source, seed.doi) for source, seed in lookup.calls]
    assert asked == [
        ("openalex", "10.1000/known.one"),
        ("semantic_scholar", "10.1000/known.one"),
        ("openalex", None),
        ("arxiv", None),
        ("semantic_scholar", None),
    ]
    for paper in (with_doi, by_title):
        assert paper.meta is not None
        assert paper.meta.abstract == "Call center staffing with AI."
        assert "semantic_scholar" in paper.meta.origins
        assert paper.indexed == {"openalex": True, "semantic_scholar": True}
    assert kinds(with_doi.reasons) == ["unknown"]


def test_an_abstract_in_the_corpus_costs_no_extra_lookup(tmp_path: Path) -> None:
    """The corpus is read first; only OpenAlex is then asked (for indexing)."""
    protocol = parse_protocol(protocol_data(validation=[ARXIV_DOI]))
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: [], Q1_S2: []})
    corpus = record("Pairing", doi=ARXIV_DOI, abstract="From snowballing.")
    (tmp_path / "corpus.jsonl").write_text(json.dumps(corpus) + "\n", "utf-8")
    lookup = FakeLookup(arxiv=Found(indexed=True, abstract="Never asked for."))
    paper = run_seed_check(protocol, tmp_path, lookup=lookup).missed[0]
    assert [source for source, _ in lookup.calls] == ["openalex"]
    assert paper.meta is not None and paper.meta.abstract == "From snowballing."


def test_arxiv_is_asked_by_id_else_by_exact_title() -> None:
    """An arXiv DOI gives the id to ask for; a title must match exactly."""
    feed = (FIXTURES / "arxiv_page1.xml").read_bytes()
    title = (
        "Improving Customer Experience in Call Centers with Intelligent "
        "Customer-Agent Pairing"
    )
    client, session = client_for([feed, feed, feed])
    lookup = ApiLookup(env={}, arxiv=ArxivConnector(client))
    by_id = lookup.arxiv(Seed(doi=ARXIV_DOI))
    assert session.calls[0]["params"] == {"id_list": "2305.08594", "max_results": 1}
    assert by_id.indexed and by_id.title == title and by_id.year == 2023
    assert by_id.abstract and by_id.abstract.startswith("Customer experience plays")
    by_title = lookup.arxiv(Seed(title=title.upper()))
    assert session.calls[1]["params"]["search_query"] == (
        'ti:"improving customer experience in call centers with intelligent '
        'customer agent pairing"'
    )
    assert by_title.abstract == by_id.abstract
    assert lookup.arxiv(Seed(title="Improving Customer Experience")).indexed is False
    # Neither an arXiv id nor a title: nothing to ask with.
    assert lookup.arxiv(Seed(doi="10.1000/x")).indexed is False
    assert len(session.calls) == 3


def test_an_arxiv_error_is_returned_not_raised() -> None:
    """A feed that cannot be read is an unknown answer with the reason."""
    client, _ = client_for([b"<feed"])
    found = ApiLookup(env={}, arxiv=ArxivConnector(client)).arxiv(Seed(doi=ARXIV_DOI))
    assert found.indexed is None and "malformed XML" in (found.error or "")


# --- live lookups over canned HTTP --------------------------------------------


class FakeResponse:
    """A canned JSON response."""

    def __init__(self, body: Any) -> None:
        self.status_code = 200
        self.headers: Dict[str, str] = {}
        self._body = body
        self.content = json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self) -> Any:
        return self._body


class FakeSession:
    """Serves canned bodies in order and records the requests."""

    def __init__(self, *bodies: Any) -> None:
        self.bodies = list(bodies)
        self.calls: List[Dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, "params": dict(kwargs.get("params") or {})})
        return FakeResponse(self.bodies.pop(0))


def openalex_client(*bodies: Any) -> Tuple[PoliteClient, FakeSession]:
    """A client that never sleeps, over a fake session."""
    session = FakeSession(*bodies)
    return PoliteClient(min_interval=0, session=session, sleep=lambda s: None), session


def test_openalex_lookup_reads_the_language() -> None:
    """The lookup asks OpenAlex for the language and reads it from the page."""
    work = {
        "id": "https://openalex.org/W9",
        "display_name": "Atendimento com IA",
        "publication_year": 2021,
        "language": "PT",
    }
    http, session = openalex_client(
        {"meta": {"count": 0}, "results": []},
        {"meta": {"count": 1}, "results": [work]},
    )
    lookup = ApiLookup(env={}, openalex=OpenAlexCitations(http))
    found = lookup.openalex(Seed(doi="10.1000/x", title="Atendimento com IA"))
    assert (found.indexed, found.year, found.language) == (True, 2021, "pt")
    assert "language" in session.calls[0]["params"]["select"].split(",")
    assert session.calls[1]["params"]["filter"].startswith("title.search:")


def test_a_lookup_error_is_returned_without_secrets() -> None:
    """A failed lookup gives an unknown answer; the API key is redacted."""

    class Failing(OpenAlexCitations):
        def lookup(self, work: Any, context: Any) -> Any:
            raise SearchError("refused key s3cr3t-key")

    lookup = ApiLookup(env={"OPENALEX_API_KEY": "s3cr3t-key"}, openalex=Failing())
    found = lookup.openalex(Seed(doi="10.1000/x"))
    assert found.indexed is None
    assert found.error is not None and "s3cr3t-key" not in found.error
    assert found.error.startswith("SearchError: refused key")


# --- the command ----------------------------------------------------------------


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run ``papervisor`` with ``argv`` and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def review(tmp_path: Path, found_all: bool) -> Tuple[Path, Path]:
    """A protocol file and an output folder with one run."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(protocol_data()), "utf-8")
    protocol = parse_protocol(protocol_data())
    records = [record("Whatever", doi="10.1000/known.one")]
    if found_all:
        records.append(record("Routing calls with machine learning", year=2020))
    out = tmp_path / "out"
    write_run(out, "20260101T000000Z", protocol, {Q1_OA: records, Q1_S2: []})
    return path, out


def test_cli_writes_the_report_and_fails_on_a_miss_only_if_asked(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """``check-seeds`` prints and writes the report; --fail-on-miss sets 1."""
    path, out = review(tmp_path, found_all=False)
    argv = ["protocol", "check-seeds", "--protocol", str(path), "--out", str(out)]
    assert run_cli(monkeypatch, *argv, "--offline") == 0
    printed = capsys.readouterr().out
    assert "**Found by at least one search: 1 of 2**" in printed
    assert "## Not found: Routing calls with machine learning" in printed
    report = json.loads((out / "seed_check.json").read_text("utf-8"))
    assert report["summary"] == {"found": 1, "total": 2}
    assert report["papers"][0]["found_by"] == [Q1_OA]
    assert report["papers"][1]["reasons"] == [
        {
            "kind": "block",
            "text": "block 'setting': none of its terms is in the title "
            "(no abstract known)",
            "scope": ["q1"],
        }
    ]
    assert report["methods_sentence"].startswith("The search found 1 of 2 papers")
    assert (out / "seed_check.md").read_text("utf-8").startswith("# Seed check")
    assert run_cli(monkeypatch, *argv, "--offline", "--fail-on-miss") == 1

    path, out = review(tmp_path / "all", found_all=True)
    argv = ["protocol", "check-seeds", "--protocol", str(path), "--out", str(out)]
    assert run_cli(monkeypatch, *argv, "--offline", "--fail-on-miss") == 0


def test_cli_uses_openalex_unless_offline(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """Without --offline a lookup is made; --offline makes none."""
    path, out = review(tmp_path, found_all=False)
    made: List[FakeLookup] = []

    def fake_api_lookup(env: Any) -> FakeLookup:
        made.append(FakeLookup(openalex=Found(indexed=False)))
        return made[-1]

    monkeypatch.setattr("papervisor.seedcheck.commands.ApiLookup", fake_api_lookup)
    argv = ["protocol", "check-seeds", "--protocol", str(path), "--out", str(out)]
    assert run_cli(monkeypatch, *argv, "--offline") == 0
    assert made == []
    assert run_cli(monkeypatch, *argv) == 0
    # The paper missed has a title and no DOI, and no abstract was found.
    assert [source for source, _ in made[0].calls] == [
        "openalex",
        "arxiv",
        "semantic_scholar",
    ]
    assert "not found on openalex by DOI or title (openalex)" in capsys.readouterr().out


def test_cli_reports_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """No runs yet: an error on stderr and status 1."""
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(protocol_data()), "utf-8")
    argv = ["protocol", "check-seeds", "--protocol", str(path), "--out", str(tmp_path)]
    assert run_cli(monkeypatch, *argv, "--offline") == 1
    assert "run 'papervisor search' first" in capsys.readouterr().err


def test_report_data_lists_columns_and_marks(tmp_path: Path) -> None:
    """The JSON lists every column with its run, and every paper's marks."""
    protocol = parse_protocol(protocol_data())
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: []})
    data = to_dict(run_seed_check(protocol, tmp_path), NOW)
    assert data["columns"][0] == {
        "query_id": "q1",
        "source": "openalex",
        "run": "20260101T000000Z",
        "stale": False,
        "capped": False,
    }
    assert data["papers"][0]["marks"] == {Q1_OA: False, Q1_S2: None}
    assert data["protocol"] == {"id": "review", "version": "1.1"}


# --- progress (#65) -----------------------------------------------------------


def test_progress_reports_each_lookup(tmp_path: Path) -> None:
    """One event when the results are read, one per lookup with its answer."""
    protocol = parse_protocol(protocol_data(validation=["10.1000/known.one"]))
    write_run(tmp_path, "20260101T000000Z", protocol, {Q1_OA: []})
    lookup = FakeLookup(openalex=Found(indexed=None, error="SearchError: down"))
    events: List[Any] = []
    run_seed_check(protocol, tmp_path, lookup=lookup, progress=events.append)
    assert [e.kind for e in events] == ["step", "lookup", "lookup"]
    assert events[1].message == (
        "  lookup 1: openalex, doi:10.1000/known.one ... failed: SearchError: down"
    )
    assert events[1].data["source"] == "openalex"
    assert events[2].message == (
        "  lookup 2: semantic_scholar, doi:10.1000/known.one ... not indexed"
    )


def test_cli_progress_goes_to_stderr_unless_quiet(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """``check-seeds`` prints progress on stderr; --quiet prints none."""
    path, out = review(tmp_path, found_all=False)
    argv = ["protocol", "check-seeds", "--protocol", str(path), "--out", str(out)]
    assert run_cli(monkeypatch, *argv, "--offline") == 0
    loud = capsys.readouterr()
    assert "Reading the latest search results" in loud.err
    assert "Reading the latest" not in loud.out
    assert run_cli(monkeypatch, *argv, "--offline", "--quiet") == 0
    quiet = capsys.readouterr()
    assert quiet.err == "" and quiet.out == loud.out
