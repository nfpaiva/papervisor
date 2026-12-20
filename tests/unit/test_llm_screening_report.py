"""Agreement, kappa, recall and the methods paragraph (#49, part 3)."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from papervisor.cli import main
from papervisor.llmscreen.agreement import compare
from papervisor.llmscreen.report import ReportError, write_report
from papervisor.protocol.loader import load_protocol
from papervisor.protocol.model import Criteria

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
CRITERIA = {
    "include": {"IC1": "Routes calls in a contact center"},
    "exclude": {"EC1": "Not about contact centers"},
}
CURRENT = Criteria(include=CRITERIA["include"], exclude=CRITERIA["exclude"]).version


def write_protocol(tmp_path: Path) -> Path:
    """A protocol with criteria."""
    data = {
        "id": "demo",
        "version": "2",
        "sources": ["openalex"],
        "blocks": {"a": ["call center"]},
        "queries": {"q1": {"blocks": ["a"]}},
        "criteria": CRITERIA,
    }
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def record(
    n: int,
    person: Optional[str] = None,
    llm: Optional[str] = None,
    full_text: Optional[str] = None,
    human: bool = True,
    **answer: Any,
) -> Dict[str, Any]:
    """Record ``n`` with a person's decision and an LLM answer, as given."""
    history = []
    for stage, decision in (("title_abstract", person), ("full_text", full_text)):
        if decision:
            history.append(
                {
                    "stage": stage,
                    "decision": decision,
                    "screened_by": "ada",
                    "human_override": human,
                }
            )
    result: Dict[str, Any] = {
        "record_id": f"doi:10.1000/{n}",
        "title": f"Paper {n}",
        "found_by": [{"source": "openalex", "query_id": "q1", "run": "r1"}],
        "screening_history": history,
    }
    if llm:
        result["llm_screen"] = {
            "title_abstract": {
                "decision": llm,
                "criterion": "EC1" if llm == "exclude" else None,
                "reason": "...",
                "model": "claude-opus-5-5",
                "answered_by": "claude-opus-5-5",
                "effort": "low",
                "prompt_version": "1",
                "criteria_version": CURRENT,
                "run": "20261215T100000Z",
                "at": "2026-12-15T10:00:00+00:00",
                "title_only": False,
                **answer,
            }
        }
    return result


def pairs(*counts: tuple) -> List[Dict[str, Any]]:
    """Records from (person, llm, how many) triples."""
    records: List[Dict[str, Any]] = []
    for person, llm, many in counts:
        records += [record(len(records) + i, person, llm) for i in range(many)]
    return records


def write_corpus(out: Path, records: List[Dict[str, Any]]) -> None:
    """corpus.jsonl in ``out``."""
    out.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r) + "\n" for r in records)
    (out / "corpus.jsonl").write_text(text, encoding="utf-8")


def test_kappa_and_agreement_by_hand() -> None:
    """po = 0.8, pe = 0.5, so kappa = (0.8 - 0.5) / 0.5 = 0.6."""
    result = compare(
        pairs(
            ("include", "include", 4),
            ("include", "exclude", 1),
            ("exclude", "exclude", 4),
            ("exclude", "include", 1),
        )
    )
    assert (result.compared, result.agreed, result.disagreed) == (10, 8, 2)
    assert result.kappa == pytest.approx(0.6)


def test_borderline_is_on_the_side_of_include() -> None:
    """Include beside borderline agrees; borderline beside exclude does not."""
    result = compare(
        pairs(
            ("include", "borderline", 2),
            ("borderline", "include", 1),
            ("borderline", "exclude", 1),
            ("exclude", "exclude", 2),
        )
    )
    assert (result.agreed, result.disagreed) == (5, 1)
    assert result.table["include", "borderline"] == 2
    # po = 5/6; person passes 4/6, LLM passes 3/6: pe = 1/3 + 1/6 = 1/2.
    assert result.kappa == pytest.approx((5 / 6 - 0.5) / 0.5)


def test_recall_at_the_stage_and_at_full_text() -> None:
    """Of the person's includes, how many the LLM let through."""
    records = pairs(
        ("include", "include", 2),
        ("include", "borderline", 1),
        ("include", "exclude", 1),
        ("borderline", "exclude", 1),  # not an include: not in recall
    )
    records.append(record(90, "include", "include", full_text="include"))
    records.append(record(91, "include", "exclude", full_text="include"))
    records.append(record(92, "include", "include", full_text="exclude"))
    result = compare(records)
    assert (result.person_includes, result.recalled) == (7, 5)
    assert (result.final_includes, result.final_recalled) == (2, 1)


def test_only_a_person_s_decision_is_compared() -> None:
    """A tool's decision is not the person's; one-sided records are counted."""
    records = [
        record(1, "exclude", "include", human=False),
        record(2, None, "include"),
        record(3, "include", None),
        record(4, "include", "include"),
    ]
    result = compare(records)
    assert result.compared == 1
    assert (result.llm_only, result.person_only) == (2, 1)
    assert len(result.answers) == 3


def test_kappa_is_not_defined_without_variation_or_overlap() -> None:
    """No records, or one answer from both to every record: no kappa."""
    assert compare([]).kappa is None
    all_pass = compare(pairs(("include", "borderline", 3)))
    assert all_pass.agreed == 3 and all_pass.kappa is None


def test_the_report_file(tmp_path: Path) -> None:
    """Figures, the 3x3 table, recall and the methods paragraph."""
    out = tmp_path / "out"
    records = pairs(
        ("include", "include", 4),
        ("include", "exclude", 1),
        ("exclude", "exclude", 4),
        ("exclude", "borderline", 1),
    )
    records.append(record(50, None, "exclude"))
    records.append(record(51, "include", "exclude", criteria_version="c-0"))
    write_corpus(out, records)
    protocol = load_protocol(write_protocol(tmp_path))
    assert protocol.criteria.version == CURRENT
    report = write_report(protocol, out, "title_abstract", NOW)
    assert report.path == out / "reviews" / "screening_report_2026-12-16.md"
    text = report.path.read_text(encoding="utf-8")
    assert text == report.text
    assert text.startswith("# LLM second screening: demo version 2\n")
    assert "- LLM answers: 11" in text
    assert "- Model: claude-opus-5-5 (effort low)" in text
    assert f"criteria version: {CURRENT} (the protocol's current" in text
    assert "left out of every figure: 1 (`papervisor screen`" in text
    assert "- Agreement: 8 of 10 (80%)" in text
    assert "- Cohen's kappa: 0.60" in text
    assert "| include | 4 | 0 | 1 | 5 |" in text
    assert "| exclude | 0 | 1 | 4 | 5 |" in text
    assert "| total | 4 | 1 | 5 | 10 |" in text
    assert "the LLM let 4 through (include or borderline): recall 80%" in text
    assert "Answered by the LLM, not yet decided by you: 1" in text
    paragraph = text.split("## Methods paragraph\n\n", 1)[1]
    assert "Titles and abstracts were screened by the reviewer" in paragraph
    assert "claude-opus-5-5 (effort low)" in paragraph and "on 2026-12-15" in paragraph
    assert "agreed on 8 (80%; Cohen's kappa 0.60)" in paragraph
    assert "The 2 records on which they disagreed" in paragraph
    assert "the model decided no record." in paragraph
    again = write_report(protocol, out, "title_abstract", NOW)
    assert again.path.name == "screening_report_2026-12-16-2.md"


def full_text_record(n: int, person: str, llm: str, **answer: Any) -> Dict[str, Any]:
    """Record ``n`` decided and answered at full text."""
    data = record(n, "include", llm, full_text=person, **answer)
    data["llm_screen"] = {"full_text": data["llm_screen"]["title_abstract"]}
    return data


def test_the_full_text_report_says_what_was_flagged_cut_and_not_screened(
    tmp_path: Path,
) -> None:
    """The facts of the stage, and a methods paragraph that states them."""
    out = tmp_path / "out"
    cut = {"cut": {"from_page": 30, "heading": "References", "chars": 9}}
    records = [
        full_text_record(1, "include", "include"),
        full_text_record(
            2, "include", "exclude", flags=["quote 1: not found in the text"]
        ),
        full_text_record(3, "exclude", "exclude", text=cut),
        record(4, "include"),  # passed title/abstract, no text to send
    ]
    write_corpus(out, records)
    protocol = load_protocol(write_protocol(tmp_path))
    report = write_report(protocol, out, "full_text", NOW)
    assert report.not_screened == {"doi:10.1000/4": "no_text"}
    text = report.text
    assert "- Stage: full text" in text and "- LLM answers: 3" in text
    assert "or missing): 1" in text
    assert "(over 400,000 characters): 1" in text
    assert "- Records not screened by the LLM: 1" in text
    assert (
        "  - no extracted text (no PDF, or a PDF without text such as a scan): doi:10.1000/4"
        in text
    )
    assert "- Agreement: 2 of 3 (67%)" in text
    paragraph = text.split("## Methods paragraph\n\n", 1)[1]
    assert "Full texts were screened by the reviewer" in paragraph
    assert (
        "the text extracted from the PDF, with the page of each passage marked"
        in paragraph
    )
    assert (
        "had to quote the passages supporting its answer, each with its page"
        in paragraph
    )
    assert "1 record had an answer with a quote that was not found" in paragraph
    assert "was flagged to the reviewer" in paragraph
    assert "For 1 record, longer than 400,000 characters, the references" in paragraph
    assert (
        "did not screen 1 record (1: no extracted text); the reviewer screened them alone"
        in paragraph
    )
    assert "Tables and figures are often lost" in paragraph
    assert "title, year, venue and abstract" not in paragraph


def test_a_full_text_report_without_problems_says_so(tmp_path: Path) -> None:
    """No flag, no cut, nothing missing: the paragraph is shorter."""
    out = tmp_path / "out"
    write_corpus(out, [full_text_record(1, "include", "include")])
    report = write_report(
        load_protocol(write_protocol(tmp_path)), out, "full_text", NOW
    )
    paragraph = report.text.split("## Methods paragraph\n\n", 1)[1]
    assert "Every quote was checked against the text sent: all were found." in paragraph
    assert (
        "did not screen" not in paragraph
        and "references and appendices" not in paragraph
    )
    assert "- Records not screened by the LLM: 0" in report.text


def test_the_paragraph_names_what_actually_answered(tmp_path: Path) -> None:
    """Fallback models, title-only records, several dates, current criteria."""
    records = [
        record(1, "include", "include"),
        record(
            2,
            "exclude",
            "exclude",
            answered_by="claude-other-1",
            title_only=True,
            at="2026-12-16T09:00:00+00:00",
        ),
    ]
    out = tmp_path / "out"
    write_corpus(out, records)
    text = write_report(
        load_protocol(write_protocol(tmp_path)), out, "title_abstract", NOW
    ).text
    assert "claude-opus-5-5 (1), claude-other-1 (1)" in text
    assert "between 2026-12-15 and 2026-12-16" in text
    assert "Records with no abstract (1) were screened on the title" in text
    assert "earlier criteria" not in text and "earlier wording" not in text
    assert "disagreed" not in text


def test_no_llm_answers_is_an_error(tmp_path: Path) -> None:
    """Nothing to report before `papervisor screen` has run."""
    out = tmp_path / "out"
    write_corpus(out, [record(1, "include")])
    protocol = load_protocol(write_protocol(tmp_path))
    with pytest.raises(ReportError, match="run 'papervisor screen' first"):
        write_report(protocol, out, "title_abstract", NOW)
    assert not (out / "reviews").exists()


def test_cli_screen_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """Prints the figures and the report's path; 1 without answers."""
    out = tmp_path / "out"
    write_corpus(out, pairs(("include", "include", 3), ("exclude", "include", 1)))
    argv = ["papervisor", "screen-report", "--protocol", str(write_protocol(tmp_path))]
    monkeypatch.setattr(sys, "argv", argv + ["--out", str(out)])
    with pytest.raises(SystemExit) as exited:
        main()
    assert exited.value.code == 0
    printed = capsys.readouterr().out
    assert "Title/abstract: 4 LLM answers; 4 screened by you too." in printed
    assert "Agreement 3/4" in printed and "disagreements: 1." in printed
    assert "Recall: the LLM let 3 of your 3 includes through." in printed
    assert "screening_report_" in printed
    monkeypatch.setattr(sys, "argv", argv + ["--out", str(out), "--stage", "full_text"])
    with pytest.raises(SystemExit) as exited:
        main()
    assert exited.value.code == 1
    assert "no LLM answers at full text" in capsys.readouterr().err


def test_agreement_is_on_first_decisions_recall_on_current() -> None:
    """A decision changed after seeing the LLM does not raise the agreement."""
    changed = record(1, "exclude", "include")
    changed["screening_history"].append(
        {
            "stage": "title_abstract",
            "decision": "include",
            "screened_by": "ada",
            "human_override": True,
        }
    )
    result = compare([changed, record(2, "include", "include")])
    assert result.table["exclude", "include"] == 1  # the first decision
    assert (result.agreed, result.disagreed) == (1, 1)
    assert (result.changed, result.still_disagree) == (1, 0)
    assert (result.person_includes, result.recalled) == (2, 2)  # current


def test_answers_against_other_criteria_are_left_out() -> None:
    """With the current criteria version, stale answers are only counted."""
    records = [
        record(1, "include", "exclude", criteria_version="c-0"),
        record(2, "include", "include"),
    ]
    result = compare(records, criteria_version=CURRENT)
    assert result.stale == 1 and result.compared == 1 and len(result.answers) == 1
    assert (result.person_includes, result.recalled) == (1, 1)
    assert compare(records).compared == 2  # no version: every answer


def test_a_report_of_only_stale_answers_is_an_error(tmp_path: Path) -> None:
    """Nothing comparable: rerun `papervisor screen` first."""
    out = tmp_path / "out"
    write_corpus(out, [record(1, "include", "include", criteria_version="c-0")])
    protocol = load_protocol(write_protocol(tmp_path))
    with pytest.raises(ReportError, match="all 1 LLM answers at title/abstract"):
        write_report(protocol, out, "title_abstract", NOW)
