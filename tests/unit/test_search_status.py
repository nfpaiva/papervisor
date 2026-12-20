"""What each query returned: the table of ``search-status`` and the search page (#62)."""

import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import yaml

from papervisor.cli import main
from papervisor.dedupe.runner import run_dedupe
from papervisor.protocol import load_protocol
from papervisor.protocol.queries import SourceQuery
from papervisor.search import Page, Record, SearchContext, SearchError
from papervisor.search.runner import run_search
from papervisor.searchstatus import cell_text, search_status

Titles = Dict[Tuple[str, str], List[str]]


def write_protocol(tmp_path: Path, **overrides: Any) -> Path:
    """A protocol of two queries on two sources, capped at 3 records."""
    data: Dict[str, Any] = {
        "id": "demo",
        "version": "1",
        "sources": ["openalex", "arxiv"],
        "max_results_per_query": 3,
        "blocks": {"a": ["call center"], "b": ["routing"]},
        "queries": {
            "q1": {"blocks": ["a", "b"], "title": "Routing"},
            "q2": {"blocks": ["a"]},
        },
        **overrides,
    }
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


class FakeSource:
    """Returns the titles given per (source, query), one page each.

    A list of three (the test protocol's cap) stands for a longer one: the
    source says it has five more.
    """

    def __init__(self, name: str, titles: Titles, error: Optional[str] = None) -> None:
        self.name, self.titles, self.error = name, titles, error

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        if self.error:
            raise SearchError(self.error)
        titles = self.titles.get((self.name, query.query_id), [])
        yield Page(
            raw=b"{}",
            raw_ext="json",
            records=[Record(title=title, year=2020) for title in titles],
            total_available=len(titles) + (5 if len(titles) >= 3 else 0),
            request={},
        )


def paper(n: int) -> str:
    """The title of test paper ``n`` (long enough to merge by title)."""
    return f"Paper number {n} on call center routing"


TITLES: Titles = {
    ("openalex", "q1"): [paper(1), paper(2)],
    ("openalex", "q2"): [paper(2), paper(3), paper(4)],
    ("arxiv", "q1"): [paper(1)],
    ("arxiv", "q2"): [],
}


def search(
    path: Path, out: Path, titles: Titles = TITLES, failing: Tuple[str, ...] = ()
) -> None:
    """Run the protocol's searches over fake sources, then merge."""
    run_search(
        load_protocol(path),
        path,
        out,
        lambda s: FakeSource(s, titles, "HTTP 503" if s in failing else None),
        env={},
    )
    run_dedupe("demo", out)


def cells(status: Any) -> Dict[str, str]:
    """Each cell's text, by ``query/source``."""
    return {
        f"{row.query_id}/{source}": cell_text(row.cells[source])
        for row in status.rows
        for source in status.sources
    }


def test_before_any_run_every_search_is_not_run(tmp_path: Path) -> None:
    """No runs folder: a table of dashes, and no corpus."""
    status = search_status(load_protocol(write_protocol(tmp_path)), tmp_path / "out")
    assert set(cells(status).values()) == {"-"}
    assert not status.runs and not status.has_corpus


def test_counts_per_source_match_run_json_and_the_corpus(tmp_path: Path) -> None:
    """Cells are run.json's counts; the totals count the merged corpus."""
    path, out = write_protocol(tmp_path), tmp_path / "out"
    search(path, out)
    status = search_status(load_protocol(path), out)
    (run_dir,) = (out / "runs").iterdir()
    run = json.loads((run_dir / "run.json").read_text("utf-8"))
    assert status.runs == [run_dir.name]
    for entry in run["queries"]:
        cell = next(r for r in status.rows if r.query_id == entry["query_id"]).cells[
            entry["source"]
        ]
        assert (cell.records, cell.status) == (entry["records"], "ok")
    q1, q2 = status.rows
    assert (q1.title, q1.in_corpus, q1.only) == ("Routing", 2, 1)  # paper 1 only
    assert (q2.in_corpus, q2.only) == (3, 2)  # papers 3 and 4 only
    assert cells(status)["q2/openalex"] == "3 cap"  # as many as its cap of 3
    assert cells(status)["q2/arxiv"] == "0"


def test_the_run_before_an_edit_and_a_failure_show(tmp_path: Path) -> None:
    """``was N`` after a rerun, ``*`` once the protocol changed, FAILED kept apart."""
    path, out = write_protocol(tmp_path), tmp_path / "out"
    search(path, out)
    fewer = {**TITLES, ("openalex", "q1"): [paper(1)]}
    search(path, out, fewer, failing=("arxiv",))
    status = search_status(load_protocol(path), out)
    shown = cells(status)
    assert shown["q1/openalex"] == "1 (was 2)"
    assert shown["q1/arxiv"] == "1 FAILED"  # the last good count, and the failure
    assert status.rows[0].cells["arxiv"].error == "SearchError: HTTP 503"
    assert len(status.runs) == 2 and status.edited == 0
    edited = write_protocol(tmp_path, blocks={"a": ["call center"], "b": ["dispatch"]})
    status = search_status(load_protocol(edited), out)
    shown = cells(status)
    assert shown["q1/openalex"] == "1 (was 2) *" and shown["q2/openalex"] == "3 cap"
    assert status.edited == 2  # q1 on both sources; q2 does not use block b


def test_a_source_that_never_worked_is_failed_without_a_count(tmp_path: Path) -> None:
    """No good run to show: just the failure."""
    path, out = write_protocol(tmp_path), tmp_path / "out"
    search(path, out, failing=("arxiv",))
    assert cells(search_status(load_protocol(path), out))["q1/arxiv"] == "FAILED"


def test_included_of_screened_per_query(tmp_path: Path) -> None:
    """Of a query's records with a decision, those currently included."""
    path, out = write_protocol(tmp_path), tmp_path / "out"
    search(path, out)
    corpus = [
        json.loads(line)
        for line in (out / "corpus.jsonl").read_text("utf-8").splitlines()
    ]
    decisions = {paper(1): "include", paper(2): "exclude", paper(3): "borderline"}
    for record in corpus:
        decision = decisions.get(record["title"])
        if decision:
            record["screening_history"] = [
                {"stage": "title_abstract", "decision": decision}
            ]
    status = search_status(load_protocol(path), out, corpus)
    q1, q2 = status.rows
    assert (q1.included, q1.screened, q1.precision) == (1, 2, 0.5)
    assert (q2.included, q2.screened) == (0, 2)  # excluded, borderline; one to screen
    removed = write_protocol(tmp_path, queries={"q2": {"blocks": ["a"]}})
    assert [r.query_id for r in search_status(load_protocol(removed), out).rows] == [
        "q2"
    ]


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run papervisor with argv and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def test_cli_search_status_prints_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """``search-status`` prints a row per query, before and after a search."""
    path, out = write_protocol(tmp_path), tmp_path / "out"
    argv = ["search-status", "--protocol", str(path), "--out", str(out)]
    assert run_cli(monkeypatch, *argv) == 0
    assert "No search run yet" in capsys.readouterr().out
    search(path, out)
    assert run_cli(monkeypatch, *argv) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == [
        "query",
        "openalex",
        "arxiv",
        "in",
        "corpus",
        "only",
        "this",
        "included/screened",
    ]
    assert lines[1].split() == ["q1", "2", "1", "2", "1", "0/0"]
    assert lines[2].split() == ["q2", "3", "cap", "0", "3", "2", "0/0"]
    assert "Latest of 1 search run(s)" in lines[4]
    assert (
        run_cli(
            monkeypatch, "search-status", "--protocol", "nope.yaml", "--out", str(out)
        )
        == 1
    )
