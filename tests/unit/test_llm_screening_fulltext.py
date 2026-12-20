"""The LLM as a second screener of full texts (#50), over a fake model."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from papervisor.cli import main
from papervisor.corpus import compute_prisma
from papervisor.llm import LLMRequest
from papervisor.llmscreen import AnswerError, ScreeningError, ScreenSettings
from papervisor.llmscreen.fulltext import (
    FULLTEXT_SCHEMA,
    MAX_TEXT_CHARS,
    NotScreened,
    cut_back_matter,
    load_text,
    parse_fulltext_answer,
    squeeze,
    system_prompt,
)
from papervisor.llmscreen.runner import plan_screening

from .test_llm_screening import (
    PROTOCOL,
    FakeClient,
    protocol_data,
    read_corpus,
    record,
    screen,
    write_corpus,
)

CRITERIA = PROTOCOL.criteria
PAGES = [
    "Routing Calls with Machine Learning\nWe study a contact center of a bank.",
    "Method\nWe train a gradient-boosted model to route each incoming call to "
    "an agent.\nTable 1 shows the features.",
    "Results\nThe model cut the mean waiting time by 12% in a field experi-\n"
    "ment over six weeks.",
]
FULL_TEXT = ScreenSettings(stage="full_text", allow_remote_fulltext=True)


def with_text(
    out: Path,
    record_id: str,
    pages: Optional[List[str]] = None,
    decision: Optional[str] = "include",
    **fields: Any,
) -> Dict[str, Any]:
    """A record with an extracted text of ``pages`` in ``out/fulltext``, and
    the person's decision at title/abstract (None: not decided)."""
    pages = PAGES if pages is None else pages
    folder = out / "fulltext"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{record_id}.txt").write_text("\n\f".join(pages), "utf-8")
    data = record(
        record_id,
        fulltext_status="extracted",
        fulltext_text_path=f"fulltext/{record_id}.txt",
        fulltext_pages=len(pages),
    )
    if decision:
        data["screening_history"] = [
            {"stage": "title_abstract", "decision": decision, "source": "web"}
        ]
    data.update(fields)
    return data


def quote(text: str, page: int, criterion: str = "IC1") -> Dict[str, Any]:
    """A quote as the model writes it."""
    return {"criterion": criterion, "quote": text, "page": page}


def answer(
    decision: str = "include", criterion: str = "IC1", quotes: Any = None
) -> str:
    """A full-text answer as the model writes it; by default a quote that is
    on page 2."""
    if quotes is None:
        quotes = [quote("We train a gradient-boosted model to route each", 2)]
    return json.dumps(
        {"decision": decision, "criterion": criterion, "reason": "x", "quotes": quotes}
    )


def read(text: str, pages: Optional[List[str]] = None) -> Dict[str, Any]:
    """Parse an answer against the test pages."""
    return parse_fulltext_answer(text, CRITERIA, PAGES if pages is None else pages)


# --- what is sent --------------------------------------------------------------


def test_the_text_is_sent_whole_with_a_mark_per_page(tmp_path: Path) -> None:
    """Title, year and venue, then every page under its mark."""
    data = with_text(tmp_path, "r1", year=2021, venue="A journal")
    client = FakeClient(lambda request: answer())
    screen(tmp_path_with([data], tmp_path), client, **vars(FULL_TEXT))
    (request,) = client.requests
    header, text = request.user.split("\n\n--- full text ---\n")
    assert json.loads(header) == {
        "title": "Paper r1",
        "year": 2021,
        "venue": "A journal",
    }
    assert text == (
        f"[[page 1]]\n{PAGES[0]}\n[[page 2]]\n{PAGES[1]}\n[[page 3]]\n{PAGES[2]}"
    )
    assert "About r1." not in request.user  # the text, not the abstract
    assert request.schema == FULLTEXT_SCHEMA
    assert request.system == system_prompt(PROTOCOL)
    assert "full-text stage" in request.system and "IC1: Uses AI" in request.system
    assert "[[page N]]" in request.system


def tmp_path_with(records: List[Dict[str, Any]], out: Path) -> Path:
    """Write ``records`` as the corpus of ``out``; return ``out``."""
    write_corpus(out, records)
    return out


def test_full_texts_are_not_sent_without_the_flag(tmp_path: Path) -> None:
    """Refused before anything is read or written; a dry run is not."""
    tmp_path_with([with_text(tmp_path, "r1")], tmp_path)
    client = FakeClient()
    with pytest.raises(ScreeningError, match="only with --allow-remote-fulltext"):
        screen(tmp_path, client, stage="full_text")
    assert client.requests == [] and not (tmp_path / "runs").exists()
    plan = plan_screening(PROTOCOL, tmp_path, ScreenSettings(stage="full_text"))
    assert [r["record_id"] for r in plan.todo] == ["r1"]


# --- which records --------------------------------------------------------------


def test_records_past_title_abstract_with_a_text_are_screened(tmp_path: Path) -> None:
    """Not those excluded at title/abstract; one not decided there counts
    when it has a text. Those without a text they could send are listed."""
    scanned = record(
        "scan",
        fulltext_status="retrieved",
        fulltext_path="fulltext/scan.pdf",
        screening_history=[{"stage": "title_abstract", "decision": "include"}],
    )
    unmarked = with_text(tmp_path, "old", fulltext_pages=None)
    records = [
        with_text(tmp_path, "inc"),
        with_text(tmp_path, "bord", decision="borderline"),
        with_text(tmp_path, "undecided", decision=None),
        with_text(tmp_path, "exc", decision="exclude"),
        scanned,
        unmarked,
        record(
            "no_pdf",
            screening_history=[{"stage": "title_abstract", "decision": "include"}],
        ),
        record("untouched"),  # not decided, no text: not this stage's business
        with_text(tmp_path, "by_hand", found_by=[]),  # added by hand
    ]
    client = FakeClient(lambda request: answer())
    result = screen(tmp_path_with(records, tmp_path), client, **vars(FULL_TEXT))
    corpus = read_corpus(tmp_path)
    answered = sorted(i for i, r in corpus.items() if r.get("llm_screen"))
    assert answered == ["bord", "inc", "undecided"]
    assert result.selection.not_screened == {
        "scan": "no_text",
        "old": "no_page_marks",
        "no_pdf": "no_text",
    }
    run = json.loads((result.run_dir / "run.json").read_text("utf-8"))
    assert run["counts"]["not_screened"] == result.selection.not_screened
    assert run["stage"] == "full_text" and run["allow_remote_fulltext"] is True


def test_a_path_out_of_the_review_s_fulltext_folder_is_not_read(
    tmp_path: Path,
) -> None:
    """The corpus names the file; one outside {out}/fulltext is no text."""
    outside = tmp_path / "secret.txt"
    outside.write_text("Not a paper.", "utf-8")
    out = tmp_path / "out"
    data = with_text(out, "r1", fulltext_text_path="../secret.txt")
    with pytest.raises(NotScreened) as refused:
        load_text(data, out)
    assert refused.value.reason == "no_text"


# --- long papers -----------------------------------------------------------------


def long_paper() -> List[str]:
    """Four pages: contents, body, references from the middle of page 3, an
    appendix."""
    return [
        "Contents\nIntroduction 1\nReferences ........ 3\nAppendix A 4",
        "Introduction\n" + "Body text about call routing. " * 40,
        "More body.\nReferences\n[1] A. Author. A paper. 2019.\n" + "[2] x. " * 50,
        "Appendix A\nExtra tables.",
    ]


def test_references_and_appendices_are_cut_from_a_text_over_the_limit(
    tmp_path: Path,
) -> None:
    """From the first such heading in the second half: the contents page
    names them earlier and is kept."""
    pages = long_paper()
    kept, cut = cut_back_matter(pages)
    assert kept == [pages[0], pages[1], "More body."]
    assert cut == {
        "from_page": 3,
        "heading": "References",
        "chars": sum(map(len, pages)) - sum(map(len, kept)),
    }
    data = with_text(tmp_path, "long", pages)
    whole = load_text(data, tmp_path)
    assert whole.cut is None and len(whole.pages) == 4  # under the limit: all of it
    text = load_text(data, tmp_path, limit=1500)
    assert text.pages == kept and text.cut == cut
    assert text.reference() == {
        "path": "fulltext/long.txt",
        "sha256": whole.sha256,
        "pages": 3,
        "chars": sum(map(len, kept)),
        "cut": cut,
    }
    assert MAX_TEXT_CHARS == 400_000


def test_a_text_still_too_long_is_not_screened(tmp_path: Path) -> None:
    """With nothing to cut, or too long without it: listed, never excluded."""
    data = with_text(tmp_path, "long", long_paper())
    with pytest.raises(NotScreened) as refused:
        load_text(data, tmp_path, limit=500)
    assert refused.value.reason == "too_long"
    assert cut_back_matter(["One page.", "No such heading here."]) == (
        ["One page.", "No such heading here."],
        None,
    )


def test_the_model_is_told_where_a_text_was_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cut is in the request, in responses.jsonl and with the answer."""
    monkeypatch.setattr("papervisor.llmscreen.fulltext.MAX_TEXT_CHARS", 1500)
    monkeypatch.setattr(load_text, "__defaults__", (1500,))
    records = [with_text(tmp_path, "long", long_paper())]
    client = FakeClient(
        lambda request: answer(quotes=[quote("Body text about call routing.", 2)])
    )
    result = screen(tmp_path_with(records, tmp_path), client, **vars(FULL_TEXT))
    sent = client.requests[0].user
    assert '(The text was cut at page 3, at the heading "References"' in sent
    assert "[1] A. Author" not in sent and "Appendix A\nExtra" not in sent
    kept = read_corpus(tmp_path)["long"]["llm_screen"]["full_text"]
    assert kept["text"]["cut"]["from_page"] == 3 and kept["flags"] == []
    assert result.flagged == []


# --- the quotes -------------------------------------------------------------------


def test_a_quote_is_found_whatever_extraction_did_to_spacing() -> None:
    """Case, line breaks, hyphenation and quote marks do not matter."""
    assert squeeze("field experi-\nment, “over”  SIX weeks") == (
        "fieldexperimentoversixweeks"
    )
    found = read(answer(quotes=[quote("in a field experiment over six weeks", 3)]))
    assert found["flags"] == []
    assert found["quotes"] == [
        {
            "criterion": "IC1",
            "quote": "in a field experiment over six weeks",
            "page": 3,
            "found": True,
            "found_page": 3,
            "problem": "",
        }
    ]


def test_a_quote_that_is_not_in_the_text_flags_the_answer() -> None:
    """Made up, on another page, or too short to tell: each is said."""
    quotes = [
        quote("We train a gradient-boosted model to route each", 2),
        quote("We interviewed forty call center managers", 2),
        quote("The model cut the mean waiting time by 12%", 1),
        quote("the model", 2),
    ]
    found = read(answer(quotes=quotes))
    assert found["decision"] == "include"  # flagged, not changed
    assert found["flags"] == [
        "quote 2: not found in the text",
        "quote 3: is on page 3, not page 1",
        "quote 4: too short to check",
    ]
    assert [q["found"] for q in found["quotes"]] == [True, False, True, False]
    assert found["quotes"][2]["found_page"] == 3


def test_a_quote_across_two_pages_belongs_to_both() -> None:
    """Either page is right for a passage that runs over the page break."""
    text = "Table 1 shows the features. Results The model cut the mean waiting"
    for page in (2, 3):
        assert read(answer(quotes=[quote(text, page)]))["flags"] == []
    assert read(answer(quotes=[quote(text, 1)]))["flags"] == [
        "quote 1: is on page 2, not page 1"
    ]


def test_a_decision_owes_its_evidence() -> None:
    """An exclusion quotes for its criterion, an inclusion for an inclusion
    criterion; a borderline answer owes nothing."""
    passage = "We study a contact center of a bank."
    excluded = read(answer("exclude", "EC2", [quote(passage, 1, "EC1")]))
    assert excluded["flags"] == ["no quote for EC2, the criterion that excludes it"]
    assert read(answer("exclude", "EC2", [quote(passage, 1, "EC2")]))["flags"] == []
    assert read(answer("include", "IC1", []))["flags"] == [
        "no quote for any inclusion criterion"
    ]
    assert read(answer("include", "", [quote(passage, 1, "ic1")]))["flags"] == []
    assert read(answer("borderline", "", []))["flags"] == []


@pytest.mark.parametrize(
    "text, message",
    [
        ("not json", "not JSON"),
        (json.dumps({"decision": "maybe"}), "decision 'maybe' is not one of"),
        (answer("exclude", "IC1"), "an exclusion must name an exclusion criterion"),
        (answer(quotes="none"), "needs a 'quotes' list"),
        (answer(quotes=[{"criterion": "IC1", "page": 1}]), "quote 1 needs a 'quote'"),
        (answer(quotes=[quote("x" * 30, "2")]), "quote 1 needs a whole 'page'"),  # type: ignore[arg-type]
        (answer(quotes=[quote("x" * 30, 1, "ZZ9")]), "criterion 'ZZ9' is not in"),
    ],
)
def test_an_answer_of_another_shape_is_an_error(text: str, message: str) -> None:
    """Nothing is guessed from an answer that does not fit."""
    with pytest.raises(AnswerError, match=message):
        read(text)


# --- the run ----------------------------------------------------------------------


def test_answers_keep_their_quotes_and_never_count_as_decisions(
    tmp_path: Path,
) -> None:
    """llm_screen.full_text holds the answer, its checked quotes and the text
    by reference; the person's decisions and PRISMA are untouched."""
    records = [with_text(tmp_path, "good"), with_text(tmp_path, "made_up")]
    before = compute_prisma(records)

    def reply(request: LLMRequest) -> str:
        if "Paper made_up" in request.user:
            return answer(
                "exclude", "EC1", [quote("This paper is about bakeries " * 2, 1, "EC1")]
            )
        return answer()

    result = screen(
        tmp_path_with(records, tmp_path), FakeClient(reply), **vars(FULL_TEXT)
    )
    corpus = read_corpus(tmp_path)
    good = corpus["good"]["llm_screen"]["full_text"]
    assert (good["decision"], good["flags"], good["prompt_version"]) == (
        "include",
        [],
        "1",
    )
    assert good["quotes"][0]["found_page"] == 2
    assert good["text"]["path"] == "fulltext/good.txt" and good["text"]["pages"] == 3
    made_up = corpus["made_up"]["llm_screen"]["full_text"]
    assert made_up["decision"] == "exclude"
    assert made_up["flags"] == ["quote 1: not found in the text"]
    assert result.flagged == ["made_up"]
    assert compute_prisma(list(corpus.values())) == before
    for item in corpus.values():
        assert [h["stage"] for h in item["screening_history"]] == ["title_abstract"]
    # The title/abstract answers, if any, are another stage's: untouched.
    assert "title_abstract" not in corpus["good"]["llm_screen"]


def test_the_run_names_each_text_without_copying_it(tmp_path: Path) -> None:
    """responses.jsonl: the header sent, the text's path and hash, the answer."""
    records = [with_text(tmp_path, "r1")]
    result = screen(
        tmp_path_with(records, tmp_path),
        FakeClient(lambda r: answer()),
        **vars(FULL_TEXT),
    )
    (line,) = map(
        json.loads, (result.run_dir / "responses.jsonl").read_text("utf-8").splitlines()
    )
    assert json.loads(line["user"])["title"] == "Paper r1"
    assert (
        line["text"]["path"] == "fulltext/r1.txt" and len(line["text"]["sha256"]) == 64
    )
    assert line["answer"]["quotes"][0]["found"] is True
    logged = (result.run_dir / "responses.jsonl").read_text("utf-8")
    assert "gradient-boosted model to route each incoming call" not in logged.replace(
        line["answer"]["quotes"][0]["quote"], ""
    )
    run = json.loads((result.run_dir / "run.json").read_text("utf-8"))
    assert run["request"]["schema"] == FULLTEXT_SCHEMA
    assert "by path and hash" in run["sent_per_record"]
    assert run["text_limit_chars"] == MAX_TEXT_CHARS


def test_a_rerun_asks_again_only_when_the_text_changed(tmp_path: Path) -> None:
    """Same model and same text: answered. A text extracted again: asked."""
    tmp_path_with([with_text(tmp_path, "r1")], tmp_path)
    client = FakeClient(lambda request: answer())
    screen(tmp_path, client, **vars(FULL_TEXT))
    again = screen(tmp_path, client, **vars(FULL_TEXT))
    assert len(client.requests) == 1 and again.selection.answered_before == 1
    (tmp_path / "fulltext" / "r1.txt").write_text(
        "\n\f".join([*PAGES, "Erratum."]), "utf-8"
    )
    screen(tmp_path, client, **vars(FULL_TEXT))
    assert (
        len(client.requests) == 2 and "[[page 4]]\nErratum." in client.requests[1].user
    )


# --- the command ------------------------------------------------------------------


def run_cli(monkeypatch: pytest.MonkeyPatch, out: Path, *argv: str) -> int:
    """Run ``papervisor screen --stage full_text`` on ``out``."""
    path = out / "protocol.yaml"
    path.write_text(yaml.safe_dump(protocol_data()), "utf-8")
    args = ["papervisor", "screen", "--protocol", str(path), "--out", str(out)]
    monkeypatch.setattr("sys.argv", [*args, "--stage", "full_text", *argv])
    with pytest.raises(SystemExit) as exited:
        main()
    return int(exited.value.code or 0)


def test_the_command_refuses_full_texts_without_the_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """Exit 1 and the reason; no client is made."""
    tmp_path_with([with_text(tmp_path, "r1")], tmp_path)

    def no_client() -> None:
        raise AssertionError("no client without the flag")

    monkeypatch.setattr("papervisor.llmscreen.commands.make_client", no_client)
    assert run_cli(monkeypatch, tmp_path) == 1
    assert "only with --allow-remote-fulltext" in capsys.readouterr().err


def test_the_dry_run_shows_what_would_be_sent_and_what_cannot_be(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """The prompt, the start of the first text, the estimate, the records not
    screened, and that the flag is needed. Nothing is sent."""
    scanned = record(
        "scan",
        fulltext_status="retrieved",
        screening_history=[{"stage": "title_abstract", "decision": "include"}],
    )
    tmp_path_with([with_text(tmp_path, "r1"), scanned], tmp_path)
    assert run_cli(monkeypatch, tmp_path, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Records to screen: 1 of 1" in out
    assert "Not screened, no extracted text" in out and "\n  scan\n" in out
    assert "full-text stage" in out and "[[page 1]]\nRouting Calls" in out
    assert "assuming 1000 output tokens a record" in out
    assert "To send them: full texts are sent to an online model only with" in out
    assert out.rstrip().endswith("Nothing was sent (dry run).")
    assert not (tmp_path / "runs").exists()


def test_the_command_screens_full_texts_and_reports_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """With the flag: the answers, and how many are flagged."""
    tmp_path_with([with_text(tmp_path, "r1")], tmp_path)
    client = FakeClient(lambda request: answer(quotes=[]))
    monkeypatch.setattr("papervisor.llmscreen.commands.make_client", lambda: client)
    assert run_cli(monkeypatch, tmp_path, "--allow-remote-fulltext") == 0
    out = capsys.readouterr().out
    assert "Screened 1 of 1 records (1 include, 0 exclude, 0 borderline)" in out
    assert "Flagged: 1 answers have a quote that is not in the text" in out
    kept = read_corpus(tmp_path)["r1"]["llm_screen"]["full_text"]
    assert kept["flags"] == ["no quote for any inclusion criterion"]
