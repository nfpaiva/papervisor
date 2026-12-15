"""The LLM as a second screener of titles and abstracts (#49), over a fake model."""

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest
import yaml

from papervisor.cli import main
from papervisor.corpus import compute_prisma
from papervisor.dedupe import run_dedupe
from papervisor.dedupe.corpus import load_runs
from papervisor.llm import LLMError, LLMRequest, LLMResponse
from papervisor.llmscreen import (
    ANSWER_SCHEMA,
    AnswerError,
    ScreeningError,
    ScreenSettings,
    estimate,
    parse_answer,
    run_screening,
    system_prompt,
    user_content,
)
from papervisor.llmscreen import runner as screen_runner
from papervisor.protocol import parse_protocol
from papervisor.search.records import Record
from papervisor.webui.store import ReviewStore

NOW = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
CRITERIA = {
    "include": {"IC1": "Uses AI for decisions in a contact center"},
    "exclude": {"EC1": "Not about contact centers", "EC2": "No evaluation"},
}


def protocol_data(**overrides: Any) -> Dict[str, Any]:
    """A protocol with criteria."""
    data: Dict[str, Any] = {
        "id": "review",
        "version": "1.0",
        "title": "AI in contact centers",
        "research_questions": {"RQ1": "How is AI used to route calls?"},
        "sources": ["openalex"],
        "blocks": {"setting": ["call center"], "method": ["machine learning"]},
        "queries": {"q1": {"blocks": ["setting", "method"], "rq": ["RQ1"]}},
        "criteria": CRITERIA,
    }
    data.update(overrides)
    return data


PROTOCOL = parse_protocol(protocol_data())


def record(record_id: str, **fields: Any) -> Dict[str, Any]:
    """A corpus record found by a search, with an abstract."""
    data = Record(title=f"Paper {record_id}", abstract=f"About {record_id}.").to_dict()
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


def answer(decision: str = "exclude", criterion: str = "EC1", reason: str = "x") -> str:
    """An answer as the model writes it."""
    return json.dumps({"decision": decision, "criterion": criterion, "reason": reason})


class FakeClient:
    """Answers each request with ``reply(request)``: answer text or an exception."""

    def __init__(self, reply: Optional[Callable[[LLMRequest], Any]] = None) -> None:
        self.reply = reply or (lambda request: answer())
        self.requests: List[LLMRequest] = []
        self.lock = threading.Lock()

    def complete(self, request: LLMRequest) -> LLMResponse:
        with self.lock:
            self.requests.append(request)
        text = self.reply(request)
        if isinstance(text, Exception):
            raise text
        return LLMResponse(
            text=text,
            model="claude-opus-5-5",
            stop_reason="end_turn",
            usage={"input_tokens": 500, "output_tokens": 100},
            raw={"id": "msg", "content": [{"type": "text", "text": text}]},
        )


def screen(tmp_path: Path, client: Optional[FakeClient] = None, **settings: Any) -> Any:
    """Screen ``tmp_path``'s corpus with the test protocol."""
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(protocol_data()), encoding="utf-8")
    return run_screening(
        PROTOCOL,
        path,
        tmp_path,
        client or FakeClient(),
        ScreenSettings(**settings),
        now=NOW,
    )


# --- what is sent -----------------------------------------------------------------


def test_the_system_prompt_holds_the_question_and_criteria() -> None:
    """The model screens against the protocol's own criteria text."""
    system = system_prompt(PROTOCOL)
    assert "Review: AI in contact centers" in system
    assert "- RQ1: How is AI used to route calls?" in system
    assert "- IC1: Uses AI for decisions in a contact center" in system
    assert "- EC2: No evaluation" in system
    assert "answer borderline" in system


def test_only_the_title_year_venue_and_abstract_are_sent() -> None:
    """Nothing else from the record (ids, decisions, full text) is sent."""
    sent = json.loads(
        user_content(
            record("t:a", year=2020, venue="J", screen_decision="exclude", doi="10.1/x")
        )
    )
    assert sent == {
        "title": "Paper t:a",
        "year": 2020,
        "venue": "J",
        "abstract": "About t:a.",
    }
    assert json.loads(user_content(record("t:b", abstract="  ")))["abstract"] is None


# --- the answer ---------------------------------------------------------------------


def test_a_valid_answer_is_read() -> None:
    """Codes are matched without regard to case."""
    got = parse_answer(answer("exclude", "ec2", " No   data. "), PROTOCOL.criteria)
    assert (got.decision, got.criterion, got.reason) == ("exclude", "EC2", "No data.")
    got = parse_answer(answer("borderline", ""), PROTOCOL.criteria)
    assert got.criterion is None


@pytest.mark.parametrize(
    "text, message",
    [
        ("not json", "the answer is not JSON"),
        ("[]", "the answer is not a JSON object"),
        (answer("maybe"), "decision 'maybe' is not one of"),
        (answer("exclude", ""), "an exclusion must name an exclusion criterion"),
        (answer("exclude", "IC1"), "an exclusion must name an exclusion criterion"),
        (answer("include", "EC9"), "criterion 'EC9' is not in the protocol"),
    ],
)
def test_an_unusable_answer_is_an_error(text: str, message: str) -> None:
    """An answer that does not fit the criteria is never guessed at."""
    with pytest.raises(AnswerError, match=message):
        parse_answer(text, PROTOCOL.criteria)


def test_the_schema_constrains_the_decision() -> None:
    """The API is asked for one of the three decisions."""
    assert ANSWER_SCHEMA["properties"]["decision"]["enum"] == [
        "include",
        "exclude",
        "borderline",
    ]


# --- a run --------------------------------------------------------------------------


def test_answers_go_to_llm_screen_and_never_count_as_decisions(
    tmp_path: Path,
) -> None:
    """The answer is stored beside the record; PRISMA and 'to screen' ignore it."""
    write_corpus(tmp_path, [record("t:a"), record("t:b", abstract=None)])
    before = compute_prisma(list(read_corpus(tmp_path).values()))
    client = FakeClient(
        lambda r: answer("borderline", "") if "t:b" in r.user else answer()
    )
    result = screen(tmp_path, client)
    corpus = read_corpus(tmp_path)
    entry = corpus["t:a"]["llm_screen"]["title_abstract"]
    assert entry["decision"] == "exclude" and entry["criterion"] == "EC1"
    assert entry["model"] == entry["answered_by"] == "claude-opus-5-5"
    assert entry["effort"] == "low"
    assert entry["criteria_version"] == PROTOCOL.criteria.version
    assert entry["run"] == result.run_id
    assert entry["title_only"] is False
    assert corpus["t:b"]["llm_screen"]["title_abstract"]["title_only"] is True
    assert corpus["t:a"]["screen_decision"] is None
    assert not corpus["t:a"].get("screening_history")
    assert compute_prisma(list(corpus.values())) == before
    store = ReviewStore(tmp_path / "protocol.yaml", tmp_path)
    assert store.summary()["counts"]["to_screen"] == 2
    assert dict(result.decisions) == {"exclude": 1, "borderline": 1}


def test_the_run_folder_keeps_every_request_and_answer(tmp_path: Path) -> None:
    """run.json says what was asked; responses.jsonl has each record's exchange."""
    write_corpus(tmp_path, [record("t:a")])
    result = screen(tmp_path)
    run = json.loads((result.run_dir / "run.json").read_text())
    assert run["kind"] == "llm_screening"
    assert run["model"] == "claude-opus-5-5" and run["effort"] == "low"
    assert run["criteria"]["version"] == PROTOCOL.criteria.version
    assert run["request"]["system"] == system_prompt(PROTOCOL)
    assert run["counts"]["answered"] == {"exclude": 1}
    assert run["usage"] == {"input_tokens": 500, "output_tokens": 100}
    assert run["finished_at"]
    (line,) = map(json.loads, (result.run_dir / "responses.jsonl").open())
    assert line["record_id"] == "t:a"
    assert json.loads(line["user"])["title"] == "Paper t:a"
    assert line["response"]["raw"]["id"] == "msg"
    assert line["answer"]["decision"] == "exclude"
    assert load_runs(tmp_path, "review").runs == []  # holds no records


def test_errors_are_kept_and_retried_by_the_next_run(tmp_path: Path) -> None:
    """A refusal keeps its response; an unusable answer its error; neither is stored."""
    write_corpus(tmp_path, [record("t:a"), record("t:b"), record("t:c")])
    refused = LLMResponse("", "claude-opus-5-5", "refusal", raw={"id": "no"})

    def reply(request: LLMRequest) -> Any:
        if "t:a" in request.user:
            return LLMError("the model declined the request", refused)
        if "t:b" in request.user:
            return answer("exclude", "")
        return answer()

    result = screen(tmp_path, FakeClient(reply))
    assert set(result.errors) == {"t:a", "t:b"}
    assert result.stopped is None
    lines = {
        line["record_id"]: line
        for line in map(json.loads, (result.run_dir / "responses.jsonl").open())
    }
    assert lines["t:a"]["response"]["raw"]["id"] == "no"
    assert "exclusion must name" in lines["t:b"]["error"]
    corpus = read_corpus(tmp_path)
    assert corpus["t:a"]["llm_screen"] is None and corpus["t:c"]["llm_screen"]
    again = FakeClient()
    screen(tmp_path, again)
    assert sorted(json.loads(r.user)["title"] for r in again.requests) == [
        "Paper t:a",
        "Paper t:b",
    ]


def test_a_rerun_skips_answered_records_unless_redo_or_changed(
    tmp_path: Path,
) -> None:
    """Answers are reused only for the same model, prompt and criteria."""
    write_corpus(tmp_path, [record("t:a"), record("t:b")])
    screen(tmp_path, limit=1)
    client = FakeClient()
    result = screen(tmp_path, client)
    assert len(client.requests) == 1 and result.selection.answered_before == 1
    client = FakeClient()
    screen(tmp_path, client)
    assert client.requests == []
    client = FakeClient()
    screen(tmp_path, client, redo=True)
    assert len(client.requests) == 2
    client = FakeClient()
    screen(tmp_path, client, model="claude-sonnet-5-5")
    assert len(client.requests) == 2


def test_a_record_whose_text_changed_is_asked_again(tmp_path: Path) -> None:
    """An abstract found later, or a reworded question, makes the answer stale."""
    write_corpus(tmp_path, [record("t:a", abstract=None), record("t:b")])
    first = screen(tmp_path)
    entry = read_corpus(tmp_path)["t:a"]["llm_screen"]["title_abstract"]
    assert entry["title_only"] and entry["input"].startswith("i-")
    line = json.loads((first.run_dir / "responses.jsonl").read_text().splitlines()[0])
    assert line["input"] in {
        r["llm_screen"]["title_abstract"]["input"]
        for r in read_corpus(tmp_path).values()
    }
    corpus = read_corpus(tmp_path)
    corpus["t:a"]["abstract"] = "Found by a later search."  # as dedupe enriches it
    write_corpus(tmp_path, list(corpus.values()))
    client = FakeClient()
    screen(tmp_path, client)
    assert [json.loads(r.user)["title"] for r in client.requests] == ["Paper t:a"]
    reworded = parse_protocol(
        protocol_data(research_questions={"RQ1": "How is AI used in call centers?"})
    )
    client = FakeClient()
    run_screening(reworded, tmp_path / "protocol.yaml", tmp_path, client, now=NOW)
    assert len(client.requests) == 2


def test_only_records_found_by_a_search_or_snowballing_are_screened(
    tmp_path: Path,
) -> None:
    """The records PRISMA screens; nothing else."""
    write_corpus(
        tmp_path,
        [
            record("t:a"),
            record("t:b", found_by=[], snowball=[{"seed": "t:a"}]),
            record("t:c", found_by=[]),
        ],
    )
    client = FakeClient()
    result = screen(tmp_path, client)
    assert result.selection.screenable == 2
    assert len(client.requests) == 2


def test_answers_reach_the_corpus_in_chunks_without_losing_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved under the lock as they come; a decision made meanwhile stays."""
    monkeypatch.setattr(screen_runner, "SAVE_EVERY", 2)
    write_corpus(tmp_path, [record(f"t:{n}") for n in range(5)])
    saves: List[int] = []
    real_save = screen_runner.save_answers

    def counting_save(out: Path, stage: str, answers: Dict[str, Any]) -> List[str]:
        saves.append(len(answers))
        corpus = read_corpus(out)
        corpus["t:4"]["screen_decision"] = "include"  # a person, meanwhile
        write_corpus(out, list(corpus.values()))
        return real_save(out, stage, answers)

    monkeypatch.setattr(screen_runner, "save_answers", counting_save)
    screen(tmp_path, workers=1)
    assert saves == [2, 2, 1]
    corpus = read_corpus(tmp_path)
    assert corpus["t:4"]["screen_decision"] == "include"
    assert all(r["llm_screen"] for r in corpus.values())


def test_an_answer_for_a_record_merged_away_follows_its_alias(tmp_path: Path) -> None:
    """Ids resolve through aliases; an id gone from the corpus is reported."""
    write_corpus(tmp_path, [record("t:new", aliases=["t:old"])])
    missing = screen_runner.save_answers(
        tmp_path, "title_abstract", {"t:old": {"decision": "include"}, "t:x": {}}
    )
    assert missing == ["t:x"]
    assert read_corpus(tmp_path)["t:new"]["llm_screen"]["title_abstract"] == {
        "decision": "include"
    }


def test_the_run_stops_when_every_first_request_fails(tmp_path: Path) -> None:
    """No credentials or a wrong model: stop instead of failing every record."""
    write_corpus(tmp_path, [record(f"t:{n}") for n in range(20)])

    def reply(request: LLMRequest) -> Any:
        time.sleep(0.02)  # slower than the run's bookkeeping, as a real call is
        return LLMError("no Anthropic credentials found")

    client = FakeClient(reply)
    result = screen(tmp_path, client, workers=1)
    assert result.stopped and "first 5 requests failed" in result.stopped
    assert len(client.requests) < 20
    run = json.loads((result.run_dir / "run.json").read_text())
    assert run["stopped"] == result.stopped


def test_requests_already_sent_are_kept_when_the_run_stops(tmp_path: Path) -> None:
    """After a give-up, the requests in flight are still logged and counted."""
    write_corpus(tmp_path, [record(f"t:{n}") for n in range(40)])

    def reply(request: LLMRequest) -> Any:
        time.sleep(0.02)
        return LLMError("no Anthropic credentials found")

    client = FakeClient(reply)
    result = screen(tmp_path, client, workers=4)
    assert result.stopped and len(client.requests) < 40
    lines = (result.run_dir / "responses.jsonl").read_text().splitlines()
    assert len(lines) == len(client.requests) == len(result.errors)


def test_ctrl_c_keeps_the_answers_already_sent(tmp_path: Path) -> None:
    """An interrupted run waits for the requests in flight and saves them."""
    write_corpus(tmp_path, [record(f"t:{n}") for n in range(40)])

    def reply(request: LLMRequest) -> Any:
        time.sleep(0.02)
        return answer()

    interrupted: List[bool] = []

    def progress(result: Any) -> None:
        if not interrupted:
            interrupted.append(True)
            raise KeyboardInterrupt

    client = FakeClient(reply)
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(protocol_data()), encoding="utf-8")
    settings = ScreenSettings(workers=4)
    result = run_screening(
        PROTOCOL, path, tmp_path, client, settings, now=NOW, progress=progress
    )
    assert result.stopped == "interrupted" and len(client.requests) < 40
    assert sum(result.decisions.values()) == len(client.requests)
    answered = [r for r in read_corpus(tmp_path).values() if r["llm_screen"]]
    assert len(answered) == len(client.requests)


def test_screening_needs_criteria(tmp_path: Path) -> None:
    """Without criteria there is nothing to screen against."""
    write_corpus(tmp_path, [record("t:a")])
    protocol = parse_protocol({**protocol_data(), "criteria": None})
    with pytest.raises(ScreeningError, match="has no 'criteria'"):
        run_screening(protocol, Path("p.yaml"), tmp_path, FakeClient())
    assert not (tmp_path / "runs").exists()


def test_dedupe_keeps_the_answers(tmp_path: Path) -> None:
    """Deduplicating again keeps llm_screen, like the decisions."""
    run_dir = tmp_path / "runs" / "r1"
    (run_dir / "openalex" / "q1").mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"protocol": {"id": "review"}}))
    found = Record(
        title="A paper",
        doi="10.1000/a",
        found_by=[{"source": "openalex", "query_id": "q1", "run": "r1"}],
    )
    (run_dir / "openalex" / "q1" / "records.jsonl").write_text(
        json.dumps(found.to_dict()) + "\n"
    )
    run_dedupe("review", tmp_path, now=NOW)
    screen(tmp_path)
    run_dedupe("review", tmp_path, now=NOW)
    entry = read_corpus(tmp_path)["doi:10.1000/a"]["llm_screen"]["title_abstract"]
    assert entry["decision"] == "exclude"


def test_the_estimate_prices_known_models() -> None:
    """Tokens from text length and an assumed output; dollars when listed."""
    rough = estimate("claude-opus-5-5", "s" * 400, ["u" * 400, "u" * 400])
    assert (rough.records, rough.input_tokens, rough.output_tokens) == (2, 404, 800)
    assert rough.cost == pytest.approx((404 * 4 + 800 * 20) / 1_000_000)
    assert estimate("other-model", "s", ["u"]).cost is None


# --- the command ----------------------------------------------------------------------


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run ``papervisor`` with ``argv`` and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def cli_args(tmp_path: Path) -> List[str]:
    """``screen`` arguments for ``tmp_path``."""
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(protocol_data()), encoding="utf-8")
    return ["screen", "--protocol", str(path), "--out", str(tmp_path)]


def test_dry_run_shows_the_prompt_and_cost_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """No client is made; nothing is written."""
    write_corpus(tmp_path, [record("t:a")])

    def no_client() -> Any:
        raise AssertionError("a dry run must not make a client")

    monkeypatch.setattr("papervisor.llmscreen.commands.make_client", no_client)
    assert run_cli(monkeypatch, *cli_args(tmp_path), "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Records to screen: 1 of 1 (0 already answered" in out
    assert "- EC1: Not about contact centers" in out
    assert '"title": "Paper t:a"' in out
    assert "about $0.0" in out and "Nothing was sent" in out
    assert not (tmp_path / "runs").exists()


def test_the_command_screens_and_reports(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """The options reach the request; the summary says where answers went."""
    write_corpus(tmp_path, [record("t:a"), record("t:b")])
    client = FakeClient()
    monkeypatch.setattr("papervisor.llmscreen.commands.make_client", lambda: client)
    argv = [*cli_args(tmp_path), "--model", "claude-sonnet-5-5", "--effort", "medium"]
    assert run_cli(monkeypatch, *argv, "--limit", "1") == 0
    out = capsys.readouterr().out
    assert "Screened 1 of 1 records (0 include, 1 exclude, 0 borderline)" in out
    assert "responses.jsonl" in out
    (request,) = client.requests
    assert (request.model, request.effort) == ("claude-sonnet-5-5", "medium")


def test_a_run_with_only_errors_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """Too few records to give up on, but no answer: the exit status says so."""
    write_corpus(tmp_path, [record("t:a"), record("t:b")])
    client = FakeClient(lambda request: LLMError("no Anthropic credentials found"))
    monkeypatch.setattr("papervisor.llmscreen.commands.make_client", lambda: client)
    assert run_cli(monkeypatch, *cli_args(tmp_path), "--limit", "1") == 1
    assert "1 errors" in capsys.readouterr().out


def test_the_command_reports_problems(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """A missing corpus is an error message; a bad option a usage error."""
    assert run_cli(monkeypatch, *cli_args(tmp_path)) == 1
    assert "no corpus" in capsys.readouterr().err
    assert run_cli(monkeypatch, *cli_args(tmp_path), "--workers", "99") == 2
    assert "must be at most 16" in capsys.readouterr().err
