"""Screening decisions, corpus export and PRISMA counts (#35)."""

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from papervisor.cli import main
from papervisor.corpus import DecisionsError, Defaults, compute_prisma, import_decisions
from papervisor.corpus.decisions import write_import
from papervisor.dedupe import run_dedupe
from papervisor.dedupe.corpus import write_csv as write_corpus_csv
from papervisor.search.records import Record

NOW = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)


def record(record_id: str, **fields: Any) -> Dict[str, Any]:
    """A corpus record with the contract's fields."""
    data = Record(title=f"Paper {record_id}").to_dict()
    data.update(record_id=record_id, aliases=[], found_by=[{"source": "openalex"}])
    data.update(fields)
    return data


def write_corpus(out: Path, records: List[Dict[str, Any]]) -> None:
    """Write corpus.jsonl."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "corpus.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
    )


def read_corpus(out: Path) -> Dict[str, Dict[str, Any]]:
    """corpus.jsonl by record id."""
    lines = (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
    return {r["record_id"]: r for r in map(json.loads, lines)}


def write_csv(path: Path, rows: List[Dict[str, Any]]) -> Path:
    """Write a decisions CSV."""
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return path


def run_import(out: Path, path: Path, force: bool = False, **defaults: Any) -> Any:
    """Import and write, as the command does."""
    result = import_decisions(out, path, Defaults(**defaults), force=force, now=NOW)
    write_import(out, result)
    return result


# --- import-decisions -------------------------------------------------------------


def test_csv_decisions_are_applied_with_history(tmp_path: Path) -> None:
    """Fields show the decision; the history keeps who, when and from where."""
    write_corpus(tmp_path, [record("doi:10.1000/a"), record("t:b")])
    path = write_csv(
        tmp_path / "ta.csv",
        [
            {
                "record_id": "doi:10.1000/a",
                "screen_decision": "Exclude",
                "screen_criterion": "EC1",
                "screened_by": "",
            },
            {
                "record_id": "t:b",
                "screen_decision": "include",
                "screen_criterion": "",
                "screened_by": "ana",
            },
        ],
    )
    result = run_import(tmp_path, path, screened_by="agent-v1")
    corpus = read_corpus(tmp_path)
    a = corpus["doi:10.1000/a"]
    assert (a["screen_decision"], a["screen_stage"], a["screen_criterion"]) == (
        "exclude",
        "title_abstract",
        "EC1",
    )
    assert a["screened_by"] == "agent-v1" and a["human_override"] is False
    assert a["screening_history"] == [
        {
            "stage": "title_abstract",
            "decision": "exclude",
            "criterion": "EC1",
            "reason": None,
            "criteria_version": None,
            "screened_by": "agent-v1",
            "human_override": False,
            "at": NOW.isoformat(),
            "source": "ta.csv",
        }
    ]
    assert corpus["t:b"]["screened_by"] == "ana"
    assert len(result.applied) == 2


def test_reimporting_the_same_file_changes_nothing(tmp_path: Path) -> None:
    """Idempotent: the history does not grow."""
    write_corpus(tmp_path, [record("t:a")])
    path = write_csv(
        tmp_path / "d.csv", [{"record_id": "t:a", "screen_decision": "include"}]
    )
    run_import(tmp_path, path)
    before = (tmp_path / "corpus.jsonl").read_bytes()
    result = run_import(tmp_path, path)
    assert result.unchanged == 1 and not result.applied
    assert (tmp_path / "corpus.jsonl").read_bytes() == before


def test_any_invalid_row_imports_nothing(tmp_path: Path) -> None:
    """Every problem is listed, with its line; the corpus is untouched."""
    write_corpus(tmp_path, [record("t:a"), record("t:b")])
    before = (tmp_path / "corpus.jsonl").read_bytes()
    path = write_csv(
        tmp_path / "d.csv",
        [
            {"record_id": "t:a", "screen_decision": "include", "screen_stage": ""},
            {"record_id": "t:zzz", "screen_decision": "include", "screen_stage": ""},
            {
                "record_id": "t:b",
                "screen_decision": "maybe",
                "screen_stage": "abstract",
            },
            {"record_id": "t:a", "screen_decision": "exclude", "screen_stage": ""},
        ],
    )
    with pytest.raises(DecisionsError) as info:
        import_decisions(tmp_path, path)
    assert info.value.problems == [
        "line 3: record_id 't:zzz' is not in the corpus",
        "line 4: screen_decision 'maybe' is not one of include, exclude, borderline",
        "line 4: screen_stage 'abstract' is not one of title_abstract, full_text",
        "line 5: second decision for t:a at title_abstract (first on line 2)",
    ]
    assert (tmp_path / "corpus.jsonl").read_bytes() == before


def test_human_decisions_are_kept_unless_forced(tmp_path: Path) -> None:
    """An agent cannot replace a human override; --force can; a human can."""
    write_corpus(tmp_path, [record("t:a")])
    human = tmp_path / "human.jsonl"
    human.write_text(
        json.dumps(
            {
                "record_id": "t:a",
                "screen_decision": "include",
                "screened_by": "ana",
                "human_override": True,
            }
        )
        + "\n"
    )
    agent = write_csv(
        tmp_path / "agent.csv",
        [{"record_id": "t:a", "screen_decision": "exclude", "screened_by": "agent"}],
    )
    run_import(tmp_path, human)
    result = run_import(tmp_path, agent)
    assert result.protected == ["t:a (title_abstract)"]
    assert read_corpus(tmp_path)["t:a"]["screen_decision"] == "include"
    run_import(tmp_path, agent, force=True)
    corpus = read_corpus(tmp_path)["t:a"]
    assert corpus["screen_decision"] == "exclude"
    assert [e["decision"] for e in corpus["screening_history"]] == [
        "include",
        "exclude",
    ]


def test_fields_follow_the_furthest_stage(tmp_path: Path) -> None:
    """A later title/abstract decision does not hide the full-text one."""
    write_corpus(tmp_path, [record("t:a")])
    ft = write_csv(
        tmp_path / "ft.csv",
        [{"record_id": "t:a", "screen_decision": "exclude", "screen_criterion": "EC3"}],
    )
    ta = write_csv(
        tmp_path / "ta.csv", [{"record_id": "t:a", "screen_decision": "include"}]
    )
    run_import(tmp_path, ft, stage="full_text")
    run_import(tmp_path, ta)
    corpus = read_corpus(tmp_path)["t:a"]
    assert (corpus["screen_stage"], corpus["screen_decision"]) == (
        "full_text",
        "exclude",
    )
    assert [e["stage"] for e in corpus["screening_history"]] == [
        "full_text",
        "title_abstract",
    ]


def test_a_decision_written_straight_into_the_fields_joins_the_history(
    tmp_path: Path,
) -> None:
    """Tools may write screen_* directly; an import keeps that decision."""
    write_corpus(
        tmp_path, [record("t:a", screen_decision="borderline", screened_by="tool")]
    )
    path = write_csv(
        tmp_path / "d.csv", [{"record_id": "t:a", "screen_decision": "include"}]
    )
    run_import(tmp_path, path)
    history = read_corpus(tmp_path)["t:a"]["screening_history"]
    assert [(e["decision"], e["source"]) for e in history] == [
        ("borderline", "corpus fields"),
        ("include", "d.csv"),
    ]


def test_decisions_keyed_by_an_alias_reach_the_record(tmp_path: Path) -> None:
    """A decision made before a DOI turned up still finds its record."""
    write_corpus(tmp_path, [record("t:old", aliases=["doi:10.1000/new"])])
    path = write_csv(
        tmp_path / "d.csv",
        [{"record_id": "doi:10.1000/new", "screen_decision": "include"}],
    )
    run_import(tmp_path, path)
    assert read_corpus(tmp_path)["t:old"]["screen_decision"] == "include"


def test_an_edited_corpus_csv_imports_back(tmp_path: Path) -> None:
    """corpus.csv round-trips: rows left blank are skipped, extra columns ignored."""
    write_corpus(tmp_path, [record("t:a"), record("t:b")])
    csv_path = tmp_path / "corpus.csv"
    records = list(read_corpus(tmp_path).values())
    records[1]["screen_decision"] = "exclude"
    records[1]["screen_criterion"] = "EC2"
    write_corpus_csv(csv_path, records)
    result = run_import(tmp_path, csv_path)
    assert result.without_decision == 1 and result.applied == ["t:b (title_abstract)"]
    assert any(
        w.startswith("columns ignored: abstract, aliases") for w in result.warnings
    )


def test_dedupe_rerun_keeps_the_history(tmp_path: Path) -> None:
    """Deduplicating again after an import keeps decisions and history."""
    run_dir = tmp_path / "runs" / "r1"
    (run_dir / "openalex" / "q1").mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"protocol": {"id": "demo"}}))
    found = Record(
        title="A paper about routing",
        doi="10.1000/a",
        found_by=[{"source": "openalex", "query_id": "q1", "run": "r1"}],
    )
    (run_dir / "openalex" / "q1" / "records.jsonl").write_text(
        json.dumps(found.to_dict()) + "\n"
    )
    run_dedupe("demo", tmp_path, now=NOW)
    path = write_csv(
        tmp_path / "d.csv",
        [{"record_id": "doi:10.1000/a", "screen_decision": "include"}],
    )
    run_import(tmp_path, path)
    before = read_corpus(tmp_path)["doi:10.1000/a"]
    run_dedupe("demo", tmp_path, now=NOW)
    after = read_corpus(tmp_path)["doi:10.1000/a"]
    assert after["screening_history"] == before["screening_history"]
    assert after["screen_decision"] == "include"
    assert json.loads((tmp_path / "prisma.json").read_text())["protocol"] == "demo"


# --- PRISMA -------------------------------------------------------------------------


def decided(record_id: str, *entries: Any, **fields: Any) -> Dict[str, Any]:
    """A record with history entries (stage, decision, criterion)."""
    history = [
        {"stage": stage, "decision": decision, "criterion": criterion}
        for stage, decision, criterion in entries
    ]
    return record(record_id, screening_history=history, **fields)


def test_prisma_counts_a_record_once_per_search_that_found_it() -> None:
    """Two queries of one source finding a paper make one duplicate; a rerun none."""
    q1 = {"source": "gscholar_pop", "query_id": "q1", "run": "r1"}
    q2 = {"source": "gscholar_pop", "query_id": "q2", "run": "r1"}
    records = [
        decided("1", found_by=[q1, q2]),
        decided("2", found_by=[q1, {**q1, "run": "r2"}]),
        decided("3", found_by=[q2, {"source": "arxiv", "query_id": "q2", "run": "r1"}]),
    ]
    assert compute_prisma(records)["identification"] == {
        "databases": {"arxiv": 1, "gscholar_pop": 4},
        "records_identified": 5,
        "duplicates_removed": 2,
        "other_methods": {"snowballing": 0},
    }


def test_prisma_counts_each_stage() -> None:
    """Identification, both screening stages, and included studies."""
    ta, ft = "title_abstract", "full_text"
    records = [
        decided("1", found_by=[{"source": "openalex"}, {"source": "arxiv"}]),
        decided("2", (ta, "exclude", "EC1")),
        decided("3", (ta, "exclude", None)),
        decided("4", (ta, "borderline", None), fulltext_status="not_found"),
        decided("5", (ta, "include", None), (ft, "exclude", "EC3")),
        decided("6", (ta, "include", None), (ft, "include", None)),
        decided(
            "7", (ta, "exclude", None), (ta, "include", None), (ft, "include", None)
        ),
        decided(
            "8",
            found_by=[],
            snowball=[{"from_record_id": "6", "direction": "backward"}],
        ),
    ]
    prisma = compute_prisma(records)
    assert prisma["identification"] == {
        "databases": {"arxiv": 1, "openalex": 7},
        "records_identified": 8,
        "duplicates_removed": 1,
        "other_methods": {"snowballing": 1},
    }
    screening = prisma["screening"]
    assert screening["records_screened"] == 8 and screening["awaiting"] == 2
    assert screening["excluded_by_criterion"] == {"(no criterion)": 1, "EC1": 1}
    eligibility = prisma["eligibility"]
    assert eligibility["reports_sought"] == 4
    assert eligibility["reports_not_retrieved"] == 1
    assert eligibility["reports_assessed"] == 3
    assert eligibility["excluded_by_criterion"] == {"EC3": 1}
    assert prisma["included"] == {"studies": 2}


# --- CLI ------------------------------------------------------------------------------


def write_protocol(tmp_path: Path) -> str:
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
        )
    )
    return str(path)


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run papervisor with argv and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def test_cli_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """import-decisions, prisma and export from the command line."""
    out, protocol = tmp_path / "out", write_protocol(tmp_path)
    write_corpus(out, [record("t:a"), record("t:b")])
    decisions = write_csv(
        tmp_path / "d.csv",
        [{"record_id": "t:a", "screen_decision": "exclude", "screen_criterion": ""}],
    )
    args = ("--protocol", protocol, "--out", str(out))
    assert (
        run_cli(monkeypatch, "import-decisions", *args, str(decisions), "--dry-run")
        == 0
    )
    assert read_corpus(out)["t:a"]["screen_decision"] is None
    assert run_cli(monkeypatch, "import-decisions", *args, str(decisions)) == 0
    captured = capsys.readouterr()
    assert (
        "1 decision(s) applied" in captured.out
        and "without screen_criterion" in captured.err
    )
    assert run_cli(monkeypatch, "prisma", *args) == 0
    assert "excluded" in capsys.readouterr().out
    target = tmp_path / "copy.csv"
    assert run_cli(monkeypatch, "export", *args, "--to", str(target)) == 0
    assert target.read_text().startswith("record_id,")


def test_cli_export_reports_invalid_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tool that wrote an unknown decision is caught by export (exit 1)."""
    out, protocol = tmp_path / "out", write_protocol(tmp_path)
    write_corpus(out, [record("t:a", screen_decision="maybe")])
    assert (
        run_cli(monkeypatch, "export", "--protocol", protocol, "--out", str(out)) == 1
    )
    assert "t:a: screen_decision 'maybe'" in capsys.readouterr().err


def test_a_report_not_retrieved_is_not_awaiting_assessment() -> None:
    """Not retrieved is final; retrieved-but-undecided is awaiting."""
    ta = ("title_abstract", "include", None)
    records = [
        decided("1", ta, fulltext_status="not_found"),
        decided("2", ta),
        decided("3", ta, ("full_text", "include", None), fulltext_status="failed"),
    ]
    eligibility = compute_prisma(records)["eligibility"]
    assert eligibility["reports_sought"] == 3
    assert eligibility["reports_not_retrieved"] == 1
    assert eligibility["reports_assessed"] == 1
    assert eligibility["awaiting"] == 1


def test_non_object_json_lines_are_reported(tmp_path: Path) -> None:
    """null, numbers or lists are not decisions: a line-numbered error."""
    write_corpus(tmp_path, [record("t:a")])
    path = tmp_path / "d.jsonl"
    path.write_text('{"record_id": "t:a", "screen_decision": "include"}\nnull\n')
    with pytest.raises(
        DecisionsError, match="line 2: expected a JSON object, got NoneType"
    ):
        import_decisions(tmp_path, path)


def test_cli_accepts_an_empty_corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Searches with no hits leave an empty corpus: prisma and export still work."""
    out, protocol = tmp_path / "out", write_protocol(tmp_path)
    out.mkdir()
    (out / "corpus.jsonl").write_text("")
    args = ("--protocol", protocol, "--out", str(out))
    assert run_cli(monkeypatch, "prisma", *args) == 0
    assert run_cli(monkeypatch, "export", *args) == 0
    assert json.loads((out / "prisma.json").read_text())["included"] == {"studies": 0}
    (out / "corpus.jsonl").unlink()
    assert run_cli(monkeypatch, "prisma", *args) == 1


def test_full_text_only_decisions_count_as_assessed() -> None:
    """A full-text decision without a title/abstract one still counts."""
    prisma = compute_prisma([decided("1", ("full_text", "include", None))])
    assert prisma["eligibility"]["reports_sought"] == 1
    assert prisma["eligibility"]["reports_assessed"] == 1
    assert prisma["included"] == {"studies": 1}


@pytest.mark.parametrize(
    "fields, problem",
    [
        ({"screen_decision": 0}, "screen_decision 0 is not one of"),
        ({"screen_decision": False}, "screen_decision False is not one of"),
        ({"screen_stage": ["full_text"]}, "screen_stage ['full_text'] is not one of"),
        ({"human_override": "yes"}, "human_override 'yes' is not true or false"),
        (
            {"screening_history": [{"stage": "full_text"}]},
            "screening_history[1].decision is missing",
        ),
        ({"screening_history": [None]}, "screening_history[1] None is not an object"),
    ],
)
def test_invalid_screening_values_stop_export_and_prisma(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fields: Dict[str, Any],
    problem: str,
) -> None:
    """Only None and '' are empty; anything else must be a known value."""
    out, protocol = tmp_path / "out", write_protocol(tmp_path)
    write_corpus(out, [record("t:a", **fields)])
    args = ("--protocol", protocol, "--out", str(out))
    for command in ("export", "prisma"):
        assert run_cli(monkeypatch, command, *args) == 1
        assert problem in capsys.readouterr().err
    assert not (out / "prisma.json").exists() and not (out / "corpus.csv").exists()


def test_every_problem_is_listed_with_its_physical_line(tmp_path: Path) -> None:
    """All problems are in the message; multi-line cells keep line numbers right."""
    write_corpus(tmp_path, [record("t:a")])
    path = tmp_path / "d.csv"
    lines = ["record_id,screen_decision,screen_reason", 't:a,include,"two\nlines"']
    lines += [f"t:missing{n},include," for n in range(25)]
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(DecisionsError) as info:
        import_decisions(tmp_path, path)
    message = str(info.value)
    assert "line 4: record_id 't:missing0'" in message
    assert "line 28: record_id 't:missing24'" in message


def test_an_invalid_corpus_blocks_imports_before_anything_is_written(
    tmp_path: Path,
) -> None:
    """A bad value elsewhere in the corpus stops the import, files untouched."""
    write_corpus(tmp_path, [record("t:a"), record("t:b", screen_decision=["include"])])
    before = (tmp_path / "corpus.jsonl").read_bytes()
    path = write_csv(
        tmp_path / "d.csv", [{"record_id": "t:a", "screen_decision": "include"}]
    )
    with pytest.raises(DecisionsError, match="corpus.jsonl: t:b: screen_decision"):
        import_decisions(tmp_path, path)
    assert (tmp_path / "corpus.jsonl").read_bytes() == before


def test_a_full_text_decision_after_a_title_abstract_exclusion_is_refused(
    tmp_path: Path,
) -> None:
    """Contradicting stages are refused, unless the same file fixes both."""
    write_corpus(tmp_path, [record("t:a")])
    run_import(
        tmp_path,
        write_csv(
            tmp_path / "ta.csv",
            [{"record_id": "t:a", "screen_decision": "exclude", "screen_stage": ""}],
        ),
    )
    ft = write_csv(
        tmp_path / "ft.csv",
        [
            {
                "record_id": "t:a",
                "screen_decision": "include",
                "screen_stage": "full_text",
            }
        ],
    )
    with pytest.raises(DecisionsError, match="line 2: t:a: excluded at title_abstract"):
        import_decisions(tmp_path, ft)
    both = write_csv(
        tmp_path / "both.csv",
        [
            {
                "record_id": "t:a",
                "screen_decision": "include",
                "screen_stage": "full_text",
            },
            {
                "record_id": "t:a",
                "screen_decision": "include",
                "screen_stage": "title_abstract",
            },
        ],
    )
    run_import(tmp_path, both)
    assert read_corpus(tmp_path)["t:a"]["screen_stage"] == "full_text"


def test_prisma_places_every_record_in_one_branch() -> None:
    """A full-text-only decision counts as passed at title/abstract too."""
    prisma = compute_prisma([decided("1", ("full_text", "exclude", "EC3"))])
    assert prisma["screening"]["awaiting"] == 0
    assert prisma["screening"]["included"] == 1
    assert prisma["eligibility"]["excluded_by_criterion"] == {"EC3": 1}


def test_export_flags_contradicting_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stages a tool wrote inconsistently stop export and prisma."""
    out, protocol = tmp_path / "out", write_protocol(tmp_path)
    write_corpus(
        out,
        [
            decided(
                "t:a",
                ("title_abstract", "exclude", None),
                ("full_text", "include", None),
            )
        ],
    )
    assert (
        run_cli(monkeypatch, "prisma", "--protocol", protocol, "--out", str(out)) == 1
    )
    assert "t:a: excluded at title_abstract" in capsys.readouterr().err


def test_a_conflict_already_in_the_corpus_blocks_other_imports(
    tmp_path: Path,
) -> None:
    """A conflict on a record the file leaves alone is still reported."""
    write_corpus(
        tmp_path,
        [
            decided(
                "t:a",
                ("title_abstract", "exclude", None),
                ("full_text", "include", None),
            ),
            record("t:b"),
        ],
    )
    other = write_csv(
        tmp_path / "b.csv", [{"record_id": "t:b", "screen_decision": "include"}]
    )
    with pytest.raises(
        DecisionsError, match="corpus.jsonl: t:a: excluded at title_abstract"
    ):
        import_decisions(tmp_path, other)
    repair = write_csv(
        tmp_path / "a.csv",
        [
            {
                "record_id": "t:a",
                "screen_decision": "include",
                "screen_stage": "title_abstract",
            }
        ],
    )
    assert import_decisions(tmp_path, repair).applied == ["t:a (title_abstract)"]
