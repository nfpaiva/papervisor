"""Queries whose results mostly lack the query's terms are flagged (#67)."""

import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

from papervisor.cli import main
from papervisor.protocol import load_protocol
from papervisor.protocol.queries import SourceQuery
from papervisor.search import Page, Record, SearchContext
from papervisor.search.runner import run_search
from papervisor.search.termmatch import match_terms, warnings_of

from .test_search_runner import write_protocol

PAIRING = {"pairing": ["behavioral pairing", "behavioural pairing"]}


def records(matching: int, lacking: int, bare: int = 0) -> List[Record]:
    """Records: with the phrase, with an abstract lacking it, without abstract."""
    found = [
        Record(title=f"Study {i}", abstract="We use Behavioural-Pairing here.")
        for i in range(matching)
    ]
    found += [
        Record(title=f"Pairing of behavioral traits {i}", abstract="On pairing.")
        for i in range(lacking)
    ]
    return found + [Record(title=f"Untold {i}") for i in range(bare)]


def test_a_phrase_query_whose_results_mostly_lack_the_phrase_is_low() -> None:
    """The words apart are not the phrase: 2 of 280 match."""
    match = match_terms(PAIRING, records(2, 278))
    assert match is not None and match.low
    assert match.to_dict() == {
        "records": 280,
        "matched": 2,
        "no_abstract": 0,
        "blocks": {"pairing": 2},
        "low": True,
    }
    assert match.warning("q7/openalex") == (
        "q7/openalex: 2 of 280 records contain a term of block 'pairing'"
    )


def test_a_well_matched_query_is_not_low() -> None:
    """Most records have the phrase: case, hyphen and either spelling count."""
    match = match_terms(PAIRING, records(30, 10))
    assert match is not None and not match.low and match.matched == 30
    assert warnings_of([{"term_match": match.to_dict()}]) == []


def test_records_without_an_abstract_are_counted_apart() -> None:
    """A term may be in the abstract the source did not give: not held against."""
    match = match_terms(PAIRING, records(6, 4, bare=90))
    assert match is not None
    assert (match.matched, match.no_abstract, match.judged) == (6, 90, 10)
    assert not match.low  # 6 of the 10 that can be judged
    match = match_terms(PAIRING, records(2, 20, bare=5))
    assert match is not None and match.low
    assert match.warning("q7/arxiv").endswith(
        "2 of 27 records contain a term of block 'pairing'; "
        "5 more have no abstract to check"
    )
    titled = match_terms(PAIRING, [Record(title="Behavioral pairing at scale")])
    assert titled is not None and (titled.matched, titled.no_abstract) == (1, 0)


def test_a_handful_of_records_is_too_few_to_flag() -> None:
    """Under ten records that can be judged, no warning."""
    match = match_terms(PAIRING, records(0, 9))
    assert match is not None and match.matched == 0 and not match.low
    assert match_terms(PAIRING, records(0, 10)).low  # type: ignore[union-attr]


def test_every_block_of_the_query_must_match() -> None:
    """A record needs a term of each block; the warning names the weakest."""
    blocks = {"centre": ["call center", "contact centre"], "routing": ["routing"]}
    found = [
        Record(title="Routing in a call-center", abstract="x"),
        *(Record(title=f"Call center staffing {i}", abstract="x") for i in range(8)),
        *(Record(title=f"Vehicle routing {i}", abstract="x") for i in range(3)),
    ]
    match = match_terms(blocks, found)
    assert match is not None and match.low
    assert (match.matched, match.blocks) == (1, {"centre": 9, "routing": 4})
    assert match.warning("q1/openalex") == (
        "q1/openalex: 1 of 12 records contain a term of every block "
        "(block 'routing' is in 4)"
    )


def test_a_plural_matches_and_a_longer_word_does_not() -> None:
    """Terms match from the start of a word, as plain text."""
    blocks = {"centre": ["call center"], "routing": ["routing"]}
    plural = Record(title="Routing calls in Call-Centers")
    longer = Record(title="Rerouting in a call center", abstract="x")
    match = match_terms(blocks, [plural, longer])
    assert match is not None
    assert (match.matched, match.blocks) == (1, {"centre": 2, "routing": 1})


def test_a_phrase_is_not_matched_across_title_and_abstract() -> None:
    """Half in the title and half in the abstract is not the phrase."""
    split = Record(title="Analysis of behavioral", abstract="Pairing occurs elsewhere.")
    match = match_terms(PAIRING, [split])
    assert match is not None and match.matched == 0
    blocks = {"centre": ["call center"], "routing": ["routing"]}
    apart = Record(title="Call center operations", abstract="We study routing.")
    match = match_terms(blocks, [apart])  # different blocks, different fields
    assert match is not None and match.matched == 1


def test_a_raw_query_is_not_checked() -> None:
    """No blocks, nothing to check against."""
    assert match_terms({}, records(0, 50)) is None


class Scripted:
    """A source returning the records given per query."""

    def __init__(self, found: Dict[str, List[Record]]) -> None:
        self.found = found

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        yield Page(
            raw=b"{}",
            raw_ext="json",
            records=self.found[query.query_id],
            total_available=None,
            request={},
        )


def protocol_in(tmp_path: Path) -> Path:
    """A phrase query, a well-matched query and a raw one, on one source."""
    return write_protocol(
        tmp_path,
        sources=["openalex"],
        max_results_per_query=500,
        blocks={**PAIRING, "b": ["routing"]},
        queries={
            "q7": {"blocks": ["pairing"]},
            "q2": {"blocks": ["b"]},
            "q9": {"raw": {"openalex": "anything at all"}},
        },
    )


FOUND = {
    "q7": records(2, 278),
    "q2": [Record(title=f"Routing {i}", abstract="x") for i in range(20)],
    "q9": records(0, 30),
}


def entry_of(run: Dict[str, Any], query_id: str) -> Optional[Dict[str, Any]]:
    """A query's term figures in run.json."""
    (entry,) = [q for q in run["queries"] if q["query_id"] == query_id]
    return entry["term_match"]  # type: ignore[no-any-return]


def test_the_figures_and_the_warning_are_in_run_json(tmp_path: Path) -> None:
    """Per search its figures; per run the warnings; nothing is dropped."""
    path = protocol_in(tmp_path)
    result = run_search(
        load_protocol(path), path, tmp_path / "out", lambda s: Scripted(FOUND), env={}
    )
    warning = "q7/openalex: 2 of 280 records contain a term of block 'pairing'"
    assert result.term_warnings == [warning]
    run = json.loads((result.run_dir / "run.json").read_text("utf-8"))
    assert run["term_warnings"] == [warning]
    assert entry_of(run, "q7") == {
        "records": 280,
        "matched": 2,
        "no_abstract": 0,
        "blocks": {"pairing": 2},
        "low": True,
    }
    q2 = entry_of(run, "q2")
    assert q2 is not None and (q2["matched"], q2["low"]) == (20, False)
    assert entry_of(run, "q9") is None
    kept = (result.run_dir / "openalex" / "q7" / "records.jsonl").read_text("utf-8")
    assert len(kept.splitlines()) == 280


def test_the_search_summary_flags_the_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """``papervisor search`` prints the warning; a clean run prints none."""
    path = protocol_in(tmp_path)
    found = dict(FOUND)
    monkeypatch.setattr(
        "papervisor.search.default_connector", lambda s: Scripted(found)
    )
    argv = ["papervisor", "search", "--protocol", str(path), "--quiet"]
    for number, expected in ((1, True), (2, False)):
        monkeypatch.setattr("sys.argv", [*argv, "--out", str(tmp_path / f"o{number}")])
        with pytest.raises(SystemExit) as info:
            main()
        out = capsys.readouterr().out
        assert info.value.code == 0  # a warning is not a failure
        assert ("Warning: most records of these searches" in out) is expected
        assert (
            "  q7/openalex: 2 of 280 records contain a term of block 'pairing'" in out
        ) is expected
        found["q7"] = records(40, 2)
