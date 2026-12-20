"""Deduplication: matching rules, merging, preprint links, reruns, CLI."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from papervisor.cli import main
from papervisor.dedupe import DedupeError, run_dedupe
from papervisor.dedupe.corpus import atomic_write
from papervisor.dedupe.matching import Item, _Groups, _title_author_pairs, cluster
from papervisor.search.records import Record

NOW = datetime(2026, 12, 8, 22, 0, 0, tzinfo=timezone.utc)
TITLE = "Deep reinforcement learning for call center routing"


def add_run(
    out: Path, run_id: str, records: List[Record], protocol_id: str = "demo"
) -> None:
    """Write a search run holding ``records`` (source/query from found_by)."""
    run_dir = out / "runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps({"run_id": run_id, "protocol": {"id": protocol_id}}),
        encoding="utf-8",
    )
    for record in records:
        source, query_id = record.found_by[0]["source"], record.found_by[0]["query_id"]
        record.found_by = [{"source": source, "query_id": query_id, "run": run_id}]
        path = run_dir / source / query_id / "records.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record.to_dict()) + "\n")


def rec(source: str, query_id: str = "q1", **fields: Any) -> Record:
    """A search record found by ``source`` for ``query_id``."""
    fields.setdefault("title", TITLE)
    return Record(found_by=[{"source": source, "query_id": query_id}], **fields)


def corpus(out: Path) -> List[Dict[str, Any]]:
    """Read corpus.jsonl."""
    lines = (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def dedupe(out: Path) -> Any:
    """Run deduplication for protocol 'demo'."""
    return run_dedupe("demo", out, now=NOW)


# --- matching and merging -----------------------------------------------------


def test_same_doi_merges_and_keeps_the_most_complete_metadata(tmp_path: Path) -> None:
    """Across sources a DOI match merges; empty fields fill from the others."""
    add_run(
        tmp_path,
        "r1",
        [
            rec("arxiv", doi="10.1000/X", year=2020, abstract="From arXiv."),
            rec(
                "openalex",
                doi="https://doi.org/10.1000/x",
                year=2020,
                authors=["Ana Silva"],
                venue="J. Ops",
                cited_by_count=7,
                source_ids={"openalex": "W1"},
            ),
            rec(
                "semantic_scholar",
                "q2",
                doi="doi:10.1000/x",
                url="https://s2/x",
                source_ids={"semantic_scholar": "S1"},
            ),
        ],
    )
    result = dedupe(tmp_path)
    [record] = corpus(tmp_path)
    assert record["record_id"] == "doi:10.1000/x"
    assert record["venue"] == "J. Ops" and record["abstract"] == "From arXiv."
    assert record["url"] == "https://s2/x"
    assert record["source_ids"] == {"openalex": "W1", "semantic_scholar": "S1"}
    assert [(f["source"], f["query_id"]) for f in record["found_by"]] == [
        ("arxiv", "q1"),
        ("openalex", "q1"),
        ("semantic_scholar", "q2"),
    ]
    assert result.counts["duplicates_merged"] == 2


def test_title_and_year_merge_ignores_case_and_punctuation(tmp_path: Path) -> None:
    """The same normalised title and year merge when no DOI says otherwise."""
    add_run(
        tmp_path,
        "r1",
        [
            rec("openalex", doi="10.1000/a", year=2021),
            rec(
                "gscholar_pop",
                title="Deep Reinforcement-Learning for Call Center ROUTING.",
                year=2021,
            ),
        ],
    )
    result = dedupe(tmp_path)
    [record] = corpus(tmp_path)
    assert record["record_id"] == "doi:10.1000/a" and len(record["aliases"]) == 1
    assert result.report["merged_groups"][0]["rules"] == ["title_year"]


def test_short_titles_need_the_same_first_author(tmp_path: Path) -> None:
    """A generic two-word title merges only with the same first author."""
    add_run(
        tmp_path,
        "r1",
        [
            rec("openalex", title="Introduction", year=2020, authors=["A Smith"]),
            rec(
                "semantic_scholar", title="Introduction", year=2020, authors=["B Jones"]
            ),
            rec(
                "arxiv",
                title="Introduction",
                year=2020,
                authors=["Alan Smith"],
                is_preprint=False,
            ),
        ],
    )
    dedupe(tmp_path)
    records = corpus(tmp_path)
    assert len(records) == 2
    assert sorted(len(r["found_by"]) for r in records) == [1, 2]
    # Both compute t:hash("introduction|2020"); the later one gets a suffix.
    ids = [r["record_id"] for r in records]
    assert ids[1] == ids[0] + "#2"
    assert all(other not in r["aliases"] for r in records for other in ids)


def test_short_titles_without_authors_never_merge_but_rerun_stably(
    tmp_path: Path,
) -> None:
    """Two author-less "Introduction" papers stay apart, and stay two on rerun."""
    add_run(
        tmp_path,
        "r1",
        [
            rec("gscholar_pop", title="Introduction", year=2020),
            rec("semantic_scholar", title="Introduction", year=2020),
        ],
    )
    dedupe(tmp_path)
    assert len(corpus(tmp_path)) == 2
    add_run(
        tmp_path,
        "r2",
        [
            rec("gscholar_pop", title="Introduction", year=2020),
            rec("semantic_scholar", title="Introduction", year=2020),
        ],
    )
    dedupe(tmp_path)
    records = corpus(tmp_path)
    assert len(records) == 2
    assert [[f["source"] for f in r["found_by"]] for r in records] == [
        ["gscholar_pop", "gscholar_pop"],
        ["semantic_scholar", "semantic_scholar"],
    ]


def test_repeated_finds_are_compared_once_per_group() -> None:
    """A publication found thousands of times yields no quadratic pair list."""
    items = [
        Item(rec("openalex", year=2020, authors=["Ana Silva"]).to_dict())
        for _ in range(3000)
    ]
    groups = _Groups(items)
    for index in range(1, len(items)):
        groups.union(0, index)
    assert _title_author_pairs(items, groups) == []
    assert len(cluster(items).merges) == 2999


@pytest.mark.parametrize(
    "year, author, merged",
    [(2021, "Ana Silva", True), (2022, "Ana Silva", False), (2021, "Rui Costa", False)],
)
def test_years_one_apart_merge_with_the_same_first_author(
    tmp_path: Path, year: int, author: str, merged: bool
) -> None:
    """Online-first and issue years differ by one; more, or another author, do not merge."""
    add_run(
        tmp_path,
        "r1",
        [
            rec("openalex", year=2020, authors=["Ana Silva"]),
            rec("semantic_scholar", year=year, authors=[author]),
        ],
    )
    dedupe(tmp_path)
    assert len(corpus(tmp_path)) == (1 if merged else 2)


def test_generational_suffixes_are_not_surnames(tmp_path: Path) -> None:
    """ "John Smith Jr." and "Alice Jones Jr." are different first authors."""
    add_run(
        tmp_path,
        "r1",
        [
            rec(
                "openalex", title="Introduction", year=2020, authors=["John Smith Jr."]
            ),
            rec(
                "semantic_scholar",
                title="Introduction",
                year=2020,
                authors=["Alice Jones Jr."],
            ),
            rec(
                "arxiv",
                title="Introduction",
                year=2020,
                authors=["J. Smith"],
                is_preprint=False,
            ),
        ],
    )
    dedupe(tmp_path)
    assert sorted(len(r["found_by"]) for r in corpus(tmp_path)) == [1, 2]


def test_different_dois_are_reported_not_merged(tmp_path: Path) -> None:
    """Same title and year but two DOIs: a possible duplicate for a person."""
    add_run(
        tmp_path,
        "r1",
        [
            rec("openalex", doi="10.1000/conf", year=2020),
            rec("openalex", doi="10.1000/journal", year=2020),
        ],
    )
    result = dedupe(tmp_path)
    assert len(corpus(tmp_path)) == 2
    [pair] = result.report["possible_duplicates"]
    assert pair["reason"] == "different DOIs" and pair["rule"] == "title_year"
    assert (
        "Possible duplicates, not merged (1)"
        in (tmp_path / "dedupe_report.md").read_text()
    )


# --- preprints ------------------------------------------------------------------


def test_preprint_and_published_version_are_linked_not_merged(tmp_path: Path) -> None:
    """A shared arXiv id between a preprint and a journal article links them."""
    add_run(
        tmp_path,
        "r1",
        [
            rec(
                "arxiv",
                doi="10.48550/arxiv.2101.00001",
                year=2019,
                is_preprint=True,
                source_ids={"arxiv": "2101.00001"},
            ),
            rec(
                "semantic_scholar",
                doi="10.1000/pub",
                year=2021,
                source_ids={"semantic_scholar": "S9", "arxiv": "2101.00001"},
            ),
        ],
    )
    result = dedupe(tmp_path)
    preprint, published = corpus(tmp_path)
    assert preprint["related"] == [
        {
            "relation": "preprint_of",
            "record_id": "doi:10.1000/pub",
            "doi": "10.1000/pub",
        }
    ]
    assert published["related"] == [
        {
            "relation": "published_as",
            "record_id": "doi:10.48550/arxiv.2101.00001",
            "doi": "10.48550/arxiv.2101.00001",
        }
    ]
    assert result.counts["preprint_links"] == 1


def test_arxiv_published_doi_hint_resolves_to_the_record(tmp_path: Path) -> None:
    """An arXiv entry naming its journal DOI links to that record."""
    add_run(
        tmp_path,
        "r1",
        [
            rec(
                "arxiv",
                title="A preprint title that differs",
                doi="10.48550/arxiv.2101.2",
                is_preprint=True,
                related=[{"relation": "preprint_of", "doi": "10.1000/J"}],
            ),
            rec("openalex", doi="10.1000/j", year=2022),
        ],
    )
    dedupe(tmp_path)
    preprint, published = corpus(tmp_path)
    assert preprint["related"] == [
        {"relation": "preprint_of", "doi": "10.1000/j", "record_id": "doi:10.1000/j"}
    ]
    assert published["related"][0]["relation"] == "published_as"


def test_arxiv_records_of_older_runs_are_upgraded(tmp_path: Path) -> None:
    """Runs before #33 put the journal DOI on arXiv records: link, not merge."""
    add_run(
        tmp_path,
        "r1",
        [
            rec(
                "arxiv",
                doi="10.1000/j",
                is_preprint=True,
                source_ids={"arxiv": "2101.4"},
            ),
            rec("openalex", doi="10.1000/j", year=2022),
        ],
    )
    dedupe(tmp_path)
    preprint, published = corpus(tmp_path)
    assert preprint["doi"] == "10.48550/arxiv.2101.4"
    assert preprint["related"] == [
        {"relation": "preprint_of", "doi": "10.1000/j", "record_id": "doi:10.1000/j"}
    ]
    assert published["related"][0]["relation"] == "published_as"


def test_a_preprint_found_again_never_absorbs_its_published_version(
    tmp_path: Path,
) -> None:
    """seen_before needs the same preprint status and no conflicting source id."""
    add_run(
        tmp_path,
        "r1",
        [
            rec(
                "semantic_scholar",
                year=2020,
                authors=["Ana Silva"],
                is_preprint=True,
                source_ids={"semantic_scholar": "S1"},
            ),
        ],
    )
    dedupe(tmp_path)
    add_run(
        tmp_path,
        "r2",
        [
            rec(
                "semantic_scholar",
                year=2020,
                authors=["Ana Silva"],
                source_ids={"semantic_scholar": "S2"},
            ),
        ],
    )
    dedupe(tmp_path)
    preprint, published = corpus(tmp_path)
    assert preprint["is_preprint"] and not published["is_preprint"]
    assert preprint["related"][0]["relation"] == "preprint_of"


def test_distinct_works_with_a_generic_title_stay_apart_across_runs(
    tmp_path: Path,
) -> None:
    """Two author-less "Introduction" works (W1, W2) from one query stay two."""
    add_run(
        tmp_path,
        "r1",
        [
            rec(
                "openalex",
                title="Introduction",
                year=2020,
                source_ids={"openalex": "W1"},
            ),
            rec(
                "openalex",
                title="Introduction",
                year=2020,
                source_ids={"openalex": "W2"},
            ),
        ],
    )
    dedupe(tmp_path)
    assert len(corpus(tmp_path)) == 2
    add_run(
        tmp_path,
        "r2",
        [
            rec(
                "openalex",
                title="Introduction",
                year=2020,
                source_ids={"openalex": "W3"},
            )
        ],
    )
    dedupe(tmp_path)
    records = corpus(tmp_path)
    assert [r["source_ids"]["openalex"] for r in records] == ["W1", "W2", "W3"]


def test_a_preprint_links_to_every_matching_published_version(
    tmp_path: Path,
) -> None:
    """An author-less preprint matching two published DOIs links to both."""
    add_run(
        tmp_path,
        "r1",
        [
            rec("arxiv", doi="10.48550/arxiv.2101.5", year=2020, is_preprint=True),
            rec("openalex", doi="10.1000/conf", year=2020),
            rec("openalex", doi="10.1000/journal", year=2020),
        ],
    )
    dedupe(tmp_path)
    preprint = corpus(tmp_path)[0]
    assert sorted(r["record_id"] for r in preprint["related"]) == [
        "doi:10.1000/conf",
        "doi:10.1000/journal",
    ]


def test_a_failed_write_keeps_the_previous_file(tmp_path: Path) -> None:
    """Reports and corpus are replaced atomically."""
    target = tmp_path / "dedupe_report.json"
    target.write_text("previous", encoding="utf-8")
    with pytest.raises(RuntimeError):
        with atomic_write(target) as handle:
            handle.write("partial")
            raise RuntimeError("disk full")
    assert target.read_text(encoding="utf-8") == "previous"
    assert list(tmp_path.iterdir()) == [target]


def test_rows_sharing_every_key_map_back_one_to_one(tmp_path: Path) -> None:
    """Two author-less rows of one export: each rerun maps each row to its record."""
    rows = [
        rec("gscholar_pop", title="Introduction", year=2020, venue="Book A"),
        rec("gscholar_pop", title="Introduction", year=2020, venue="Book B"),
    ]
    add_run(tmp_path, "r1", rows)
    dedupe(tmp_path)
    first = corpus(tmp_path)
    dedupe(tmp_path)
    assert corpus(tmp_path) == first
    assert [r["venue"] for r in first] == ["Book A", "Book B"]


def test_older_semantic_scholar_preprint_flags_are_corrected(tmp_path: Path) -> None:
    """An S2 paper with only arXiv's DOI, saved as published, is a preprint."""
    add_run(
        tmp_path,
        "r1",
        [
            rec(
                "semantic_scholar",
                doi="10.48550/arxiv.2101.6",
                year=2020,
                venue="arXiv.org",
                source_ids={"arxiv": "2101.6"},
            ),
            rec(
                "openalex",
                doi="10.1000/pub",
                year=2021,
                source_ids={"openalex": "W9", "arxiv": "2101.6"},
            ),
        ],
    )
    dedupe(tmp_path)
    records = {r["is_preprint"]: r for r in corpus(tmp_path)}
    assert records[True]["related"][0]["record_id"] == "doi:10.1000/pub"
    assert records[False]["related"][0]["relation"] == "published_as"


def test_two_preprints_with_the_same_arxiv_id_merge(tmp_path: Path) -> None:
    """OpenAlex's and arXiv's copies of one preprint are one record."""
    add_run(
        tmp_path,
        "r1",
        [
            rec(
                "arxiv",
                doi="10.48550/arxiv.2101.3",
                is_preprint=True,
                source_ids={"arxiv": "2101.3"},
            ),
            rec(
                "semantic_scholar",
                title="Other casing of the title",
                is_preprint=True,
                source_ids={"arxiv": "2101.3"},
            ),
        ],
    )
    dedupe(tmp_path)
    assert len(corpus(tmp_path)) == 1


# --- reruns -----------------------------------------------------------------------


def test_rerun_keeps_ids_decisions_and_other_tools_fields(tmp_path: Path) -> None:
    """A record first seen without a DOI keeps its id when the DOI turns up."""
    add_run(tmp_path, "r1", [rec("gscholar_pop", year=2020, authors=["Ana Silva"])])
    dedupe(tmp_path)
    [first] = corpus(tmp_path)
    assert first["record_id"].startswith("t:")
    first.update(screen_decision="include", screened_by="agent", my_score=0.9)
    (tmp_path / "corpus.jsonl").write_text(json.dumps(first) + "\n", encoding="utf-8")

    add_run(
        tmp_path,
        "r2",
        [rec("openalex", doi="10.1000/new", year=2020, authors=["Ana Silva"])],
    )
    dedupe(tmp_path)
    [record] = corpus(tmp_path)
    assert record["record_id"] == first["record_id"]
    assert record["doi"] == "10.1000/new" and "doi:10.1000/new" in record["aliases"]
    assert record["screen_decision"] == "include" and record["screened_by"] == "agent"
    assert record["my_score"] == 0.9
    assert [f["run"] for f in record["found_by"]] == ["r1", "r2"]


@pytest.mark.parametrize(
    "fields",
    [
        {"screen_decision": ["include"]},
        {
            "screening_history": [
                {"stage": "title_abstract", "decision": "exclude"},
                {"stage": "full_text", "decision": "include"},
            ]
        },
    ],
)
def test_invalid_screening_data_stops_dedupe_before_writing(
    tmp_path: Path, fields: Dict[str, Any]
) -> None:
    """Bad or contradicting decisions are reported; no file changes."""
    add_run(tmp_path, "r1", [rec("openalex", year=2020)])
    dedupe(tmp_path)
    [first] = corpus(tmp_path)
    first.update(fields)
    (tmp_path / "corpus.jsonl").write_text(json.dumps(first) + "\n", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises(DedupeError, match="invalid screening data"):
        dedupe(tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before


def test_rerun_is_idempotent_and_never_drops_records(tmp_path: Path) -> None:
    """Deduplicating twice gives the same bytes; deleted runs drop nothing."""
    add_run(
        tmp_path,
        "r1",
        [rec("openalex", doi="10.1000/a"), rec("arxiv", title="Other paper here")],
    )
    dedupe(tmp_path)
    before = (tmp_path / "corpus.jsonl").read_bytes()
    dedupe(tmp_path)
    assert (tmp_path / "corpus.jsonl").read_bytes() == before
    for path in sorted((tmp_path / "runs").rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    dedupe(tmp_path)
    assert (tmp_path / "corpus.jsonl").read_bytes() == before


def test_two_corpus_records_are_never_merged(tmp_path: Path) -> None:
    """When a new record matches two corpus records, both stay; it is reported."""
    add_run(
        tmp_path,
        "r1",
        [
            rec("gscholar_pop", year=2020),
            rec("openalex", title="Unrelated title words", doi="10.1000/z"),
        ],
    )
    dedupe(tmp_path)
    add_run(tmp_path, "r2", [rec("semantic_scholar", doi="10.1000/z", year=2020)])
    result = dedupe(tmp_path)
    assert len(corpus(tmp_path)) == 2
    reasons = [p["reason"] for p in result.report["possible_duplicates"]]
    assert reasons == ["would merge two corpus records"]


# --- inputs, outputs, CLI -----------------------------------------------------------


def test_runs_of_another_protocol_are_refused(tmp_path: Path) -> None:
    """Records from another protocol's run do not belong in this corpus."""
    add_run(tmp_path, "r1", [rec("openalex")], protocol_id="other")
    with pytest.raises(DedupeError, match="another protocol"):
        dedupe(tmp_path)


def test_interrupted_runs_are_skipped(tmp_path: Path) -> None:
    """A run folder without run.json is listed and left out."""
    add_run(tmp_path, "r1", [rec("openalex")])
    (tmp_path / "runs" / "r2").mkdir()
    result = dedupe(tmp_path)
    assert result.report["skipped_runs"] == ["r2"] and result.counts["runs"] == 1


def test_corpus_csv_is_flat(tmp_path: Path) -> None:
    """Lists of names join with '; ', structures become JSON, None is empty."""
    add_run(tmp_path, "r1", [rec("openalex", doi="10.1000/a", authors=["A B", "C D"])])
    dedupe(tmp_path)
    header, row = (tmp_path / "corpus.csv").read_text(encoding="utf-8").splitlines()
    columns = dict(zip(header.split(","), row.split(",")))
    assert columns["record_id"] == "doi:10.1000/a" and columns["authors"] == "A B; C D"
    assert columns["screen_decision"] == "" and columns["is_preprint"] == "false"


def write_protocol(tmp_path: Path) -> Path:
    """A minimal protocol with id 'demo'."""
    path = tmp_path / "protocol.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "id": "demo",
                "version": "1",
                "sources": ["openalex"],
                "blocks": {"a": ["call center"]},
                "queries": {"q1": {"blocks": ["a"]}},
            }
        ),
        encoding="utf-8",
    )
    return path


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run papervisor with argv and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def test_cli_dry_run_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--dry-run prints the counts and leaves the directory as it was."""
    out = tmp_path / "out"
    add_run(
        out, "r1", [rec("openalex", doi="10.1000/a"), rec("arxiv", doi="10.1000/a")]
    )
    protocol = str(write_protocol(tmp_path))
    assert (
        run_cli(
            monkeypatch,
            "dedupe",
            "--protocol",
            protocol,
            "--out",
            str(out),
            "--dry-run",
        )
        == 0
    )
    assert "merged 1 duplicates" in capsys.readouterr().out
    assert not (out / "corpus.jsonl").exists()
    assert (
        run_cli(monkeypatch, "dedupe", "--protocol", protocol, "--out", str(out)) == 0
    )
    assert (out / "corpus.jsonl").exists() and (out / "dedupe_report.md").exists()


def test_cli_without_runs_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Deduplicating a directory with no runs is an error."""
    protocol = str(write_protocol(tmp_path))
    code = run_cli(
        monkeypatch, "dedupe", "--protocol", protocol, "--out", str(tmp_path / "none")
    )
    assert code == 1 and "run 'papervisor search' first" in capsys.readouterr().err


# --- progress (#65) -----------------------------------------------------------


def test_progress_reports_each_run_read(tmp_path: Path) -> None:
    """One event per run read, then one when the merge starts."""
    add_run(tmp_path, "r1", [rec("openalex", doi="10.1000/a")])
    add_run(
        tmp_path, "r2", [rec("arxiv", doi="10.1000/a"), rec("arxiv", title="B c d")]
    )
    (tmp_path / "runs" / "r3").mkdir()
    events: List[Any] = []
    run_dedupe("demo", tmp_path, now=NOW, progress=events.append)
    assert [e.message for e in events] == [
        "Read run r1: 1 records",
        "Read run r2: 2 records",
        "Merging 3 records from 2 run(s) with 0 already in the corpus ...",
    ]
    assert events[1].data == {"run": "r2", "records": 2}


def test_cli_progress_goes_to_stderr_unless_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``dedupe`` prints progress on stderr; --quiet prints none."""
    out = tmp_path / "out"
    add_run(out, "r1", [rec("openalex", doi="10.1000/a")])
    argv = ["dedupe", "--protocol", str(write_protocol(tmp_path)), "--out", str(out)]
    assert run_cli(monkeypatch, *argv, "--dry-run") == 0
    loud = capsys.readouterr()
    assert "Read run r1: 1 records" in loud.err
    assert "Read run" not in loud.out
    assert run_cli(monkeypatch, *argv, "--dry-run", "--quiet") == 0
    quiet = capsys.readouterr()
    assert quiet.err == "" and quiet.out == loud.out
