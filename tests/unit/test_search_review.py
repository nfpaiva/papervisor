"""The LLM review of the search strategy (#51), over a fake model."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from papervisor.cli import main
from papervisor.dedupe.corpus import load_runs
from papervisor.llm import LLMError, LLMRequest, LLMResponse
from papervisor.protocol import build_source_queries, parse_protocol
from papervisor.protocol.queries import SourceQuery
from papervisor.search import SearchError
from papervisor.searchreview import (
    ReviewSettings,
    count_terms,
    parse_review,
    run_search_review,
    summarize,
    user_content,
)
from papervisor.searchreview.runner import _free_paths
from papervisor.seedcheck import latest_results

from .test_seed_check import record, write_run

NOW = datetime(2026, 12, 14, 9, 30, 0, tzinfo=timezone.utc)


def protocol_data(**overrides: Any) -> Dict[str, Any]:
    """A protocol with two queries sharing the 'setting' block."""
    data: Dict[str, Any] = {
        "id": "review",
        "version": "1.2",
        "title": "AI in contact centers",
        "research_questions": {"RQ1": "How is AI used to route calls?"},
        "sources": ["openalex", "semantic_scholar"],
        "year_from": 2015,
        "language": "en",
        "blocks": {
            "setting": ["call center", "contact center"],
            "method": ["machine learning"],
            "task": ["routing"],
        },
        "queries": {
            "q1": {"blocks": ["setting", "method"], "rq": ["RQ1"]},
            "q2": {"blocks": ["setting", "task"], "rq": ["RQ1"]},
        },
    }
    data.update(overrides)
    return data


def suggestion(**fields: Any) -> Dict[str, Any]:
    """A suggestion as the model writes it."""
    item: Dict[str, Any] = {
        "heading": "text_words",
        "priority": "high",
        "target": "blocks.setting",
        "change": "Add the British spellings.",
        "reason": "Centre is common in UK and Commonwealth papers.",
        "yaml_edit": 'blocks.setting: add "call centre", "contact centre"',
        "action": "add_terms",
        "block": "setting",
        "terms": ["call centre", "contact centre"],
        "query_blocks": [],
    }
    item.update(fields)
    return item


ANSWER = {
    "overall": "A sound strategy; spelling variants are missing.",
    "suggestions": [
        suggestion(),
        suggestion(
            heading="limits_filters",
            priority="low",
            target="year_from",
            change="Consider starting in 2010.",
            reason="Early routing work predates 2015.",
            yaml_edit="year_from: 2010",
            action="other",
            block="",
            terms=[],
        ),
    ],
}


class FakeClient:
    """Answers every request with ``text`` (or raises ``error``)."""

    def __init__(self, text: str = json.dumps(ANSWER), error: Any = None) -> None:
        self.text, self.error = text, error
        self.requests: List[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return LLMResponse(
            text=self.text,
            model="claude-opus-5-5",
            stop_reason="end_turn",
            usage={"input_tokens": 900, "output_tokens": 400},
            raw={"id": "msg_1", "content": [{"type": "text", "text": self.text}]},
        )


def write_protocol(tmp_path: Path, **overrides: Any) -> Path:
    """A protocol file in ``tmp_path``."""
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(protocol_data(**overrides)), "utf-8")
    return path


def review(tmp_path: Path, client: Optional[FakeClient] = None, **kwargs: Any) -> Any:
    """Run a review of the test protocol into ``tmp_path/out``."""
    path = write_protocol(tmp_path)
    return run_search_review(
        parse_protocol(protocol_data()),
        path,
        tmp_path / "out",
        client or FakeClient(),
        now=NOW,
        **kwargs,
    )


# --- what is sent -----------------------------------------------------------------


def test_the_protocol_and_each_source_query_are_sent(tmp_path: Path) -> None:
    """RQ texts, blocks and the exact per-source queries, with not_applied."""
    protocol = parse_protocol(protocol_data())
    sent = json.loads(user_content(protocol, tmp_path, missed=True))
    assert sent["protocol"]["research_questions"] == {
        "RQ1": "How is AI used to route calls?"
    }
    assert sent["protocol"]["blocks"]["setting"] == ["call center", "contact center"]
    expected = {(q.query_id, q.source): q.query for q in build_source_queries(protocol)}
    got = {(q["query_id"], q["source"]): q["query"] for q in sent["queries_per_source"]}
    assert got == expected
    s2 = next(
        q for q in sent["queries_per_source"] if q["source"] == "semantic_scholar"
    )
    assert s2["not_applied"] == ["language"]
    assert "missed_papers" not in sent
    assert "search_results" not in sent  # no search has run yet


def searched(out: Path) -> List[str]:
    """A run in ``out``: q1 returned 12 records on OpenAlex and 2 on Semantic
    Scholar, q2 was not run; and a corpus of three records. Returns q1's
    titles."""
    protocol = parse_protocol(protocol_data())
    titles = [f"Noise number {n}" for n in range(12)]
    found = {
        "q1/openalex": [record(title) for title in titles],
        # One title again, as another source writes it, and one more.
        "q1/semantic_scholar": [record("NOISE NUMBER 3."), record("A signal")],
    }
    match = {"records": 12, "matched": 2, "no_abstract": 1, "blocks": {}, "low": True}
    entries = {"q1/openalex": {"total_available": 320, "term_match": match}}
    write_run(out, "20260101T000000Z", protocol, found, entries)
    corpus = [
        {"record_id": "a", "title": "Corpus A", "found_by": [{"query_id": "q1"}]},
        {"record_id": "b", "title": "Corpus B", "found_by": [{"query_id": "q1"}]},
        {
            "record_id": "c",
            "title": "Corpus C",
            "found_by": [{"query_id": "q1"}, {"query_id": "q2"}],
        },
    ]
    lines = "".join(json.dumps(item) + "\n" for item in corpus)
    (out / "corpus.jsonl").write_text(lines, "utf-8")
    return [*titles, "A signal"]


def test_what_each_query_returned_is_sent(tmp_path: Path) -> None:
    """Per query and source the counts of the latest run, what the query
    brought to the corpus, and ten of its titles (#66)."""
    titles = searched(tmp_path)
    protocol = parse_protocol(protocol_data())
    text = user_content(protocol, tmp_path, missed=True)
    q1, q2 = json.loads(text)["search_results"]
    sample = q1.pop("sample_titles")
    assert q1 == {
        "query_id": "q1",
        "per_source": {
            "openalex": {
                "records": 12,
                "available_on_source": 320,
                "hit_cap": False,
                "edited_since_run": False,
                "contain_query_terms": 2,
                "no_abstract_to_check": 1,
            },
            "semantic_scholar": {
                "records": 2,
                "available_on_source": 2,
                "hit_cap": False,
                "edited_since_run": False,
            },
        },
        "in_corpus": 3,
        "only_this_query": 2,
    }
    assert q2 == {
        "query_id": "q2",
        "per_source": {
            "openalex": {"status": "not_run"},
            "semantic_scholar": {"status": "not_run"},
        },
        "in_corpus": 1,
        "only_this_query": 0,
    }
    # Ten of the thirteen titles, each once, and the same ten every time.
    assert len(sample) == len(set(sample)) == 10 and set(sample) <= set(titles)
    assert user_content(protocol, tmp_path, missed=True) == text
    # Of the corpus only what the counts say is sent.
    assert "Corpus" not in text


def test_the_sample_of_titles_can_be_left_out(tmp_path: Path) -> None:
    """Without the sample the counts are still sent, and no title is."""
    searched(tmp_path)
    protocol = parse_protocol(protocol_data())
    text = user_content(protocol, tmp_path, missed=True, sample=False)
    assert (
        json.loads(text)["search_results"][0]["per_source"]["openalex"]["records"] == 12
    )
    assert "sample_titles" not in text and "Noise number" not in text


def test_an_edited_or_capped_query_is_marked(tmp_path: Path) -> None:
    """Counts of an older wording, or cut by the cap, say so."""
    protocol = parse_protocol(protocol_data(max_results_per_query=2))
    found = {"q1/openalex": [record("One"), record("Two")]}
    entries = {"q1/openalex": {"total_available": 900}}
    write_run(tmp_path, "20260101T000000Z", protocol, found, entries)
    blocks = {**protocol_data()["blocks"], "method": ["deep learning"]}
    edited = parse_protocol(protocol_data(max_results_per_query=2, blocks=blocks))
    sent = json.loads(user_content(edited, tmp_path, missed=True))
    cell = sent["search_results"][0]["per_source"]["openalex"]
    assert cell["hit_cap"] is True and cell["edited_since_run"] is True
    assert cell["available_on_source"] == 900
    assert "in_corpus" not in sent["search_results"][0]  # nothing merged yet


def test_missed_papers_from_the_seed_check_are_sent_unless_refused(
    tmp_path: Path,
) -> None:
    """Only papers no search found; the corpus itself is never sent."""
    seed_check = {
        "papers": [
            {"found": True, "label": "Found paper", "title": "Found paper"},
            {
                "found": False,
                "doi": "10.1000/missed",
                "title": None,
                "metadata": {
                    "title": "Routing calls with neural nets",
                    "abstract": "We route calls.",
                    "year": 2019,
                },
                "reasons": [
                    {"kind": "block", "text": "block 'method': none of its terms"}
                ],
            },
        ]
    }
    (tmp_path / "seed_check.json").write_text(json.dumps(seed_check), "utf-8")
    corpus = {"record_id": "doi:10.1/x", "title": "A corpus-only title"}
    (tmp_path / "corpus.jsonl").write_text(json.dumps(corpus) + "\n", "utf-8")
    protocol = parse_protocol(protocol_data())
    text = user_content(protocol, tmp_path, missed=True)
    assert json.loads(text)["missed_papers"] == [
        {
            "title": "Routing calls with neural nets",
            "doi": "10.1000/missed",
            "year": 2019,
            "abstract": "We route calls.",
            "seed_check_reasons": ["block 'method': none of its terms"],
        }
    ]
    assert "Found paper" not in text and "A corpus-only title" not in text
    assert "missed_papers" not in user_content(protocol, tmp_path, missed=False)


# --- the answer -----------------------------------------------------------------------


def test_suggestions_are_validated_and_numbered() -> None:
    """Each suggestion gets an id in order; text is trimmed."""
    answer = parse_review(json.dumps(ANSWER))
    assert [s.id for s in answer.suggestions] == ["S1", "S2"]
    assert answer.suggestions[0].terms == ["call centre", "contact centre"]
    assert answer.overall.startswith("A sound strategy")


@pytest.mark.parametrize(
    "text, message",
    [
        ("not json", "not JSON"),
        (json.dumps({"overall": "x"}), "'suggestions' list"),
        (
            json.dumps({"overall": "x", "suggestions": [suggestion(heading="vibes")]}),
            "heading 'vibes' is not one of",
        ),
        (
            json.dumps({"overall": "x", "suggestions": [{"heading": "text_words"}]}),
            "suggestion 1 lacks priority",
        ),
        (
            json.dumps(
                {"overall": "x", "suggestions": [suggestion(terms="call centre")]}
            ),
            "terms must be a list",
        ),
        (
            json.dumps(
                {"overall": "x", "suggestions": [suggestion(query_blocks="setting")]}
            ),
            "query_blocks must be a list",
        ),
    ],
)
def test_an_answer_that_does_not_fit_is_an_error(text: str, message: str) -> None:
    """Nothing is guessed from a malformed answer."""
    with pytest.raises(LLMError, match=message):
        parse_review(text)


# --- the run ---------------------------------------------------------------------------


def test_a_review_writes_its_run_report_and_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run.json keeps what was sent and received; the report and decisions follow."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-to-be-stored")
    client = FakeClient()
    result = review(tmp_path, client, settings=ReviewSettings(effort="max"))
    assert result.error is None
    run = json.loads((result.run_dir / "run.json").read_text("utf-8"))
    assert run["kind"] == "search_review"
    assert run["protocol"]["id"] == "review" and run["protocol"]["version"] == "1.2"
    assert len(run["protocol"]["sha256"]) == 64
    assert (run["model"], run["effort"], run["prompt_version"]) == (
        "claude-opus-5-5",
        "max",
        "2",
    )
    assert run["request"]["user"] == client.requests[0].user
    assert run["request"]["system"] == client.requests[0].system
    assert run["response"]["raw"]["id"] == "msg_1"
    assert [s["id"] for s in run["suggestions"]] == ["S1", "S2"]
    assert "sk-ant-not-to-be-stored" not in (result.run_dir / "run.json").read_text()

    reviews = tmp_path / "out" / "reviews"
    assert result.report == reviews / "search_review_2026-12-14.md"
    report = result.report.read_text("utf-8")
    assert "### S1 [high] blocks.setting" in report
    assert "## Boolean structure\n\nNo suggestions." in report
    decisions = yaml.safe_load(result.decisions.read_text("utf-8"))
    assert decisions["run"] == result.run_id
    assert decisions["protocol"] == {"id": "review", "version": "1.2"}
    assert {k: v["decision"] for k, v in decisions["suggestions"].items()} == {
        "S1": "pending",
        "S2": "pending",
    }


def test_a_second_review_the_same_day_gets_its_own_files(tmp_path: Path) -> None:
    """Earlier reports and decisions are never overwritten."""
    first = review(tmp_path)
    second = review(tmp_path)
    assert first.report.name == "search_review_2026-12-14.md"
    assert second.report.name == "search_review_2026-12-14-2.md"
    assert second.decisions.name == "search_review_2026-12-14-2.decisions.yaml"
    assert first.run_id != second.run_id


@pytest.mark.parametrize(
    "client, message",
    [
        (FakeClient(error=LLMError("RateLimitError: slow down")), "RateLimitError"),
        (FakeClient(text="no json here"), "not JSON"),
    ],
)
def test_a_failed_review_is_recorded_and_writes_nothing_else(
    tmp_path: Path, client: FakeClient, message: str
) -> None:
    """The request, any answer and the error stay in run.json."""
    result = review(tmp_path, client)
    assert result.error is not None and message in result.error
    run = json.loads((result.run_dir / "run.json").read_text("utf-8"))
    assert message in run["error"] and run["request"]["user"]
    assert ("response" in run) == (client.error is None)
    assert not (tmp_path / "out" / "reviews").exists()


def test_an_unusable_answer_is_kept_in_the_run(tmp_path: Path) -> None:
    """A refusal comes with the message as received: run.json keeps it."""
    refused = LLMResponse(
        text="",
        model="claude-opus-5",
        stop_reason="refusal",
        usage={"input_tokens": 900, "output_tokens": 3},
        raw={"id": "msg_2", "stop_reason": "refusal"},
    )
    error = LLMError("the model declined the request (category: cyber)", refused)
    result = review(tmp_path, FakeClient(error=error))
    run = json.loads((result.run_dir / "run.json").read_text("utf-8"))
    assert "declined" in run["error"]
    assert run["response"] == {
        "model": "claude-opus-5",
        "stop_reason": "refusal",
        "usage": {"input_tokens": 900, "output_tokens": 3},
        "raw": {"id": "msg_2", "stop_reason": "refusal"},
    }


def test_report_names_are_reserved_when_chosen(tmp_path: Path) -> None:
    """Two reviews choosing names at once get different files."""
    reviews = tmp_path / "reviews"
    first = _free_paths(reviews, NOW)
    second = _free_paths(reviews, NOW)
    assert first[0].name == "search_review_2026-12-14.md"
    assert second[0].name == "search_review_2026-12-14-2.md"
    assert second[1].name == "search_review_2026-12-14-2.decisions.yaml"


def test_review_runs_are_not_searches(tmp_path: Path) -> None:
    """Dedupe and the seed check ignore a search review's run folder."""
    result = review(tmp_path)
    run = json.loads((result.run_dir / "run.json").read_text("utf-8"))
    run["queries"] = [{"source": "openalex", "query_id": "q1", "status": "ok"}]
    (result.run_dir / "run.json").write_text(json.dumps(run), "utf-8")
    assert load_runs(tmp_path / "out", "review").runs == []
    protocol = parse_protocol(protocol_data())
    columns = latest_results(protocol, tmp_path / "out").columns
    assert not any(column.was_run for column in columns)


# --- term counts -----------------------------------------------------------------------


def fake_count(calls: List[str]) -> Any:
    """100 results, 30 more when 'call centre' is in the query."""

    def count(query: SourceQuery) -> int:
        calls.append(query.query)
        assert query.source == "openalex"
        return 130 if "call centre" in query.query else 100

    return count


def test_each_new_term_is_counted_on_each_query_using_the_block() -> None:
    """Extra = with the term minus now; each query's base is counted once."""
    protocol = parse_protocol(protocol_data(sources=["semantic_scholar"]))
    answer = parse_review(
        json.dumps({"overall": "", "suggestions": [suggestion(terms=["call centre"])]})
    )
    calls: List[str] = []
    counts = count_terms(protocol, answer.suggestions, fake_count(calls))
    rows = [
        (r.query_id, r.term, r.base, r.with_term, r.extra) for r in counts["S1"].rows
    ]
    assert rows == [
        ("q1", "call centre", 100, 130, 30),
        ("q2", "call centre", 100, 130, 30),
    ]
    assert len(calls) == 4


def test_raw_queries_without_an_openalex_string_do_not_stop_the_counts() -> None:
    """Only the queries using the block are built for OpenAlex."""
    queries = dict(protocol_data()["queries"])
    queries["q3"] = {"raw": {"semantic_scholar": "contact center routing"}}
    protocol = parse_protocol(
        protocol_data(sources=["semantic_scholar"], queries=queries)
    )
    answer = parse_review(
        json.dumps({"overall": "", "suggestions": [suggestion(terms=["call centre"])]})
    )
    counts = count_terms(protocol, answer.suggestions, fake_count([]))
    assert [(r.query_id, r.extra) for r in counts["S1"].rows] == [
        ("q1", 30),
        ("q2", 30),
    ]


def test_terms_that_cannot_be_counted_are_noted() -> None:
    """A term already there or with forbidden characters is skipped; a failed
    count is a note without secrets; only add_terms suggestions are counted."""
    protocol = parse_protocol(protocol_data())
    terms = ["Call-Center", "centre, call", "call centre"]
    answer = parse_review(
        json.dumps(
            {
                "overall": "",
                "suggestions": [
                    suggestion(terms=terms),
                    suggestion(action="other", terms=["x"]),
                ],
            }
        )
    )

    def failing(query: SourceQuery) -> int:
        if "call centre" in query.query:
            raise SearchError("HTTP 500 for key s3cret")
        return 100

    counts = count_terms(
        protocol, answer.suggestions, failing, env={"OPENALEX_API_KEY": "s3cret"}
    )
    assert list(counts) == ["S1"]
    notes = counts["S1"].notes
    assert notes[0] == "'Call-Center' not counted: already in the block"
    assert notes[1].startswith("'centre, call' not counted: ")
    assert any("count failed: SearchError: HTTP 500" in n for n in notes)
    assert not any("s3cret" in n for n in notes)
    assert [r.extra for r in counts["S1"].rows] == [None, None]


def new_query(*blocks: str) -> Dict[str, Any]:
    """A suggestion to add a query of existing blocks."""
    return suggestion(
        heading="boolean_structure",
        target="queries",
        change="Add a query of method and task.",
        yaml_edit="queries.q3: blocks [method, task]",
        action="add_query",
        block="",
        terms=[],
        query_blocks=list(blocks),
    )


def test_a_suggested_query_of_existing_blocks_is_counted_and_flagged() -> None:
    """Its OpenAlex count; far above the result cap, the count says so (#66)."""
    protocol = parse_protocol(protocol_data())
    answer = parse_review(
        json.dumps(
            {
                "overall": "",
                "suggestions": [new_query("method", "task"), new_query("nope")],
            }
        )
    )
    calls: List[str] = []

    def count(query: SourceQuery) -> int:
        calls.append(query.query)
        return 340_000

    events: List[Any] = []
    counts = count_terms(protocol, answer.suggestions, count, progress=events.append)
    assert counts["S1"].new_query == 340_000 and counts["S1"].rows == []
    assert counts["S1"].notes == [
        "new query: 340,000 results on OpenAlex, far above max_results_per_query "
        "(1,000): a search would keep only the first 1,000"
    ]
    assert len(calls) == 1
    assert "machine learning" in calls[0] and "routing" in calls[0]
    assert "call center" not in calls[0]
    assert events[0].message == (
        "  count 1: a new query of method AND task ... 340000 results"
    )
    assert counts["S2"].new_query is None
    assert counts["S2"].notes == ["no block named 'nope': not counted"]


def test_a_count_within_reach_of_the_cap_is_not_flagged() -> None:
    """Ten times the cap is the line; a failed count is a note."""
    protocol = parse_protocol(protocol_data())
    answer = parse_review(
        json.dumps({"overall": "", "suggestions": [new_query("method", "task")]})
    )
    counts = count_terms(protocol, answer.suggestions, lambda query: 10_000)
    assert counts["S1"].new_query == 10_000 and counts["S1"].notes == []

    def failing(query: SourceQuery) -> int:
        raise SearchError("HTTP 500")

    counts = count_terms(protocol, answer.suggestions, failing)
    assert counts["S1"].new_query is None
    assert counts["S1"].notes == ["new query: count failed: SearchError: HTTP 500"]


def test_a_term_that_takes_a_query_far_above_the_cap_is_flagged() -> None:
    """Only when the term does it: not for a query already far above."""
    protocol = parse_protocol(protocol_data())
    answer = parse_review(
        json.dumps({"overall": "", "suggestions": [suggestion(terms=["call centre"])]})
    )

    def count(query: SourceQuery) -> int:
        if "call centre" in query.query:
            return 50_000
        return 20_000 if "routing" in query.query else 100

    counts = count_terms(protocol, answer.suggestions, count)
    assert counts["S1"].notes == [
        "q1 with 'call centre': 50,000 results on OpenAlex, far above "
        "max_results_per_query (1,000): a search would keep only the first 1,000"
    ]


def test_a_suggested_query_s_count_goes_into_the_run_and_the_report(
    tmp_path: Path,
) -> None:
    """The report gives the count and the flag under the suggestion."""
    answer = {"overall": "Fine.", "suggestions": [new_query("method", "task")]}
    client = FakeClient(json.dumps(answer))
    result = review(tmp_path, client, count=lambda query: 340_000)
    run = json.loads((result.run_dir / "run.json").read_text("utf-8"))
    assert run["counts"]["S1"]["new_query"] == 340_000
    assert run["suggestions"][0]["query_blocks"] == ["method", "task"]
    report = result.report.read_text("utf-8")
    assert "As a new query, on OpenAlex: 340,000 results." in report
    assert "- new query: 340,000 results on OpenAlex, far above" in report
    # papervisor does not add queries: the person does, if they accept.
    decisions = yaml.safe_load(result.decisions.read_text("utf-8"))
    assert "terms" not in decisions["suggestions"]["S1"]


def test_the_run_says_what_of_the_searches_was_sent(tmp_path: Path) -> None:
    """How many queries' results and how many titles went with the request."""
    searched(tmp_path / "out")
    run = json.loads((review(tmp_path).run_dir / "run.json").read_text("utf-8"))
    assert (run["search_results_sent"], run["sample_titles_sent"]) == (2, 10)
    plain = review(tmp_path, settings=ReviewSettings(sample=False))
    run = json.loads((plain.run_dir / "run.json").read_text("utf-8"))
    assert (run["search_results_sent"], run["sample_titles_sent"]) == (2, 0)


def test_counts_go_into_the_run_and_the_report(tmp_path: Path) -> None:
    """With a count function, the report shows a table per suggestion."""
    result = review(tmp_path, count=fake_count([]))
    run = json.loads((result.run_dir / "run.json").read_text("utf-8"))
    assert run["counts"]["S1"]["rows"][0]["extra"] == 30
    report = result.report.read_text("utf-8")
    assert "| call centre | q1 | 100 | 130 | 30 |" in report


# --- decisions -------------------------------------------------------------------------


def decide(path: Path, **decisions: str) -> None:
    """Mark suggestions in a decisions file, as a person would."""
    data = yaml.safe_load(path.read_text("utf-8"))
    for suggestion_id, decision in decisions.items():
        data["suggestions"][suggestion_id]["decision"] = decision
    path.write_text(yaml.safe_dump(data, sort_keys=False), "utf-8")


def test_decisions_give_the_methods_sentence(tmp_path: Path) -> None:
    """Counts by decision, pending ones listed, and the sentence."""
    result = review(tmp_path)
    assert result.decisions.read_text("utf-8").startswith("# Decide each suggestion")
    decide(result.decisions, S1="accepted")
    summary = summarize(result.decisions)
    assert (summary.accepted, summary.rejected, summary.pending) == (["S1"], [], ["S2"])
    assert summary.sentence == (
        "The search strategy (protocol review version 1.2) was checked against "
        "the PRESS checklist with the help of claude-opus-5-5 on 2026-12-14; "
        "1 of 2 suggestions were adopted."
    )


def test_bad_decisions_are_errors(tmp_path: Path) -> None:
    """A decision must be known; the ids must be the run's."""
    from papervisor.searchreview import DecisionsError

    result = review(tmp_path)
    decide(result.decisions, S1="maybe")
    with pytest.raises(DecisionsError, match="S1: decision must be one of"):
        summarize(result.decisions)
    data = yaml.safe_load(result.decisions.read_text("utf-8"))
    data["suggestions"]["S1"]["decision"] = "accepted"
    data["suggestions"]["S9"] = {"decision": "accepted"}
    result.decisions.write_text(yaml.safe_dump(data), "utf-8")
    with pytest.raises(DecisionsError, match=r"unknown \['S9'\]"):
        summarize(result.decisions)


# --- the commands ----------------------------------------------------------------------


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run ``papervisor`` with ``argv`` and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def test_cli_dry_run_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """--dry-run prints the request and makes no client."""

    def no_client() -> None:
        raise AssertionError("a dry run must not make a client")

    monkeypatch.setattr("papervisor.searchreview.commands.make_client", no_client)
    path = write_protocol(tmp_path)
    argv = ["protocol", "review", "--protocol", str(path), "--out", str(tmp_path / "o")]
    assert run_cli(monkeypatch, *argv, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Model: claude-opus-5-5 (effort high)" in out
    assert "How is AI used to route calls?" in out
    assert out.rstrip().endswith("Nothing was sent (dry run).")
    assert not (tmp_path / "o").exists()


def test_cli_dry_run_shows_the_counts_and_the_sample(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """What the searches returned is shown as it would be sent; --no-sample
    leaves the titles out."""
    path = write_protocol(tmp_path)
    searched(tmp_path / "o")
    argv = ["protocol", "review", "--protocol", str(path), "--out", str(tmp_path / "o")]
    assert run_cli(monkeypatch, *argv, "--dry-run") == 0
    out = capsys.readouterr().out
    assert '"available_on_source": 320' in out and '"sample_titles"' in out
    assert "Noise number" in out
    assert run_cli(monkeypatch, *argv, "--dry-run", "--no-sample") == 0
    out = capsys.readouterr().out
    assert '"available_on_source": 320' in out and "Noise number" not in out


def test_cli_review_and_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """``review`` writes the files; ``review-summary`` counts the decisions."""
    client = FakeClient()
    monkeypatch.setattr("papervisor.searchreview.commands.make_client", lambda: client)
    path = write_protocol(tmp_path)
    out = tmp_path / "out"
    argv = ["protocol", "review", "--protocol", str(path), "--out", str(out)]
    assert run_cli(monkeypatch, *argv, "--model", "claude-sonnet-5-5") == 0
    printed = capsys.readouterr().out
    assert "2 suggestions (1 high, 0 medium, 1 low)." in printed
    assert client.requests[0].model == "claude-sonnet-5-5"
    decisions = next((out / "reviews").glob("*.decisions.yaml"))
    decide(decisions, S1="accepted", S2="rejected")
    summary = ["protocol", "review-summary", "--decisions", str(decisions)]
    assert run_cli(monkeypatch, *summary) == 0
    printed = capsys.readouterr().out
    assert "2 suggestions: 1 accepted, 0 partly accepted, 1 rejected, 0 pending." in (
        printed
    )
    assert "1 of 2 suggestions were adopted." in printed


def test_cli_failed_review_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """The error and where the run is kept go to stderr."""
    client = FakeClient(error=LLMError("no Anthropic credentials found"))
    monkeypatch.setattr("papervisor.searchreview.commands.make_client", lambda: client)
    path = write_protocol(tmp_path)
    argv = ["protocol", "review", "--protocol", str(path), "--out", str(tmp_path / "o")]
    assert run_cli(monkeypatch, *argv) == 1
    err = capsys.readouterr().err
    assert "Error: no Anthropic credentials found" in err
    assert "is kept in" in err


# --- progress (#65) ---------------------------------------------------------------


def test_progress_reports_the_request_the_answer_and_each_count(
    tmp_path: Path,
) -> None:
    """One event when the request is sent, one for the answer, one per count."""
    events: List[Any] = []
    review(tmp_path, count=fake_count([]), progress=events.append)
    kinds = [e.kind for e in events]
    assert kinds[:3] == ["request_sent", "answer_received", "step"]
    assert "claude-opus-5-5 (effort" in events[0].message
    assert "can take a few minutes" in events[0].message
    assert events[1].data["suggestions"] == 2
    counts = [e for e in events if e.kind == "count"]
    assert [(e.data["query_id"], e.data["term"]) for e in counts][:4] == [
        ("q1", None),
        ("q1", "call centre"),
        ("q2", None),
        ("q2", "call centre"),
    ]
    assert [e.data["number"] for e in counts] == list(range(1, len(counts) + 1))
    assert counts[0].message == "  count 1: q1 as it is ... 100 results"
    assert counts[1].message == "  count 2: q1 with 'call centre' ... 130 results"


def test_a_failed_review_reports_no_answer(tmp_path: Path) -> None:
    """When the request fails, only its sending was reported."""
    events: List[Any] = []
    client = FakeClient(error=LLMError("the API refused"))
    result = review(tmp_path, client, progress=events.append)
    assert result.error
    assert [e.kind for e in events] == ["request_sent"]


def test_cli_review_progress_goes_to_stderr_unless_quiet(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """The progress lines are on stderr; --quiet leaves stderr empty."""
    monkeypatch.setattr(
        "papervisor.searchreview.commands.make_client", lambda: FakeClient()
    )
    path = write_protocol(tmp_path)
    argv = ["protocol", "review", "--protocol", str(path), "--out", str(tmp_path / "o")]
    assert run_cli(monkeypatch, *argv) == 0
    loud = capsys.readouterr()
    assert "Asking claude-opus-5-5" in loud.err
    assert "Answer received after 0 s: 2 suggestions." in loud.err
    assert "Asking" not in loud.out
    assert run_cli(monkeypatch, *argv, "--quiet") == 0
    assert capsys.readouterr().err == ""
