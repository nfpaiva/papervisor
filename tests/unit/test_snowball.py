"""Citation snowballing (#34): sources over canned responses, runs over fakes."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest
import yaml

from papervisor.cli import main
from papervisor.corpus.prisma import compute_prisma
from papervisor.dedupe import run_dedupe
from papervisor.protocol import load_protocol
from papervisor.search import Page, PoliteClient, Record, SearchContext, SearchError
from papervisor.snowball import (
    BACKWARD,
    FORWARD,
    Lookup,
    OpenAlexCitations,
    SemanticScholarCitations,
    Settings,
    Work,
    plan_seeds,
    run_snowball,
)

NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
CONTEXT = SearchContext(env={})


# --- sources over canned HTTP responses ---------------------------------------


class FakeResponse:
    """A canned response."""

    def __init__(self, body: Any, status: int = 200) -> None:
        self.status_code = status
        self.headers: Dict[str, str] = {}
        self._body = body
        self.content = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self) -> Any:
        if isinstance(self._body, bytes):  # parsed as requests would
            return json.loads(self._body)
        return self._body


class FakeSession:
    """Serves canned (body, status) pairs in order and records the requests."""

    def __init__(self, responses: List[Tuple[Any, int]]) -> None:
        self.responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, "params": dict(kwargs.get("params") or {})})
        body, status = self.responses.pop(0)
        return FakeResponse(body, status)


def client(*responses: Tuple[Any, int]) -> Tuple[PoliteClient, FakeSession]:
    """A client that never sleeps, over a fake session."""
    session = FakeSession(list(responses))
    return PoliteClient(min_interval=0, session=session, sleep=lambda s: None), session


def oa_work(n: int, title: str = "", **fields: Any) -> Dict[str, Any]:
    """An OpenAlex work."""
    return {
        "id": f"https://openalex.org/W{n}",
        "display_name": title or f"Paper number {n} on routing",
        "publication_year": 2020,
        **fields,
    }


def oa_page(*works: Dict[str, Any]) -> Tuple[Any, int]:
    """An OpenAlex results page."""
    return {"meta": {"count": len(works)}, "results": list(works)}, 200


def test_openalex_follows_cited_by_and_cites_filters() -> None:
    """Backward uses cited_by:, forward cites:, capped at the limit."""
    http, session = client(oa_page(oa_work(2), oa_work(3)), oa_page(oa_work(4)))
    source = OpenAlexCitations(http)
    back = [r for p in source.neighbours("W1", BACKWARD, 5, CONTEXT) for r in p.records]
    forward = list(source.neighbours("W1", FORWARD, 1, CONTEXT))
    assert [r.source_ids["openalex"] for r in back] == ["W2", "W3"]
    assert session.calls[0]["params"]["filter"] == "cited_by:W1"
    assert session.calls[1]["params"]["filter"] == "cites:W1"
    assert session.calls[1]["params"]["per-page"] == 1
    assert forward[0].records[0].source_ids["openalex"] == "W4"


def test_openalex_lookup_by_doi_then_exact_title() -> None:
    """An unknown DOI falls back to the title, which must match exactly."""
    http, session = client(
        oa_page(),
        oa_page(
            oa_work(7, "Routing calls: a survey (extended)"),
            oa_work(8, "Routing calls, a survey"),
        ),
    )
    work = Work(doi="10.1000/x", title="Routing Calls - A Survey", year=2021)
    found = OpenAlexCitations(http).lookup(work, CONTEXT)
    assert found.record is not None and found.record.source_ids["openalex"] == "W8"
    assert len(found.pages) == 2
    assert session.calls[0]["params"]["filter"] == "doi:10.1000/x"
    assert session.calls[1]["params"]["filter"] == "title.search:routing calls a survey"


def s2_paper(n: int, **fields: Any) -> Dict[str, Any]:
    """A Semantic Scholar paper."""
    return {
        "paperId": f"p{n}",
        "title": f"Paper number {n} on routing",
        "year": 2020,
        **fields,
    }


def test_semantic_scholar_lookup_tries_doi_arxiv_then_title() -> None:
    """A 404 is 'not found', not an error; the arXiv id comes from the DOI."""
    http, session = client(
        ({"error": "Paper with id DOI:10.48550/arxiv.2101.00001 not found"}, 404),
        (s2_paper(5), 200),
    )
    work = Work(doi="10.48550/arxiv.2101.00001", title="Anything")
    found = SemanticScholarCitations(http).lookup(work, CONTEXT)
    assert (
        found.record is not None and found.record.source_ids["semantic_scholar"] == "p5"
    )
    assert session.calls[0]["url"].endswith("/paper/DOI:10.48550/arxiv.2101.00001")
    assert session.calls[1]["url"].endswith("/paper/ARXIV:2101.00001")

    http, session = client(({"error": "Title match not found"}, 404))
    missing = SemanticScholarCitations(http).lookup(
        Work(title="Nothing like it"), CONTEXT
    )
    assert missing.record is None and len(missing.pages) == 1
    assert session.calls[0]["params"]["query"] == "Nothing like it"


def test_semantic_scholar_pages_references_and_skips_unresolved() -> None:
    """References follow ``next``; entries without a paperId are dropped."""
    http, session = client(
        (
            {
                "offset": 0,
                "next": 2,
                "data": [
                    {"citedPaper": s2_paper(1)},
                    {"citedPaper": {"paperId": None, "title": "x"}},
                ],
            },
            200,
        ),
        ({"offset": 2, "data": [{"citedPaper": s2_paper(3)}]}, 200),
    )
    pages = list(SemanticScholarCitations(http).neighbours("p0", BACKWARD, 10, CONTEXT))
    assert [r.source_ids["semantic_scholar"] for p in pages for r in p.records] == [
        "p1",
        "p3",
    ]
    assert session.calls[0]["url"].endswith("/paper/p0/references")
    assert session.calls[1]["params"]["offset"] == 2
    assert session.calls[1]["params"]["limit"] == 8


def test_semantic_scholar_withheld_references_are_noted() -> None:
    """A null list (publisher elided the references) is a note, not an error."""
    http, _ = client(({"data": None, "citingPaperInfo": {"title": "x"}}, 200))
    [page] = SemanticScholarCitations(http).neighbours("p0", BACKWARD, 10, CONTEXT)
    assert page.records == [] and "withheld by the publisher" in (page.note or "")


def test_semantic_scholar_citations_stop_below_the_offset_limit() -> None:
    """offset + limit must stay below 10,000, so a huge cap stops there."""
    entries = [{"citingPaper": s2_paper(i)} for i in range(3)]
    http, session = client(
        *[({"next": 1000 * (i + 1), "data": entries}, 200) for i in range(10)]
    )
    pages = list(
        SemanticScholarCitations(http).neighbours("p0", FORWARD, 50_000, CONTEXT)
    )
    assert len(pages) == 10
    last = session.calls[-1]["params"]
    assert session.calls[-1]["url"].endswith("/paper/p0/citations")
    assert last["offset"] + last["limit"] == 9_999


# --- runs over a fake citation graph --------------------------------------------


def rec(n: int, source: str = "openalex", doi: Optional[str] = None) -> Record:
    """Work ``n`` as ``source`` returns it."""
    key = "openalex" if source == "openalex" else "semantic_scholar"
    sid = f"W{n}" if source == "openalex" else f"p{n}"
    return Record(
        title=f"Paper number {n} on routing",
        doi=doi,
        year=2020,
        source_ids={key: sid},
    )


class FakeSource:
    """A citation graph in memory: (source id, direction) -> records."""

    def __init__(
        self,
        name: str,
        graph: Dict[Tuple[str, str], List[Record]],
        by_doi: Optional[Dict[str, Record]] = None,
        fail: Tuple[str, ...] = (),
    ) -> None:
        self.name = name
        self.graph = graph
        self.by_doi = by_doi or {}
        self.fail = fail
        self.expanded: List[Tuple[str, str]] = []
        self.looked_up: List[Work] = []

    def lookup(self, work: Work, context: SearchContext) -> Lookup:
        self.looked_up.append(work)
        record = self.by_doi.get(work.doi or "")
        page = Page(raw=b"{}", raw_ext="json", records=[record] if record else [])
        return Lookup(record, [page])

    def neighbours(
        self, source_id: str, direction: str, limit: int, context: SearchContext
    ) -> Iterator[Page]:
        self.expanded.append((source_id, direction))
        if source_id in self.fail:
            raise SearchError("HTTP 500: boom")
        records = self.graph.get((source_id, direction), [])
        yield Page(
            raw=json.dumps([r.title for r in records]).encode(),
            raw_ext="json",
            records=records[:limit],
            total_available=len(records),
            # "page" as OpenAlex sends it without a key (page numbers).
            request={"id": source_id, "direction": direction, "page": 1},
        )


def write_protocol(tmp_path: Path, seeds: Optional[List[Any]] = None) -> Path:
    """A minimal protocol with id 'demo'."""
    data: Dict[str, Any] = {
        "id": "demo",
        "version": "1",
        "sources": ["openalex", "arxiv"],
        "blocks": {"a": ["call center"]},
        "queries": {"q1": {"blocks": ["a"]}},
    }
    if seeds:
        data["seeds"] = seeds
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def corpus_record(n: int, decision: Optional[str], **fields: Any) -> Dict[str, Any]:
    """A searched corpus record for work ``n``."""
    data = rec(n).to_dict()
    data.update(
        found_by=[{"source": "openalex", "query_id": "q1", "run": "r0"}],
        screen_decision=decision,
        aliases=[],
        **fields,
    )
    return data


def write_corpus(out: Path, records: List[Dict[str, Any]]) -> None:
    """Write corpus.jsonl."""
    out.mkdir(parents=True, exist_ok=True)
    lines = "".join(json.dumps(r) + "\n" for r in records)
    (out / "corpus.jsonl").write_text(lines, encoding="utf-8")


def snowball(
    tmp_path: Path,
    corpus: List[Dict[str, Any]],
    sources: Dict[str, Any],
    seeds: Optional[List[Any]] = None,
    progress: Optional[Callable[[str], None]] = None,
    **settings: Any,
) -> Any:
    """Run a snowball into tmp_path/out over fake sources."""
    out = tmp_path / "out"
    write_corpus(out, corpus)
    path = write_protocol(tmp_path, seeds)
    return run_snowball(
        load_protocol(path),
        path,
        out,
        corpus,
        Settings(sources=list(sources), **settings),
        lambda name: sources[name],
        env={},
        now=NOW,
        progress=progress,
    )


def written(result: Any, source: str = "openalex") -> Dict[str, Dict[str, Any]]:
    """The records a run wrote for ``source``, by source id."""
    path = result.run_dir / source / "snowball" / "records.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    return {r["source_ids"][source]: r for r in records}


def test_included_records_are_expanded_both_ways(tmp_path: Path) -> None:
    """Only includes are seeds; found records carry snowball provenance."""
    oa = FakeSource(
        "openalex",
        {("W1", BACKWARD): [rec(2), rec(9)], ("W1", FORWARD): [rec(3), rec(1)]},
    )
    corpus = [
        corpus_record(1, "include"),
        corpus_record(9, "exclude"),
        corpus_record(8, None),
    ]
    result = snowball(tmp_path, corpus, {"openalex": oa})
    assert oa.expanded == [("W1", BACKWARD), ("W1", FORWARD)]
    assert oa.looked_up == []  # the corpus record already had its OpenAlex id
    found = written(result)
    assert set(found) == {"W2", "W3", "W9"}  # W1 citing itself is dropped
    assert found["W2"]["found_by"] == []
    assert found["W2"]["snowball"] == [
        {
            "direction": "backward",
            "from_record_id": corpus[0]["record_id"],
            "from_source_id": "openalex:w1",
            "source": "openalex",
        }
    ]
    assert found["W3"]["snowball"][0]["direction"] == "forward"
    run = json.loads((result.run_dir / "run.json").read_text())
    assert run["kind"] == "snowball" and run["protocol"]["id"] == "demo"
    assert run["counts"]["records_total"] == 3
    assert [e["records"] for e in run["expansions"]] == [2, 1]
    assert (result.run_dir / "openalex" / "snowball" / "page_0001.json").is_file()


def test_protocol_seeds_are_looked_up_and_added(tmp_path: Path) -> None:
    """A seed outside the corpus is written with a 'seed' entry; one inside
    is expanded as that corpus record, once."""
    seed = rec(5, doi="10.1000/seed")
    oa = FakeSource(
        "openalex",
        {("W5", BACKWARD): [rec(6)], ("W1", BACKWARD): [rec(2)]},
        by_doi={"10.1000/seed": seed},
    )
    corpus = [corpus_record(1, "include", doi="10.1000/one")]
    result = snowball(
        tmp_path,
        corpus,
        {"openalex": oa},
        seeds=["10.1000/one", "10.1000/seed", {"doi": "10.1000/missing"}],
        directions=[BACKWARD],
    )
    assert oa.expanded == [("W1", BACKWARD), ("W5", BACKWARD)]
    found = written(result)
    assert found["W5"]["snowball"] == [
        {"direction": "seed", "from_record_id": None, "source": "openalex"}
    ]
    assert found["W6"]["snowball"][0]["from_record_id"] == "doi:10.1000/seed"
    run = json.loads((result.run_dir / "run.json").read_text())
    assert run["counts"]["seeds"] == 3 and run["counts"]["seeds_not_found"] == 1
    lookups = {s["record_id"]: s["lookups"] for s in run["starts"]}
    assert lookups[corpus[0]["record_id"]] == {}  # has an OpenAlex id: no lookup
    assert [p["file"] for p in lookups["doi:10.1000/seed"]["openalex"]] == [
        "openalex/snowball/page_0002.json"  # after W1's expansion
    ]
    assert len(lookups[None]["openalex"]) == 1  # not found, but asked
    first = run["expansions"][0]["pages"][0]
    assert first["file"] == "openalex/snowball/page_0001.json"
    assert first["request"] == {"id": "W1", "direction": BACKWARD, "page": 1}


def test_depth_two_expands_new_records_only_with_known_ids(tmp_path: Path) -> None:
    """Level 2 expands what level 1 found, never corpus records or repeats."""
    oa = FakeSource(
        "openalex",
        {
            ("W1", FORWARD): [rec(2), rec(3), rec(4)],
            ("W2", FORWARD): [rec(5), rec(1)],
        },
    )
    s2 = FakeSource("semantic_scholar", {("p1", FORWARD): [rec(2, "s2")]})
    corpus = [
        corpus_record(
            1, "include", source_ids={"openalex": "W1", "semantic_scholar": "p1"}
        ),
        corpus_record(3, "exclude"),
    ]
    result = snowball(
        tmp_path,
        corpus,
        {"openalex": oa, "semantic_scholar": s2},
        directions=[FORWARD],
        depth=2,
        max_per_record=2,
    )
    # W4 is past the cap; W3 is in the corpus; W2 was found on both sources
    # but has no DOI to tie them, so each source expands its own copy. W1,
    # found again citing W2, is written (a new link) but not expanded again.
    assert oa.expanded == [("W1", FORWARD), ("W2", FORWARD)]
    assert s2.expanded == [("p1", FORWARD), ("p2", FORWARD)]
    assert s2.looked_up == [] and oa.looked_up == []
    assert set(written(result)) == {"W1", "W2", "W3", "W5"}
    capped = [
        e
        for e in result.expansions
        if e.total_available and e.total_available > e.records
    ]
    assert len(capped) == 1


def test_a_failed_expansion_is_recorded_and_the_run_goes_on(tmp_path: Path) -> None:
    """One source error does not stop the other expansions."""
    oa = FakeSource("openalex", {("W2", BACKWARD): [rec(7)]}, fail=("W1",))
    corpus = [corpus_record(1, "include"), corpus_record(2, "include")]
    result = snowball(tmp_path, corpus, {"openalex": oa}, directions=[BACKWARD])
    assert [e.status for e in result.expansions] == ["error", "ok"]
    assert "HTTP 500" in (result.failed[0].error or "")
    assert set(written(result)) == {"W7"}


def test_retries_are_reported_while_the_client_waits(tmp_path: Path) -> None:
    """An HTTP 429 says how long the wait is, as search does (#97)."""
    http, _ = client(({"message": "Too Many Requests"}, 429), ({"data": []}, 200))
    s2 = SemanticScholarCitations(http)
    http.on_retry = earlier = lambda problem, wait: None
    corpus = [corpus_record(1, "include", source_ids={"semantic_scholar": "p1"})]
    lines: List[str] = []
    result = snowball(
        tmp_path,
        corpus,
        {"semantic_scholar": s2},
        directions=[BACKWARD],
        progress=lines.append,
    )
    assert lines == [
        "backward Paper number 1 on routing on semantic_scholar",
        "  semantic_scholar: HTTP 429, retrying in 2 s",
    ]
    assert [e.status for e in result.expansions] == ["ok"]
    assert http.on_retry is earlier  # the hook lasts only for the run


def test_openalex_retries_are_reported_too(tmp_path: Path) -> None:
    """OpenAlex's client is its search connector's."""
    http, _ = client(({}, 503), oa_page(oa_work(2)))
    oa = OpenAlexCitations(http)
    assert oa.client is http
    lines: List[str] = []
    snowball(
        tmp_path,
        [corpus_record(1, "include")],
        {"openalex": oa},
        directions=[FORWARD],
        progress=lines.append,
    )
    assert "  openalex: HTTP 503, retrying in 2 s" in lines
    assert http.on_retry is None


def test_snowballed_records_go_through_dedupe_and_prisma(tmp_path: Path) -> None:
    """New records join the corpus as 'other methods'; ids are resolved."""
    oa = FakeSource(
        "openalex",
        {("W1", BACKWARD): [rec(2, doi="10.1000/two")], ("W2", BACKWARD): [rec(4)]},
    )
    s2 = FakeSource(
        "semantic_scholar", {("p1", BACKWARD): [rec(2, "s2", doi="10.1000/two")]}
    )
    corpus = [
        corpus_record(
            1, "include", source_ids={"openalex": "W1", "semantic_scholar": "p1"}
        ),
        corpus_record(4, "exclude"),
    ]
    snowball(
        tmp_path,
        corpus,
        {"openalex": oa, "semantic_scholar": s2},
        directions=[BACKWARD],
        depth=2,
    )
    out = tmp_path / "out"
    result = run_dedupe("demo", out, now=NOW)
    records = {r["record_id"]: r for r in result.records}
    two = records["doi:10.1000/two"]
    assert two["found_by"] == [] and two["source_ids"] == {
        "openalex": "W2",
        "semantic_scholar": "p2",
    }
    assert {e["source"] for e in two["snowball"]} == {"openalex", "semantic_scholar"}
    four = records[corpus[1]["record_id"]]
    assert four["screen_decision"] == "exclude"
    assert four["snowball"] == [
        {
            "direction": "backward",
            "from_record_id": "doi:10.1000/two",
            "source": "openalex",
        }
    ]
    prisma = compute_prisma(result.records)
    assert prisma["identification"]["other_methods"] == {"snowballing": 1}
    assert prisma["screening"]["records_screened"] == 3


def test_snowball_links_follow_merged_ids(tmp_path: Path) -> None:
    """A seed named by a t: id that dedupe makes an alias is re-pointed."""
    seed = Record(
        title="Paper number 5 on routing", year=2020, source_ids={"openalex": "W5"}
    )
    oa = FakeSource(
        "openalex", {("W5", BACKWARD): [rec(6)]}, by_doi={"10.1000/s": seed}
    )
    snowball(tmp_path, [], {"openalex": oa}, seeds=["10.1000/s"], directions=[BACKWARD])
    out = tmp_path / "out"
    later = corpus_record(5, None, doi="10.1000/five", record_id="doi:10.1000/five")
    write_corpus(out, [later])
    result = run_dedupe("demo", out, now=NOW)
    six = next(r for r in result.records if r["source_ids"].get("openalex") == "W6")
    assert six["snowball"][0]["from_record_id"] == "doi:10.1000/five"


def test_plan_seeds_matches_protocol_seeds_by_title(tmp_path: Path) -> None:
    """A title seed with a year matches the corpus record of that title."""
    protocol = load_protocol(
        write_protocol(
            tmp_path,
            [{"title": "Paper Number 1 on Routing!", "year": 2020}, "Another paper"],
        )
    )
    starts = plan_seeds(protocol, [corpus_record(1, "exclude")])
    assert [(s.origin, s.record_id) for s in starts] == [
        ("corpus", corpus_record(1, None)["record_id"]),
        ("protocol", None),
    ]


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run papervisor with argv and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def test_cli_dry_run_and_nothing_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The dry run lists seeds; without includes or seeds it is an error."""
    out = tmp_path / "out"
    protocol = str(write_protocol(tmp_path))
    write_corpus(out, [corpus_record(1, "exclude")])
    assert (
        run_cli(monkeypatch, "snowball", "--protocol", protocol, "--out", str(out)) == 1
    )
    assert "nothing to snowball from" in capsys.readouterr().err
    write_corpus(out, [corpus_record(1, "include")])
    argv = ["snowball", "--protocol", protocol, "--out", str(out), "--dry-run"]
    assert run_cli(monkeypatch, *argv, "--max-per-record", "50") == 0
    printed = capsys.readouterr().out
    assert "1 seeds x 1 sources x 2 directions: up to 100 records" in printed
    assert not (out / "runs").exists()
    assert run_cli(monkeypatch, *argv, "--depth", "0") == 2


def test_cli_runs_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A real run (over a fake source) prints the summary and next step."""
    out = tmp_path / "out"
    protocol = str(write_protocol(tmp_path))
    write_corpus(out, [corpus_record(1, "include")])
    oa = FakeSource("openalex", {("W1", FORWARD): [rec(2)]})
    monkeypatch.setattr(
        "papervisor.snowball.commands.default_citation_source", lambda name: oa
    )
    argv = [
        "snowball",
        "--protocol",
        protocol,
        "--out",
        str(out),
        "--direction",
        "forward",
    ]
    assert run_cli(monkeypatch, *argv) == 0
    printed = capsys.readouterr().out
    assert "records found: openalex 1" in printed and "papervisor dedupe" in printed


def test_a_looked_up_seed_found_again_is_not_expanded_twice(tmp_path: Path) -> None:
    """At depth 2, a protocol seed that its own references cite back is known."""
    seed = rec(5)  # no DOI: only the id the lookup found identifies it
    oa = FakeSource(
        "openalex",
        {("W5", FORWARD): [rec(6)], ("W6", FORWARD): [rec(5)]},
        by_doi={"10.1000/s": seed},
    )
    snowball(
        tmp_path,
        [],
        {"openalex": oa},
        seeds=["10.1000/s"],
        directions=[FORWARD],
        depth=3,
    )
    assert oa.expanded == [("W5", FORWARD), ("W6", FORWARD)]


# --- identity follows dedupe's rules (review of #43) ---------------------------


def test_the_latest_snowball_run_gives_the_metadata(tmp_path: Path) -> None:
    """Without found_by, the run folder still breaks ties: newest wins."""
    out = tmp_path / "out"
    path = write_protocol(tmp_path)
    corpus = [corpus_record(1, "include")]
    write_corpus(out, corpus)
    for count, hour in ((5, 1), (12, 2)):
        found = rec(2)
        found.cited_by_count = count
        oa = FakeSource("openalex", {("W1", BACKWARD): [found]})
        run_snowball(
            load_protocol(path),
            path,
            out,
            corpus,
            Settings(sources=["openalex"], directions=[BACKWARD]),
            lambda name: oa,
            env={},
            now=NOW.replace(hour=hour),
        )
    result = run_dedupe("demo", out, now=NOW)
    two = next(r for r in result.records if r["source_ids"].get("openalex") == "W2")
    assert two["cited_by_count"] == 12
    assert all("_run" not in r for r in result.records)


def test_a_seed_doi_never_matches_another_doi_by_title(tmp_path: Path) -> None:
    """Same title and year but another DOI: the seed is its own report."""
    protocol = load_protocol(
        write_protocol(
            tmp_path,
            [{"doi": "10.1000/x", "title": "Paper number 1 on routing", "year": 2020}],
        )
    )
    starts = plan_seeds(protocol, [corpus_record(1, "exclude", doi="10.1000/y")])
    assert [(s.origin, s.work.doi) for s in starts] == [("protocol", "10.1000/x")]


def test_a_corpus_record_known_only_by_title_is_not_expanded(tmp_path: Path) -> None:
    """A screened record without DOI or source ids is still recognised."""
    from_scholar = {**corpus_record(9, "exclude"), "source_ids": {}}
    oa = FakeSource(
        "openalex", {("W1", FORWARD): [rec(9), rec(2)], ("W2", FORWARD): [rec(3)]}
    )
    snowball(
        tmp_path,
        [corpus_record(1, "include"), from_scholar],
        {"openalex": oa},
        directions=[FORWARD],
        depth=2,
    )
    assert oa.expanded == [("W1", FORWARD), ("W2", FORWARD)]


def test_a_journal_article_sharing_its_preprints_arxiv_id_is_expanded(
    tmp_path: Path,
) -> None:
    """Another DOI and preprint status: not the corpus preprint."""
    preprint = {
        **corpus_record(7, None, doi="10.48550/arxiv.2101.00007"),
        "is_preprint": True,
        "source_ids": {"arxiv": "2101.00007"},
    }
    article = Record(
        title="Paper number 7 on routing",
        doi="10.1000/journal",
        year=2021,
        source_ids={"semantic_scholar": "p7", "arxiv": "2101.00007"},
    )
    s2 = FakeSource(
        "semantic_scholar",
        {("p1", FORWARD): [article], ("p7", FORWARD): [rec(8, "s2")]},
    )
    seed = corpus_record(1, "include", source_ids={"semantic_scholar": "p1"})
    snowball(
        tmp_path,
        [seed, preprint],
        {"semantic_scholar": s2},
        directions=[FORWARD],
        depth=2,
    )
    assert s2.expanded == [("p1", FORWARD), ("p7", FORWARD)]


def test_same_title_parents_keep_their_own_descendants(tmp_path: Path) -> None:
    """Two 'Introduction' papers of one year share a t: id; links still
    point at the right one after dedupe gives the second a #2 suffix."""
    intro = [
        Record(title="Introduction", year=2020, source_ids={"openalex": f"W{n}"})
        for n in (2, 3)
    ]
    oa = FakeSource(
        "openalex",
        {
            ("W1", FORWARD): intro,
            ("W2", FORWARD): [rec(4)],
            ("W3", FORWARD): [rec(5)],
        },
    )
    snowball(
        tmp_path,
        [corpus_record(1, "include")],
        {"openalex": oa},
        directions=[FORWARD],
        depth=2,
    )
    result = run_dedupe("demo", tmp_path / "out", now=NOW)
    by_source = {r["source_ids"].get("openalex"): r for r in result.records}
    assert by_source["W2"]["record_id"] != by_source["W3"]["record_id"]
    for child, parent in (("W4", "W2"), ("W5", "W3")):
        [entry] = by_source[child]["snowball"]
        assert entry["from_record_id"] == by_source[parent]["record_id"]
        assert "from_source_id" not in entry


def test_a_title_seed_matches_an_included_preprint(tmp_path: Path) -> None:
    """A seed says nothing about being a preprint: it still matches one."""
    preprint = corpus_record(1, "include", is_preprint=True)
    protocol = load_protocol(write_protocol(tmp_path, ["Paper number 1 on routing"]))
    starts = plan_seeds(protocol, [preprint])
    assert [(s.origin, s.record_id) for s in starts] == [
        ("corpus", preprint["record_id"])
    ]


def test_a_report_expanded_on_one_source_is_still_followed_on_another(
    tmp_path: Path,
) -> None:
    """B, expanded on OpenAlex at level 2, turns up on Semantic Scholar at
    level 2 too (via C): its Semantic Scholar id is followed at level 3."""
    oa = FakeSource("openalex", {("W1", FORWARD): [rec(2, doi="10.1000/b")]})
    s2 = FakeSource(
        "semantic_scholar",
        {
            ("p1", FORWARD): [rec(3, "s2")],
            ("p3", FORWARD): [rec(2, "s2", doi="10.1000/b")],
        },
    )
    seed = corpus_record(
        1, "include", source_ids={"openalex": "W1", "semantic_scholar": "p1"}
    )
    snowball(
        tmp_path,
        [seed],
        {"openalex": oa, "semantic_scholar": s2},
        directions=[FORWARD],
        depth=3,
    )
    assert oa.expanded == [("W1", FORWARD), ("W2", FORWARD)]
    assert s2.expanded == [("p1", FORWARD), ("p3", FORWARD), ("p2", FORWARD)]


def test_a_record_without_doi_does_not_bridge_two_dois(tmp_path: Path) -> None:
    """Same title and year, but two DOIs: both Semantic Scholar records are
    followed, even though the DOI-less OpenAlex copy matches each."""
    oa = FakeSource("openalex", {("W1", FORWARD): [rec(2)]})
    s2 = FakeSource(
        "semantic_scholar",
        {
            ("p1", FORWARD): [
                Record(
                    title="Paper number 2 on routing",
                    doi="10.1000/x",
                    year=2020,
                    source_ids={"semantic_scholar": "px"},
                ),
                Record(
                    title="Paper number 2 on routing",
                    doi="10.1000/y",
                    year=2020,
                    source_ids={"semantic_scholar": "py"},
                ),
            ]
        },
    )
    seed = corpus_record(
        1, "include", source_ids={"openalex": "W1", "semantic_scholar": "p1"}
    )
    snowball(
        tmp_path,
        [seed],
        {"openalex": oa, "semantic_scholar": s2},
        directions=[FORWARD],
        depth=2,
    )
    assert sorted(s2.expanded) == [("p1", FORWARD), ("px", FORWARD), ("py", FORWARD)]
    assert oa.expanded == [("W1", FORWARD), ("W2", FORWARD)]


def test_a_title_fallback_never_accepts_another_doi() -> None:
    """After a DOI miss, a same-title work with another DOI is rejected."""
    http, _ = client(
        oa_page(),
        oa_page(
            oa_work(8, "Routing calls, a survey", doi="https://doi.org/10.1000/other")
        ),
    )
    work = Work(doi="10.1000/x", title="Routing calls, a survey")
    assert OpenAlexCitations(http).lookup(work, CONTEXT).record is None


def test_an_unreadable_page_is_kept_and_the_run_goes_on(tmp_path: Path) -> None:
    """A body that cannot be read is saved as .failed (redacted) and listed."""
    http, _ = client(
        ({"offset": 0, "next": 1, "data": [{"citedPaper": s2_paper(7)}]}, 200),
        (b"<html>bad gateway, x-api-key: s3cr3t-key</html>", 200),
    )
    corpus = [corpus_record(1, "include", source_ids={"semantic_scholar": "p1"})]
    out = tmp_path / "out"
    write_corpus(out, corpus)
    path = write_protocol(tmp_path)
    result = run_snowball(
        load_protocol(path),
        path,
        out,
        corpus,
        Settings(sources=["semantic_scholar"], directions=[BACKWARD]),
        lambda name: SemanticScholarCitations(http),
        env={"SEMANTIC_SCHOLAR_API_KEY": "s3cr3t-key"},
        now=NOW,
    )
    [expansion] = result.expansions
    assert expansion.status == "error" and "JSONDecodeError" in (expansion.error or "")
    assert [p["file"] for p in expansion.pages] == [
        "semantic_scholar/snowball/page_0001.json",
        "semantic_scholar/snowball/page_0002.failed.json",
    ]
    assert expansion.pages[1]["request"]["offset"] == 1
    failed = result.run_dir / expansion.pages[1]["file"]
    assert failed.read_bytes() == b"<html>bad gateway, x-api-key: ***</html>"
    assert set(written(result, "semantic_scholar")) == {"p7"}
    assert "s3cr3t-key" not in (result.run_dir / "run.json").read_text()


def test_an_unreadable_lookup_is_kept_with_its_seed(tmp_path: Path) -> None:
    """A seed whose lookup could not be read lists the saved page and request."""
    http, _ = client((b"<html>bad gateway</html>", 200))
    out = tmp_path / "out"
    write_corpus(out, [])
    path = write_protocol(tmp_path, seeds=["10.1000/seed"])
    result = run_snowball(
        load_protocol(path),
        path,
        out,
        [],
        Settings(sources=["semantic_scholar"], directions=[BACKWARD]),
        lambda name: SemanticScholarCitations(http),
        env={},
        now=NOW,
    )
    run = json.loads((result.run_dir / "run.json").read_text())
    [seed] = run["starts"]
    assert "JSONDecodeError" in seed["unresolved"]["semantic_scholar"]
    [failed] = seed["lookups"]["semantic_scholar"]
    assert failed["file"] == "semantic_scholar/snowball/page_0001.failed.json"
    assert failed["request"]["url"].endswith("/paper/DOI:10.1000/seed")
    assert (result.run_dir / failed["file"]).read_bytes() == b"<html>bad gateway</html>"


def test_semantic_scholar_error_bodies_are_not_empty_answers() -> None:
    """A JSON body without the paper or list is an error carrying the body."""
    for call in (
        lambda s: s.lookup(Work(doi="10.1/x"), CONTEXT),
        lambda s: list(s.neighbours("p0", BACKWARD, 10, CONTEXT)),
    ):
        http, _ = client(({"message": "Internal error"}, 200))
        with pytest.raises(SearchError, match="without") as raised:
            call(SemanticScholarCitations(http))
        assert raised.value.raw == b'{"message": "Internal error"}'
