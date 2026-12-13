"""Migrating an old project (#41, part 3): records, PDFs, decisions, backup."""

import argparse
import csv
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from papervisor.corpus.screening import FULL_TEXT
from papervisor.migrate import MigrationError, migrate
from papervisor.migrate.commands import run_migrate_command
from papervisor.protocol.loader import load_protocol
from tests.unit.test_fulltext import make_pdf

POP = ["Cites", "Authors", "Title", "Year", "Source", "ArticleURL", "DOI", "Abstract"]
ALI = ["23", "AR Ali", "Intelligent call routing for contact centers", "2011",
       "Workshop", "https://dl.acm.org/1", "10.1145/1", "Routing calls."]  # fmt: skip
LI = ["10", "S Li, G Koole", "Predicting call center performance", "2018",
      "INFORMS", "https://springer.com/2", "", "Forecasting."]  # fmt: skip
ROSTER = ["5", "M Silva", "Staff rostering in contact centres", "2020",
          "EJOR", "https://ejor.example/3", "10.1016/3", "Rosters."]  # fmt: skip
GOOD = make_pdf("Intelligent call routing")
OTHER = make_pdf("Predicting call center performance")


def write_csv(path: Path, header: List[str], rows: List[List[str]]) -> None:
    """A CSV file with ``header``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def old_project(
    tmp_path: Path, status: Dict[str, Any], snake_case: bool = False
) -> Path:
    """An old project: q1 found Ali and Li; q2 found Roster and Ali again.

    q2 names no results_file, as in the real qplanner project. The old UI
    numbered the four rows 0-3, Ali twice (0 and 3).
    """
    project = tmp_path / "old_review"
    queries = [
        {"id": "q1", "query": '"call center" AND routing', "results_file": "q1.csv"},
        {"id": "q2", "query": '"contact center" AND rostering', "topic": "Rosters"},
    ]
    project.mkdir()
    (project / "search_queries.yaml").write_text(
        yaml.safe_dump(
            {"project_info": {"project_id": "old_review"}, "search_queries": queries}
        ),
        encoding="utf-8",
    )
    write_csv(project / "results/q1.csv", POP, [ALI, LI])
    write_csv(project / "results/q2.csv", POP, [ROSTER, ALI])
    header = ["paper_id"] + (
        [column.lower() for column in POP[:4]] + POP[4:] if snake_case else POP
    )
    rows = [[str(n)] + row for n, row in enumerate([ALI, LI, ROSTER, ALI])]
    write_csv(project / "pdfs/consolidated_papers.csv", header, rows)
    files = {
        "pdfs/automatic/0_consolidated.pdf": b"%PDF-1.4 truncated",  # unreadable
        "pdfs/automatic/3_Ali_2011_Intelligent.pdf": GOOD,  # Ali's other row
        "pdfs/manual/1_manual.pdf": OTHER,  # a person's upload goes first
        "pdfs/automatic/1_Li_2018_Predicting.pdf": GOOD,
        "pdfs/automatic/notes.pdf": GOOD,  # no paper number
    }
    for name, content in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_bytes(content)
    (project / "extraction_status.json").write_text(json.dumps(status))
    return project


def snapshot(folder: Path) -> Dict[str, bytes]:
    """Every file under ``folder`` with its bytes."""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def corpus(out: Path) -> Dict[str, Dict[str, Any]]:
    """corpus.jsonl by record id."""
    lines = (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
    return {r["record_id"]: r for r in map(json.loads, lines)}


def test_an_old_project_becomes_a_review_and_stays_as_it_was(
    tmp_path: Path,
) -> None:
    """Records from the old exports, a protocol, a backup; the old files kept."""
    project = old_project(tmp_path, {})
    before = snapshot(project)
    out = tmp_path / "review"
    report = migrate(project, out)
    assert snapshot(project) == before
    assert snapshot(out / "legacy") == before
    protocol = load_protocol(out / "protocol.yaml")
    assert protocol.id == "old_review"
    assert protocol.queries["q1"].pop_csv == "legacy/results/q1.csv"
    assert protocol.queries["q2"].pop_csv == "legacy/results/q2.csv"
    assert report.results_files_found == ["q2"] and not report.failed_queries
    assert (report.old_papers, report.records) == (4, 3)
    assert report.papers["0"] == report.papers["3"] == "doi:10.1145/1"
    assert report.papers["2"] == "doi:10.1016/3" and not report.unmatched
    saved = json.loads((out / "migration_report.json").read_text())
    assert saved["papers"] == report.papers


def test_each_record_gets_the_first_usable_pdf_of_its_old_papers(
    tmp_path: Path,
) -> None:
    """A person's upload first; an unreadable file is passed over, and said so."""
    out = tmp_path / "review"
    report = migrate(old_project(tmp_path, {}), out)
    records = corpus(out)
    li = records[report.papers["1"]]
    assert li["fulltext_source"] == "legacy/pdfs/manual/1_manual.pdf"
    assert "Predicting" in (out / li["fulltext_text_path"]).read_text()
    ali = records["doi:10.1145/1"]
    assert ali["fulltext_status"] == "extracted"
    assert ali["fulltext_source"] == "legacy/pdfs/automatic/3_Ali_2011_Intelligent.pdf"
    assert records["doi:10.1016/3"].get("fulltext_status") is None
    assert [r["file"] for r in report.pdfs_refused] == [
        "legacy/pdfs/automatic/0_consolidated.pdf"
    ]
    assert "unreadable PDF" in report.pdfs_refused[0]["reason"]
    assert report.pdfs_not_migrated == [
        {
            "file": "legacy/pdfs/automatic/notes.pdf",
            "reason": "no paper number in its name",
        }
    ]
    assert len(report.pdfs_migrated) == 2


def test_old_screening_actions_become_full_text_decisions(tmp_path: Path) -> None:
    """Set after reading the full text, so imported at that stage, with history."""
    status = {"1": {"screening_action": "include"}, "2": {"screening_action": ""}}
    out = tmp_path / "review"
    report = migrate(old_project(tmp_path, status), out)
    assert report.decisions_migrated == 1 and not report.decision_problems
    li = corpus(out)[report.papers["1"]]
    assert li["screen_stage"] == FULL_TEXT and li["screen_decision"] == "include"
    assert li["human_override"] is True
    assert li["screening_history"][-1]["source"] == "migration"
    assert corpus(out)["doi:10.1016/3"].get("screen_decision") is None
    prisma = json.loads((out / "prisma.json").read_text())
    assert prisma["eligibility"]["reports_assessed"] == 1


def test_old_papers_merged_with_opposite_actions_are_left_to_decide(
    tmp_path: Path,
) -> None:
    """Ali was included as row 0 and excluded as row 3: nothing is guessed."""
    status = {
        "0": {"screening_action": "include"},
        "3": {"screening_action": "exclude"},
    }
    out = tmp_path / "review"
    report = migrate(old_project(tmp_path, status), out)
    assert report.decisions_migrated == 0
    assert report.decision_problems == [
        "doi:10.1145/1: old papers 0, 3 were both included and excluded; "
        "decide it again in the web UI"
    ]
    assert corpus(out)["doi:10.1145/1"].get("screen_decision") is None


def test_snake_case_consolidated_columns_are_read_too(tmp_path: Path) -> None:
    """The demo project names the Publish or Perish columns in lower case."""
    report = migrate(old_project(tmp_path, {}, snake_case=True), tmp_path / "out")
    assert len(report.papers) == 4 and not report.unmatched


def test_it_runs_once_into_an_empty_folder_and_only_on_an_old_project(
    tmp_path: Path,
) -> None:
    """Nothing is written when it cannot start."""
    project = old_project(tmp_path, {})
    taken = tmp_path / "taken"
    taken.mkdir()
    (taken / "corpus.jsonl").write_text("")
    with pytest.raises(MigrationError, match="not empty"):
        migrate(project, taken)
    assert [p.name for p in taken.iterdir()] == ["corpus.jsonl"]
    with pytest.raises(MigrationError, match="not an old project"):
        migrate(tmp_path / "taken", tmp_path / "new")
    assert not (tmp_path / "new").exists()


def test_cli_reports_and_fails_when_a_query_cannot_be_searched(
    tmp_path: Path, capsys: Any
) -> None:
    """A summary, the next command, and exit 1 if an export is missing."""
    project = old_project(tmp_path, {})
    args = argparse.Namespace(project=str(project), out=str(tmp_path / "a"))
    assert run_migrate_command(args) == 0
    printed = capsys.readouterr().out
    assert "q2: no results_file given; used results/q2.csv" in printed
    assert "4 old papers -> 3 records (4 papers found, 0 not found)." in printed
    assert f"papervisor web --protocol {tmp_path / 'a' / 'protocol.yaml'}" in printed
    (project / "results/q2.csv").unlink()
    args = argparse.Namespace(project=str(project), out=str(tmp_path / "b"))
    assert run_migrate_command(args) == 1
    assert "q2: not searched" in capsys.readouterr().out


def add_papers(
    project: Path, rows: List[List[str]], export: Optional[str] = "q1.csv"
) -> None:
    """Append rows to the consolidated list (numbered on), and to an export."""
    consolidated = project / "pdfs/consolidated_papers.csv"
    with open(consolidated, newline="", encoding="utf-8") as handle:
        numbered = len(list(csv.reader(handle))) - 1
    with open(consolidated, "a", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows(
            [str(numbered + n)] + row for n, row in enumerate(rows)
        )
    if export:
        with open(project / "results" / export, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)


def test_works_sharing_a_title_and_year_keep_their_own_pdfs(tmp_path: Path) -> None:
    """Two books' "Introduction" (2020, no DOI) are two records: t:… and t:…#2."""
    project = old_project(tmp_path, {})
    add_papers(
        project,
        [
            ["1", "J Smith", "Introduction", "2020", "Book A", "https://a/1", "", ""],
            ["2", "K Jones", "Introduction", "2020", "Book B", "https://b/1", "", ""],
        ],
    )
    (project / "pdfs/automatic/4_intro.pdf").write_bytes(make_pdf("Smith on queues"))
    (project / "pdfs/automatic/5_intro.pdf").write_bytes(make_pdf("Jones on rosters"))
    out = tmp_path / "review"
    report = migrate(project, out)
    smith, jones = report.papers["4"], report.papers["5"]
    assert smith != jones and jones == f"{smith}#2"
    records = corpus(out)
    assert "Smith" in (out / records[smith]["fulltext_text_path"]).read_text()
    assert "Jones" in (out / records[jones]["fulltext_text_path"]).read_text()


def test_a_manual_pdf_wins_across_duplicate_rows(tmp_path: Path) -> None:
    """Ali's row 0 has a usable automatic PDF, its row 3 a person's upload."""
    project = old_project(tmp_path, {})
    (project / "pdfs/automatic/0_good.pdf").write_bytes(GOOD)
    (project / "pdfs/manual/3_manual.pdf").write_bytes(make_pdf("Checked by hand"))
    report = migrate(project, tmp_path / "review")
    ali = [m for m in report.pdfs_migrated if m["record_id"] == "doi:10.1145/1"]
    assert ali == [
        {"record_id": "doi:10.1145/1", "file": "legacy/pdfs/manual/3_manual.pdf"}
    ]


def test_an_action_on_a_paper_not_found_is_reported(
    tmp_path: Path, capsys: Any
) -> None:
    """A decision is never lost silently: the command says so and exits 1."""
    project = old_project(tmp_path, {"4": {"screening_action": "include"}})
    add_papers(
        project,
        [["0", "N Body", "A paper in no export", "2019", "Nowhere", "", "", ""]],
        export=None,
    )
    out = tmp_path / "review"
    args = argparse.Namespace(project=str(project), out=str(out))
    assert run_migrate_command(args) == 1
    report = json.loads((out / "migration_report.json").read_text())
    assert report["unmatched"] == [
        {
            "paper_id": "4",
            "title": "A paper in no export",
            "reason": "not in the corpus",
        }
    ]
    assert report["decision_problems"] == [
        "old paper 4 (A paper in no export): include not migrated, "
        "the paper was not found in the corpus"
    ]
    assert "Decisions: 0 migrated as full-text decisions, 1 not." in (
        capsys.readouterr().out
    )


def test_nothing_is_written_into_the_project_or_after_bad_queries(
    tmp_path: Path,
) -> None:
    """--out inside the project is refused; so is a query file that is wrong."""
    project = old_project(tmp_path, {})
    before = snapshot(project)
    for inside in (project, project / "review", project / "pdfs" / "new"):
        with pytest.raises(MigrationError, match="inside the old project"):
            migrate(project, inside)
    assert snapshot(project) == before
    (project / "search_queries.yaml").write_text("search_queries: []\n")
    with pytest.raises(MigrationError, match="search_queries"):
        migrate(project, tmp_path / "review")
    assert not (tmp_path / "review").exists()


def test_an_action_on_a_paper_not_in_the_list_is_reported(tmp_path: Path) -> None:
    """The status file names a paper the consolidated list does not have."""
    status = {"9": {"screening_action": "exclude"}}
    report = migrate(old_project(tmp_path, status), tmp_path / "review")
    assert report.decision_problems == [
        "old paper 9: exclude not migrated, the paper is not in "
        "pdfs/consolidated_papers.csv"
    ]


def test_paper_ids_written_as_numbers_are_the_same_papers(tmp_path: Path) -> None:
    """The old UI read paper_id 1.0 as paper 1, as its files and status do."""
    project = old_project(tmp_path, {"1": {"screening_action": "include"}})
    consolidated = project / "pdfs/consolidated_papers.csv"
    with open(consolidated, newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    for row in rows[1:]:
        row[0] = f"{row[0]}.0"
    write_csv(consolidated, rows[0], rows[1:])
    out = tmp_path / "review"
    report = migrate(project, out)
    assert sorted(report.papers) == ["0", "1", "2", "3"]
    li = corpus(out)[report.papers["1"]]
    assert li["fulltext_source"] == "legacy/pdfs/manual/1_manual.pdf"
    assert li["screen_decision"] == "include" and report.decisions_migrated == 1


def test_every_exported_row_is_imported_whatever_the_old_limit(
    tmp_path: Path,
) -> None:
    """q1 asked Publish or Perish for 1 result but its export holds 2."""
    project = old_project(tmp_path, {})
    queries = yaml.safe_load((project / "search_queries.yaml").read_text())
    queries["search_queries"][0]["filters"] = {"maximum_results": 1}
    (project / "search_queries.yaml").write_text(yaml.safe_dump(queries))
    out = tmp_path / "review"
    report = migrate(project, out)
    assert (report.records, len(report.papers), report.unmatched) == (3, 4, [])
    protocol = load_protocol(out / "protocol.yaml")
    assert protocol.queries["q1"].max_results == 2


def test_a_paper_is_not_given_to_another_work_sharing_its_title_id(
    tmp_path: Path,
) -> None:
    """Smith's DOI-less row merged into Smith's DOI record, whose t: alias
    dedupe dropped because Jones's work holds that id: Smith is still found."""
    from papervisor.dedupe.corpus import write_corpus
    from papervisor.migrate.legacy_project import LegacyProject, OldPaper
    from papervisor.migrate.runner import MigrationReport, _match

    title = {"title": "Introduction", "year": 2020}
    jones = {**title, "record_id": "t:intro", "authors": ["K Jones"], "aliases": []}
    smith = {
        **title,
        "record_id": "doi:10.1234/smith",
        "doi": "10.1234/smith",
        "authors": ["J Smith"],
        "aliases": [],
    }
    write_corpus(tmp_path, [jones, smith])
    rows = {
        "5": {**title, "authors": ["J Smith"], "doi": None},  # Smith, no DOI
        "6": {**title, "authors": ["K Jones"], "doi": None},
        "7": {**title, "authors": ["A Other"], "doi": None},  # neither
    }
    papers = {pid: OldPaper(pid, row) for pid, row in rows.items()}
    report = MigrationReport("old", str(tmp_path), "now")
    _match(LegacyProject(tmp_path, papers, [], {}), tmp_path, report)
    assert report.papers == {"5": "doi:10.1234/smith", "6": "t:intro"}
    assert [u["paper_id"] for u in report.unmatched] == ["7"]


def test_a_paper_whose_doi_is_missing_is_not_given_to_another_doi(
    tmp_path: Path,
) -> None:
    """Same title, year and first author, but another DOI: not the paper.

    A record with no DOI can still be it (its export had none)."""
    from papervisor.dedupe.corpus import write_corpus
    from papervisor.migrate.legacy_project import LegacyProject, OldPaper
    from papervisor.migrate.runner import MigrationReport, _match

    work = {"title": "Results", "year": 2021, "authors": ["J Smith"], "aliases": []}
    other = {**work, "record_id": "doi:10.1234/other", "doi": "10.1234/other"}
    plain = {**work, "title": "Methods", "record_id": "t:methods"}
    write_corpus(tmp_path, [other, plain])
    rows = {
        "8": {**work, "doi": "10.1234/missing"},  # its DOI is not in the corpus
        "9": {**work, "title": "Methods", "doi": "10.1234/methods"},
    }
    papers = {pid: OldPaper(pid, row) for pid, row in rows.items()}
    report = MigrationReport("old", str(tmp_path), "now")
    _match(LegacyProject(tmp_path, papers, [], {}), tmp_path, report)
    assert report.papers == {"9": "t:methods"}
    assert [u["paper_id"] for u in report.unmatched] == ["8"]


def test_an_empty_export_is_a_failed_query_not_a_crash(tmp_path: Path) -> None:
    """The report is written, and a corrected run is not blocked by a crash."""
    project = old_project(tmp_path, {})
    (project / "results/q2.csv").write_text("")
    out = tmp_path / "review"
    report = migrate(project, out)
    assert [f["query_id"] for f in report.failed_queries] == ["q2"]
    assert (out / "migration_report.json").is_file()
    assert sorted(report.papers) == ["0", "1", "3"]  # q1 found Ali and Li


def test_encrypted_pdfs_can_be_read() -> None:
    """Publishers often encrypt PDFs with AES; PyPDF2 needs its crypto extra."""
    from PyPDF2._encryption import CryptAES

    cipher = CryptAES(b"0123456789abcdef")
    assert cipher.decrypt(cipher.encrypt(b"call center")) == b"call center"
