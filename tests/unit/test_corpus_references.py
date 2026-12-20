"""The included records as BibTeX and RIS (#80)."""

import csv
from pathlib import Path
from typing import Any, Dict, List

import pytest

from papervisor.corpus.references import bibtex_keys, select, to_bibtex, to_ris

from .test_corpus_screening import record, run_cli, write_corpus, write_protocol


def decided(record_id: str, title_abstract: str, full_text: str = "", **fields: Any):
    """A record with a person's decision at one or both stages."""
    history = [{"stage": "title_abstract", "decision": title_abstract}]
    if full_text:
        history.append({"stage": "full_text", "decision": full_text})
    return record(record_id, screening_history=history, **fields)


def corpus() -> List[Dict[str, Any]]:
    """Four records: included, excluded at full text, borderline, undecided."""
    paper = dict(
        title="Routing calls with a 50% faster & smarter model",
        authors=["Jane Doe", "Søren Ångström"],
        year=2024,
        venue="Journal of Call Centers",
        doi="10.1000/a_b",
        url="https://doi.org/10.1000/a_b",
        abstract="We route calls.\nIt works.",
    )
    return [
        decided("doi:10.1000/a_b", "include", "include", **paper),
        decided("t:b", "include", "exclude", title="Excluded later"),
        decided("t:c", "borderline", title="Still open"),
        record("t:d", title="Never screened"),
    ]


def ids(records: List[Dict[str, Any]]) -> List[str]:
    """The record ids."""
    return [r["record_id"] for r in records]


def rows(path: Path) -> int:
    """The number of records in a CSV file."""
    with open(path, encoding="utf-8", newline="") as handle:
        return len(list(csv.DictReader(handle)))


def test_the_three_sets() -> None:
    """Final includes, those that passed title/abstract, and everything."""
    records = corpus()
    assert ids(select(records, "included")) == ["doi:10.1000/a_b"]
    passed = ids(select(records, "passed-title-abstract"))
    assert passed == ["doi:10.1000/a_b", "t:b", "t:c"]
    assert len(select(records, "all")) == 4


def test_a_full_text_include_without_a_title_abstract_decision_counts() -> None:
    """A migrated review has only full-text decisions."""
    only = record(
        "t:m", screening_history=[{"stage": "full_text", "decision": "include"}]
    )
    assert ids(select([only], "included")) == ["t:m"]
    assert ids(select([only], "passed-title-abstract")) == ["t:m"]


def test_a_bibtex_entry() -> None:
    """Fields the record holds, escaped; links left as they are."""
    text = to_bibtex(select(corpus(), "included"))
    assert text.startswith("@article{doe2024routing,\n")
    assert r"  title = {Routing calls with a 50\% faster \& smarter model}," in text
    assert "  author = {Jane Doe and Søren Ångström}," in text
    assert "  year = {2024}," in text
    assert "  journal = {Journal of Call Centers}," in text
    assert "  doi = {10.1000/a_b}," in text
    assert "  url = {https://doi.org/10.1000/a_b}," in text
    assert "  abstract = {We route calls. It works.}," in text
    assert text.endswith("}\n")


def test_missing_fields_are_left_out_and_preprints_are_misc() -> None:
    """Nothing is invented for a record that holds little."""
    bare = record("t:x", title="A thing")
    preprint = record("t:y", title="B", venue="arXiv", is_preprint=True, year=2023)
    text = to_bibtex([bare, preprint])
    first, second = text.split("\n\n")
    assert first == "@misc{thing,\n  title = {A thing},\n}"
    assert second.startswith("@misc{2023b,") and "howpublished = {arXiv}" in second
    assert "author" not in text and "doi" not in text
    assert to_bibtex([]) == "" and to_ris([]) == ""


def test_keys_do_not_depend_on_the_other_records() -> None:
    """The same key at every export; a clash changes only the later record."""
    one = record("t:1", title="Routing calls", authors=["Doe, Jane"], year=2024)
    two = record("t:2", title="Routing more calls", authors=["John Doe"], year=2024)
    other = record("t:0", title="Something else", authors=["A Smith"], year=2020)
    assert bibtex_keys([one]) == {"t:1": "doe2024routing"}
    keys = bibtex_keys([two, other, one])
    assert keys["t:1"] == "doe2024routing" and keys["t:0"] == "smith2020something"
    assert keys["t:2"].startswith("doe2024routing-") and len(keys["t:2"]) == 19
    assert bibtex_keys([one, two])["t:2"] == keys["t:2"]


def test_a_ris_entry() -> None:
    """One tag per line, an author per line, closed by ER."""
    text = to_ris(
        select(corpus(), "included") + [record("t:p", venue="arXiv", is_preprint=True)]
    )
    assert text.split("\n")[:11] == [
        "TY  - JOUR",
        "TI  - Routing calls with a 50% faster & smarter model",
        "AU  - Jane Doe",
        "AU  - Søren Ångström",
        "PY  - 2024",
        "JO  - Journal of Call Centers",
        "DO  - 10.1000/a_b",
        "UR  - https://doi.org/10.1000/a_b",
        "AB  - We route calls. It works.",
        "ID  - doi:10.1000/a_b",
        "ER  - ",
    ]
    assert "TY  - UNPB\nTI  - Paper t:p\nPB  - arXiv\nID  - t:p\nER  - \n" in text


def test_cli_export_writes_the_final_includes_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """.bib and .ris get the final includes; --set widens; .csv keeps all."""
    out, protocol = tmp_path / "out", write_protocol(tmp_path)
    write_corpus(out, corpus())
    args = ("export", "--protocol", protocol, "--out", str(out), "--to")
    bib, ris, copy = tmp_path / "refs.bib", tmp_path / "refs.RIS", tmp_path / "c.csv"
    assert run_cli(monkeypatch, *args, str(bib)) == 0
    assert "Wrote 1 records included at full text" in capsys.readouterr().out
    assert bib.read_text(encoding="utf-8").count("@") == 1
    assert run_cli(monkeypatch, *args, str(ris), "--set", "passed-title-abstract") == 0
    assert ris.read_text(encoding="utf-8").count("TY  - ") == 3
    assert run_cli(monkeypatch, *args, str(copy)) == 0
    assert rows(copy) == 4
    assert run_cli(monkeypatch, *args, str(copy), "--set", "included") == 0
    assert rows(copy) == 1


def test_cli_export_says_when_nothing_is_included_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty file is written and explained, not an error."""
    out, protocol = tmp_path / "out", write_protocol(tmp_path)
    write_corpus(out, [record("t:d")])
    target = tmp_path / "refs.bib"
    code = run_cli(
        monkeypatch,
        "export",
        "--protocol",
        protocol,
        "--out",
        str(out),
        "--to",
        str(target),
    )
    assert code == 0 and target.read_text() == ""
    assert "No record is included at full text yet" in capsys.readouterr().out
