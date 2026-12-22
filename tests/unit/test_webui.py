"""The web UI on a review's corpus (#41): pages, decisions and the lock."""

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml
from flask.testing import FlaskClient

from papervisor.cli import main
from papervisor.corpus.decisions import Defaults, import_decisions, write_import
from papervisor.dedupe.corpus import LOCK_FILE, corpus_lock
from papervisor.webui import ReviewStore, create_app


def write_protocol(
    tmp_path: Path, criteria: Optional[Dict[str, Dict[str, str]]] = None
) -> Path:
    """A minimal protocol, with ``criteria`` if given."""
    data: Dict[str, Any] = {
        "id": "demo",
        "version": "1",
        "title": "Routing review",
        "sources": ["openalex"],
        "blocks": {"a": ["call center"]},
        "queries": {"q1": {"blocks": ["a"]}},
    }
    if criteria:
        data["criteria"] = criteria
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def record(n: int, **fields: Any) -> Dict[str, Any]:
    """Corpus record ``n``, found by a search."""
    return {
        "record_id": f"doi:10.1000/{n}",
        "doi": f"10.1000/{n}",
        "title": f"Paper {n} on call routing",
        "authors": ["Ada Lovelace", "Alan Turing"],
        "year": 2020,
        "abstract": f"Abstract of paper {n}.",
        "found_by": [{"source": "openalex", "query_id": "q1", "run": "r1"}],
        "snowball": [],
        "aliases": [],
        **fields,
    }


def write_corpus(out: Path, records: List[Dict[str, Any]]) -> None:
    """Write corpus.jsonl."""
    out.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r) + "\n" for r in records)
    (out / "corpus.jsonl").write_text(text, encoding="utf-8")


def read_corpus(out: Path) -> Dict[str, Dict[str, Any]]:
    """corpus.jsonl by record id."""
    lines = (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
    return {r["record_id"]: r for r in map(json.loads, lines)}


def app_for(
    tmp_path: Path,
    records: Optional[List[Dict[str, Any]]] = None,
    reviewer: Optional[str] = "ada",
    criteria: Optional[Dict[str, Dict[str, str]]] = None,
    show_llm: bool = False,
) -> Tuple[FlaskClient, Path]:
    """A test client over a corpus in tmp_path/out, and that directory."""
    out = tmp_path / "out"
    if records is not None:
        write_corpus(out, records)
    store = ReviewStore(write_protocol(tmp_path, criteria), out, reviewer)
    app = create_app(store, show_llm=show_llm)
    app.config["TESTING"] = True
    return app.test_client(), out


def token(client: FlaskClient, record_id: str) -> str:
    """The form token on a record page."""
    html = client.get("/record", query_string={"id": record_id}).get_data(True)
    found = re.search(r'name="csrf_token" value="([0-9a-f]+)"', html)
    assert found, "no decision form on the page"
    return found.group(1)


def decide(client: FlaskClient, record_id: str, decision: str, **form: str) -> Any:
    """Post a decision with the page's token."""
    data = {
        "csrf_token": token(client, record_id),
        "id": record_id,
        "stage": "title_abstract",
        "decision": decision,
        "then": "next",  # the checkbox is ticked by default
        **form,
    }
    return client.post("/decide", data=data)


def test_without_a_corpus_the_overview_says_what_to_run(tmp_path: Path) -> None:
    """No corpus yet: the page names the commands that build it."""
    client, out = app_for(tmp_path)
    html = client.get("/").get_data(True)
    assert "No corpus yet" in html and "papervisor dedupe" in html
    assert str(out) in html


def test_overview_counts_and_prisma(tmp_path: Path) -> None:
    """Counts by current decision, and the PRISMA flow from the corpus."""
    excluded = record(2, screen_decision="exclude", screen_criterion="EC1")
    client, _ = app_for(tmp_path, [record(1), excluded, record(3)])
    html = client.get("/").get_data(True)
    assert "Routing review" in html
    tiles = re.findall(r'<span class="n">(\d+)</span>([^<]+)', html)
    assert [(n, label.strip()) for n, label in tiles] == [
        ("3", "All"),
        ("2", "To screen"),
        ("0", "Included"),
        ("1", "Excluded"),
        ("0", "Borderline"),
    ]
    assert "records identified" in html and "EC1" in html


def test_records_filter_search_and_pages(tmp_path: Path) -> None:
    """Filters by decision, searches title/author/venue/id, pages by 50."""
    records = [record(n) for n in range(1, 61)]
    records[0]["screen_decision"] = "include"
    records[1]["venue"] = "Journal of Queueing"
    client, _ = app_for(tmp_path, records)
    page1 = client.get("/records").get_data(True)
    assert "60 records · page 1 of 2" in page1 and "Paper 50 on" in page1
    assert "Paper 51 on" not in page1
    page2 = client.get("/records?page=2").get_data(True)
    assert "Paper 51 on" in page2 and "Paper 1 on" not in page2
    included = client.get("/records?show=include").get_data(True)
    assert "1 record" in included and "Paper 1 on" in included
    to_screen = client.get("/records?show=to_screen").get_data(True)
    assert "59 records" in to_screen
    found = client.get("/records?q=queueing").get_data(True)
    assert "1 record" in found and "Paper 2 on" in found
    assert "1 record" in client.get("/records?q=10.1000/7 ").get_data(True)


def test_record_page_alias_and_unknown(tmp_path: Path) -> None:
    """A record by id; an alias redirects to the current id; unknown is 404."""
    client, _ = app_for(tmp_path, [record(1, aliases=["t:abc"])])
    html = client.get("/record?id=doi:10.1000/1").get_data(True)
    assert "Paper 1 on call routing" in html and "Abstract of paper 1." in html
    assert "https://doi.org/10.1000/1" in html
    moved = client.get("/record?id=t:abc")
    assert moved.status_code == 302
    assert moved.headers["Location"].endswith("/record?id=doi:10.1000/1")
    missing = client.get("/record?id=doi:nope")
    assert missing.status_code == 404 and "doi:nope" in missing.get_data(True)


def test_a_decision_goes_through_the_import_path(tmp_path: Path) -> None:
    """Saved with history, as a person's decision, and PRISMA is rewritten."""
    client, out = app_for(tmp_path, [record(1), record(2)])
    response = decide(
        client, "doi:10.1000/1", "exclude", criterion="EC2", reason="Not routing"
    )
    assert response.status_code == 302
    # "then next to screen" is ticked by default.
    assert response.headers["Location"].endswith("/record?id=doi:10.1000/2")
    saved = read_corpus(out)["doi:10.1000/1"]
    assert saved["screen_decision"] == "exclude"
    assert saved["screen_criterion"] == "EC2"
    assert saved["screen_reason"] == "Not routing"
    assert saved["screened_by"] == "ada" and saved["human_override"] is True
    [entry] = saved["screening_history"]
    assert entry["source"] == "web" and entry["stage"] == "title_abstract"
    prisma = json.loads((out / "prisma.json").read_text(encoding="utf-8"))
    assert prisma["screening"]["excluded"] == 1
    assert "EC2" in (out / "corpus.csv").read_text(encoding="utf-8")
    page = client.get("/record?id=doi:10.1000/1").get_data(True)
    assert "Not routing" in page and "(person)" in page


def test_the_same_decision_twice_changes_nothing(tmp_path: Path) -> None:
    """Repeating a decision is reported, not added to the history again."""
    client, out = app_for(tmp_path, [record(1)])
    decide(client, "doi:10.1000/1", "include", then="")
    before = (out / "corpus.jsonl").read_text(encoding="utf-8")
    response = decide(client, "doi:10.1000/1", "include", then="")
    assert response.headers["Location"].endswith("/record?id=doi:10.1000/1")
    assert (out / "corpus.jsonl").read_text(encoding="utf-8") == before
    page = client.get(response.headers["Location"]).get_data(True)
    assert "Already recorded" in page


def test_a_web_decision_is_protected_from_tools(tmp_path: Path) -> None:
    """A later import from a tool does not replace a decision made here."""
    client, out = app_for(tmp_path, [record(1)])
    decide(client, "doi:10.1000/1", "include")
    tool = tmp_path / "tool.csv"
    tool.write_text("record_id,screen_decision\ndoi:10.1000/1,exclude\n")
    result = import_decisions(out, tool, Defaults(screened_by="model:x"))
    assert result.protected == ["doi:10.1000/1 (title_abstract)"]


def test_a_decision_imported_without_a_name_reads_the_same_twice(
    tmp_path: Path,
) -> None:
    """The Decision line and the History row both say "unknown (person)" (#99)."""
    client, out = app_for(tmp_path, [record(1)])
    imported = tmp_path / "decisions.csv"
    imported.write_text(
        "record_id,screen_stage,screen_decision,screen_criterion,human_override\n"
        "doi:10.1000/1,title_abstract,exclude,EC2,true\n",
        encoding="utf-8",
    )
    write_import(out, import_decisions(out, imported, Defaults()))
    assert read_corpus(out)["doi:10.1000/1"].get("screened_by") is None
    html = client.get("/record?id=doi:10.1000/1").get_data(True)
    assert html.count("unknown (person)") == 2
    assert "<td> (person)</td>" not in html


def test_bad_posts_change_nothing(tmp_path: Path) -> None:
    """No token, an unknown stage or decision: refused, corpus untouched."""
    client, out = app_for(tmp_path, [record(1)])
    before = (out / "corpus.jsonl").read_text(encoding="utf-8")
    forged = client.post(
        "/decide",
        data={"id": "doi:10.1000/1", "stage": "title_abstract", "decision": "include"},
    )
    assert forged.status_code == 400
    no_text = decide(client, "doi:10.1000/1", "include", stage="full_text")
    assert no_text.status_code == 400 and "full_text" in no_text.get_data(True)
    wrong = decide(client, "doi:10.1000/1", "maybe", then="")
    assert wrong.status_code == 302
    page = client.get(wrong.headers["Location"]).get_data(True)
    assert "screen_decision" in page and "maybe" in page
    assert (out / "corpus.jsonl").read_text(encoding="utf-8") == before


def test_full_text_opens_once_the_text_is_there(tmp_path: Path) -> None:
    """The full-text form appears once the record's PDF is on disk."""
    with_text = record(2, fulltext_path="fulltext/2.pdf", fulltext_status="extracted")
    gone = record(3, fulltext_path="fulltext/3.pdf", fulltext_status="extracted")
    client, out = app_for(tmp_path, [record(1), with_text, gone])
    (out / "fulltext").mkdir()
    (out / "fulltext" / "2.pdf").write_bytes(b"%PDF-1.4")
    without = client.get("/record?id=doi:10.1000/1").get_data(True)
    assert without.count('name="stage"') == 1
    assert "open once the record" in without
    assert "Open the PDF" in client.get("/record?id=doi:10.1000/2").get_data(True)
    removed = client.get("/record?id=doi:10.1000/3").get_data(True)
    assert removed.count('name="stage"') == 1 and "Open the PDF" not in removed
    refused = decide(client, "doi:10.1000/3", "include", stage="full_text")
    assert refused.status_code == 400
    response = decide(client, "doi:10.1000/2", "include", stage="full_text")
    assert response.status_code == 302
    saved = read_corpus(out)["doi:10.1000/2"]
    assert saved["screen_stage"] == "full_text"


def test_the_store_follows_changes_made_by_the_cli(tmp_path: Path) -> None:
    """A corpus rewritten by another command is read again."""
    client, out = app_for(tmp_path, [record(1)])
    assert "1 record" in client.get("/records").get_data(True)
    write_corpus(out, [record(1), record(2), record(3)])
    assert "3 records" in client.get("/records").get_data(True)


@pytest.mark.skipif(sys.platform == "win32", reason="flock is POSIX only")
def test_the_corpus_lock_is_exclusive(tmp_path: Path) -> None:
    """While one writer holds the lock, another cannot take it."""
    import fcntl

    tmp_path.mkdir(exist_ok=True)
    with corpus_lock(tmp_path):
        with open(tmp_path / LOCK_FILE, "a") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with open(tmp_path / LOCK_FILE, "a") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free again


def test_cli_web_serves_the_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """`papervisor web` builds the app and runs it on localhost by default."""
    out = tmp_path / "out"
    write_corpus(out, [record(1)])
    protocol = write_protocol(tmp_path)
    ran: Dict[str, Any] = {}
    monkeypatch.setattr(
        "flask.Flask.run", lambda self, **kwargs: ran.update(kwargs, app=self)
    )
    argv = ["papervisor", "web", "--protocol", str(protocol), "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exited:
        main()
    assert exited.value.code == 0
    assert ran["host"] == "127.0.0.1" and ran["port"] == 5000
    assert "http://127.0.0.1:5000/" in capsys.readouterr().out
    client = ran["app"].test_client()
    assert "Paper 1 on call routing" in client.get("/records").get_data(True)


def test_cli_web_reports_a_bad_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """A protocol that cannot be loaded is an error, not a traceback."""
    argv = ["papervisor", "web", "--protocol", str(tmp_path / "no.yaml")]
    monkeypatch.setattr(sys, "argv", argv + ["--out", str(tmp_path)])
    with pytest.raises(SystemExit) as exited:
        main()
    assert exited.value.code == 1
    assert "Error:" in capsys.readouterr().err


def test_filters_and_list_use_the_resolved_decision(tmp_path: Path) -> None:
    """A decision kept only in the history counts, at its furthest stage."""
    history_only = record(
        1,
        screening_history=[
            {"stage": "title_abstract", "decision": "include", "at": "2026-01-01"},
            {"stage": "full_text", "decision": "exclude", "at": "2026-01-02"},
        ],
    )
    client, _ = app_for(tmp_path, [history_only, record(2)])
    excluded = client.get("/records?show=exclude").get_data(True)
    assert "1 record" in excluded and "Paper 1 on" in excluded
    assert 'class="badge exclude">exclude</span>' in excluded
    assert "Full text" in excluded
    assert "0 records" in client.get("/records?show=include").get_data(True)
    to_screen = client.get("/records?show=to_screen").get_data(True)
    assert "1 record" in to_screen and "Paper 2 on" in to_screen


def test_a_snapshot_keeps_records_and_index_together(tmp_path: Path) -> None:
    """A corpus rewritten in another order never mixes with an older index."""
    out = tmp_path / "out"
    write_corpus(out, [record(1), record(2)])
    store = ReviewStore(write_protocol(tmp_path), out)
    before = store.snapshot()
    write_corpus(out, [record(3), record(2), record(1)])
    after = store.snapshot()
    assert before is not after
    for snapshot in (before, after):
        for record_id in ("doi:10.1000/1", "doi:10.1000/2"):
            found = snapshot.find(record_id)
            assert found is not None and found["record_id"] == record_id
    assert before.find("doi:10.1000/3") is None
    assert store.snapshot() is after  # unchanged file: not read again


def test_every_template_is_packaged() -> None:
    """pyproject's package-data lists every template on disk, for real installs.

    The templates are found on disk, not from the configuration under test,
    so removing a package's entry fails here instead of passing unchecked.
    """
    import fnmatch
    import tomllib

    root = Path(__file__).parents[2]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    package_data = config["tool"]["setuptools"].get("package-data", {})
    src = root / "src"
    templates = sorted(src.rglob("*.html"))
    assert any("webui" in path.parts for path in templates)
    for path in templates:
        folder = path.parent
        while not (folder / "__init__.py").is_file():
            folder = folder.parent  # the package the template belongs to
        package = ".".join(folder.relative_to(src).parts)
        template = path.relative_to(folder).as_posix()
        patterns = package_data.get(package, [])
        assert any(fnmatch.fnmatch(template, p) for p in patterns), (package, template)


def test_only_known_host_names_are_served(tmp_path: Path) -> None:
    """Another host name (DNS rebinding) is refused, pages and posts alike."""
    client, out = app_for(tmp_path, [record(1)])
    for host in ("localhost:5000", "127.0.0.1:5000", "[::1]:5000", "LOCALHOST"):
        assert client.get("/", headers={"Host": host}).status_code == 200, host
    page = client.get("/records", headers={"Host": "evil.example:5000"})
    assert page.status_code == 400 and "Unknown host" in page.get_data(True)
    before = (out / "corpus.jsonl").read_text(encoding="utf-8")
    form = {"csrf_token": token(client, "doi:10.1000/1"), "id": "doi:10.1000/1"}
    form.update(stage="title_abstract", decision="exclude")
    posted = client.post("/decide", data=form, headers={"Host": "evil.example"})
    assert posted.status_code == 400
    assert (out / "corpus.jsonl").read_text(encoding="utf-8") == before
    store = ReviewStore(write_protocol(tmp_path), out)
    lan = create_app(store, allowed_hosts=["review.lan", "0.0.0.0"]).test_client()
    assert lan.get("/", headers={"Host": "review.lan:5000"}).status_code == 200
    assert lan.get("/", headers={"Host": "other.lan"}).status_code == 400


def test_the_overview_reads_the_corpus_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every number on the overview comes from the same snapshot."""
    client, _ = app_for(tmp_path, [record(1), record(2, screen_decision="exclude")])
    calls: List[int] = []
    real = ReviewStore.snapshot

    def counted(self: ReviewStore) -> Any:
        calls.append(1)
        return real(self)

    monkeypatch.setattr(ReviewStore, "snapshot", counted)
    assert client.get("/").status_code == 200
    assert len(calls) == 1


def test_cli_web_answers_its_own_host_and_allowed_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--host and --allow-host names are served; others are not."""
    out = tmp_path / "out"
    write_corpus(out, [record(1)])
    ran: Dict[str, Any] = {}
    monkeypatch.setattr(
        "flask.Flask.run", lambda self, **kwargs: ran.update(kwargs, app=self)
    )
    argv = ["papervisor", "web", "--protocol", str(write_protocol(tmp_path))]
    argv += ["--out", str(out), "--host", "10.0.0.5", "--allow-host", "review.lan"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit):
        main()
    client = ran["app"].test_client()
    for host, status in (
        ("10.0.0.5:5000", 200),
        ("review.lan", 200),
        ("localhost", 200),
        ("evil.example", 400),
    ):
        assert client.get("/", headers={"Host": host}).status_code == status, host


CRITERIA = {
    "include": {"IC1": "Routes calls in a contact center"},
    "exclude": {"EC1": "Not about contact centers", "EC2": "No evaluation"},
}


def llm(decision: str, criterion: Optional[str] = None, **fields: Any) -> Any:
    """An ``llm_screen`` field with one title/abstract answer."""
    answer = {
        "decision": decision,
        "criterion": criterion,
        "reason": f"The LLM's reason for {decision}.",
        "model": "claude-opus-5-5",
        "effort": "low",
        "criteria_version": "c-00000000",
        "at": "2026-12-16T10:00:00+00:00",
        "title_only": False,
        **fields,
    }
    return {"title_abstract": answer}


def person(decision: str) -> Dict[str, Any]:
    """A person's title/abstract decision, kept in the history."""
    entry = {
        "stage": "title_abstract",
        "decision": decision,
        "criterion": "EC1" if decision == "exclude" else None,
        "screened_by": "ada",
        "human_override": True,
        "at": "2026-12-16T09:00:00+00:00",
        "source": "web",
    }
    return {"screening_history": [entry]}


def page(client: FlaskClient, record_id: str) -> str:
    """A record's page."""
    return client.get("/record", query_string={"id": record_id}).get_data(True)


def test_the_llm_answer_shows_only_once_the_person_decides(tmp_path: Path) -> None:
    """Blind screening: hidden before the person's decision, shown after."""
    client, _ = app_for(tmp_path, [record(1, llm_screen=llm("exclude", "EC2"))])
    before = page(client, "doi:10.1000/1")
    assert "its answer shows once you decide" in before
    assert "The LLM&#39;s reason" not in before and "EC2 ·" not in before
    decide(client, "doi:10.1000/1", "include", then="")
    after = page(client, "doi:10.1000/1")
    assert "its answer shows once you decide" not in after
    assert "The LLM&#39;s reason for exclude." in after
    assert "claude-opus-5-5, effort low" in after
    assert "disagrees with your decision" in after


def full_text_answer(**fields: Any) -> Dict[str, Any]:
    """An ``llm_screen`` field with a full-text answer and its checked quotes."""
    quotes = [
        {
            "criterion": "IC1",
            "quote": "We route each <call> with a model.",
            "page": 2,
            "found": True,
            "found_page": 2,
            "problem": "",
        },
        {
            "criterion": "IC1",
            "quote": "A passage the paper does not have.",
            "page": 4,
            "found": False,
            "found_page": None,
            "problem": "not found in the text",
        },
    ]
    answer = dict(llm("exclude", "EC2")["title_abstract"], quotes=quotes, **fields)
    return {"full_text": answer}


def decided_at_full_text(decision: str) -> Dict[str, Any]:
    """A person's decisions: included at title/abstract, then at full text."""
    first = person("include")["screening_history"][0]
    return {
        "screening_history": [
            first,
            {**first, "stage": "full_text", "decision": decision, "criterion": None},
        ]
    }


def test_a_full_text_answer_shows_its_quotes_once_the_person_decides(
    tmp_path: Path,
) -> None:
    """Blind at full text too; then each quote with its page and its check."""
    flags = [
        "quote 2: not found in the text",
        "no quote for EC2, the criterion that excludes it",
    ]
    text = {"cut": {"from_page": 9, "heading": "References", "chars": 100}}
    answer = full_text_answer(flags=flags, text=text)
    blind = record(1, llm_screen=answer, **person("include"))
    shown = record(2, llm_screen=answer, **decided_at_full_text("include"))
    client, _ = app_for(tmp_path, [blind, shown])
    before = page(client, "doi:10.1000/1")
    assert "its answer shows once you decide" in before
    assert "We route each" not in before and "Check this answer" not in before
    after = page(client, "doi:10.1000/2")
    assert "“We route each &lt;call&gt; with a model.”" in after
    assert "IC1 · page 2" in after and "found in the text</span>" in after
    assert '<strong class="exclude">not found in the text</strong>' in after
    assert "Check this answer:" in after
    assert "no quote for EC2, the criterion that excludes it" in after
    assert after.count("quote 2: not found") == 0  # said once, by the quote
    assert "sent the text up to page 9" in after
    assert "disagrees with your decision" in after


def test_disagreements_at_full_text_are_listed(tmp_path: Path) -> None:
    """The "Person and LLM disagree" list covers the full-text stage."""
    records = [
        record(1, llm_screen=full_text_answer(), **decided_at_full_text("include")),
        record(2, llm_screen=full_text_answer(), **decided_at_full_text("exclude")),
    ]
    client, _ = app_for(tmp_path, records)
    listed = client.get("/records?show=disagree").get_data(True)
    assert (
        "Paper 1 on call routing" in listed and "Paper 2 on call routing" not in listed
    )


def test_a_tool_decision_does_not_reveal_the_llm_answer(tmp_path: Path) -> None:
    """Only a person's decision counts: an imported one keeps it hidden."""
    imported = record(1, screen_decision="exclude", llm_screen=llm("include"))
    client, _ = app_for(tmp_path, [imported])
    assert "its answer shows once you decide" in page(client, "doi:10.1000/1")
    assert client.get("/?").get_data(True).count("Person and LLM disagree") == 1
    assert "0 records" in client.get("/records?show=disagree").get_data(True)


def test_show_llm_shows_the_answer_at_once(tmp_path: Path) -> None:
    """Not blind: the answer is on the page before any decision."""
    client, _ = app_for(
        tmp_path, [record(1, llm_screen=llm("include", "IC1"))], show_llm=True
    )
    html = page(client, "doi:10.1000/1")
    assert "The LLM&#39;s reason for include." in html
    assert "its answer shows once you decide" not in html
    assert "disagrees with your decision" not in html


def test_the_answer_names_the_model_that_answered(tmp_path: Path) -> None:
    """After a server-side fallback, the page names the model that answered."""
    answers = [
        record(1, llm_screen=llm("include", answered_by="claude-other-1")),
        record(2, llm_screen=llm("include", answered_by="claude-opus-5-5")),
        record(3, llm_screen=llm("include")),  # written before answered_by
    ]
    client, _ = app_for(tmp_path, answers, show_llm=True)
    fallback = page(client, "doi:10.1000/1")
    assert "claude-other-1 (asked claude-opus-5-5), effort low" in fallback
    for number in (2, 3):
        html = page(client, f"doi:10.1000/{number}")
        assert "claude-opus-5-5, effort low" in html and "asked" not in html


def test_cli_web_show_llm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`papervisor web --show-llm` builds an app that is not blind."""
    out = tmp_path / "out"
    write_corpus(out, [record(1, llm_screen=llm("include"))])
    ran: Dict[str, Any] = {}
    monkeypatch.setattr(
        "flask.Flask.run", lambda self, **kwargs: ran.update(kwargs, app=self)
    )
    argv = ["papervisor", "web", "--protocol", str(write_protocol(tmp_path))]
    monkeypatch.setattr(sys, "argv", argv + ["--out", str(out), "--show-llm"])
    with pytest.raises(SystemExit):
        main()
    html = page(ran["app"].test_client(), "doi:10.1000/1")
    assert "The LLM&#39;s reason for include." in html


def test_disagreements_are_across_the_exclusion_line(tmp_path: Path) -> None:
    """Include and borderline are one side, exclude the other."""
    records = [
        record(1, llm_screen=llm("exclude", "EC2"), **person("include")),
        record(2, llm_screen=llm("borderline"), **person("include")),
        record(3, llm_screen=llm("borderline"), **person("exclude")),
        record(4, llm_screen=llm("exclude", "EC1"), **person("exclude")),
        record(5, llm_screen=llm("include")),  # the person has not decided
        record(6, **person("include")),  # the LLM has not answered
    ]
    client, _ = app_for(tmp_path, records)
    overview = client.get("/").get_data(True)
    tiles = re.findall(r'<span class="n">(\d+)</span>([^<]+)', overview)
    assert ("2", "Person and LLM disagree") in [(n, t.strip()) for n, t in tiles]
    assert "An LLM has screened 5 records" in overview
    # Records 1-4 both screened: 2 on the same side, kappa (0.5 - 0.5) / 0.5.
    assert "agree on 2 of 4 records (50%, Cohen's κ 0.00)" in overview
    assert "it let through 1 of your 2 includes (recall 50%)" in overview
    assert ">2 still disagree</a>" in overview
    listed = client.get("/records?show=disagree").get_data(True)
    assert "2 records" in listed
    assert "Paper 1 on" in listed and "Paper 3 on" in listed
    assert "Paper 2 on" not in listed and "Paper 5 on" not in listed
    assert "<th>LLM</th>" in listed and "EC2 · you: include" in listed


def test_other_lists_never_show_the_llm_answer(tmp_path: Path) -> None:
    """Outside the disagreement filter, the list shows only the person's side."""
    records = [record(1, llm_screen=llm("exclude", "EC2")), record(2)]
    client, _ = app_for(tmp_path, records)
    for show in ("all", "to_screen"):
        html = client.get(f"/records?show={show}").get_data(True)
        assert "<th>LLM</th>" not in html and "EC2" not in html
        assert "Person and LLM disagree" in html  # the filter is offered


def test_without_llm_answers_there_is_no_disagreement_filter(tmp_path: Path) -> None:
    """A review that never ran `papervisor screen` sees no LLM anywhere."""
    client, _ = app_for(tmp_path, [record(1)])
    overview = client.get("/").get_data(True)
    assert "Person and LLM disagree" not in overview and "Cohen" not in overview
    assert "Person and LLM disagree" not in client.get("/records").get_data(True)
    assert "LLM" not in page(client, "doi:10.1000/1")


def test_an_answer_to_earlier_criteria_says_so(tmp_path: Path) -> None:
    """The criteria changed since the LLM answered: the page notes it."""
    client, _ = app_for(
        tmp_path, [record(1, llm_screen=llm("include"))], criteria=CRITERIA
    )
    html = page(client, "doi:10.1000/1")
    assert "Answered against earlier criteria (c-00000000" not in html  # blind
    decide(client, "doi:10.1000/1", "include", then="")
    assert "Answered against earlier criteria (c-00000000" in page(
        client, "doi:10.1000/1"
    )


def test_the_criterion_is_chosen_from_the_protocol(tmp_path: Path) -> None:
    """A select of the protocol's codes; free text when it has none."""
    client, out = app_for(tmp_path, [record(1)], criteria=CRITERIA)
    html = page(client, "doi:10.1000/1")
    assert '<select name="criterion"' in html
    assert '<option value="EC2" title="No evaluation">EC2: No evaluation' in html
    assert '<optgroup label="Inclusion">' in html
    assert 'name="criterion" placeholder' not in html
    decide(client, "doi:10.1000/1", "exclude", criterion="EC2", then="")
    assert read_corpus(out)["doi:10.1000/1"]["screen_criterion"] == "EC2"
    plain, _ = app_for(tmp_path / "plain", [record(1)])
    assert 'name="criterion" placeholder' in page(plain, "doi:10.1000/1")


def test_the_overview_leaves_out_answers_to_earlier_criteria(tmp_path: Path) -> None:
    """An answer given against other criteria is counted, not compared."""
    records = [record(1, llm_screen=llm("exclude", "EC2"), **person("include"))]
    client, _ = app_for(tmp_path, records, criteria=CRITERIA)
    overview = client.get("/").get_data(True)
    assert "Cohen" not in overview  # nothing left to compare
    current = client.application.config["STORE"].protocol.criteria.version
    records[0]["llm_screen"]["title_abstract"]["criteria_version"] = current
    records.append(record(2, llm_screen=llm("exclude"), **person("include")))
    client, _ = app_for(tmp_path, records, criteria=CRITERIA)
    overview = client.get("/").get_data(True)
    assert "agree on 0 of 1 record (0%" in overview
    assert "1 answer given against earlier criteria is left out." in overview


# --- polish found while following the tutorial (#89) -------------------------


def test_the_message_after_a_decision_names_the_record(tmp_path: Path) -> None:
    """On the next record, the message says which record was decided."""
    client, _ = app_for(tmp_path, [record(1), record(2)])
    response = decide(client, "doi:10.1000/1", "include")
    assert response.headers["Location"].endswith("/record?id=doi:10.1000/2")
    html = client.get(response.headers["Location"]).get_data(True)
    assert "Saved: “Paper 1 on call routing” (Title/abstract: include)." in html


def test_the_source_filter_lists_only_sources_that_found_records(
    tmp_path: Path,
) -> None:
    """A source of the protocol with no record in the corpus is not offered."""
    out = tmp_path / "out"
    write_corpus(out, [record(1)])
    path = write_protocol(tmp_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["sources"] = ["openalex", "arxiv"]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    app = create_app(ReviewStore(path, out, "ada"))
    html = app.test_client().get("/records").get_data(True)
    assert '<option value="openalex"' in html
    assert '<option value="arxiv"' not in html


def test_decision_times_say_their_time_zone(tmp_path: Path) -> None:
    """Stored in UTC, and shown with 'UTC'; a bare date stays a date."""
    from papervisor.webui.app import when

    assert when("2026-12-20T14:36:57.123+00:00") == "2026-12-20 14:36 UTC"
    assert when("2026-12-20T15:36:57+01:00") == "2026-12-20 14:36 UTC"
    assert when("2026-01-02") == "2026-01-02" and when(None) == ""
    client, _ = app_for(tmp_path, [record(1)])
    decide(client, "doi:10.1000/1", "include", then="")
    assert re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d UTC", page(client, "doi:10.1000/1"))


def test_after_a_full_text_decision_the_next_awaits_one(tmp_path: Path) -> None:
    """Not the next record with no decision at all, as at title/abstract."""
    included = {
        "screen_stage": "title_abstract",
        "screen_decision": "include",
        "fulltext_path": "fulltext/x.pdf",
    }
    records = [
        record(1, **included),
        record(2),  # no decision at all
        record(3, screen_stage="title_abstract", screen_decision="exclude"),
        record(4, **{**included, "screen_decision": "borderline"}),
    ]
    client, out = app_for(tmp_path, records)
    (out / "fulltext").mkdir()
    (out / "fulltext" / "x.pdf").write_bytes(b"%PDF-1.4")
    assert "then next awaiting a full-text decision" in page(client, "doi:10.1000/1")
    response = decide(client, "doi:10.1000/1", "include", stage="full_text")
    assert response.headers["Location"].endswith("/record?id=doi:10.1000/4")
    response = decide(
        client, "doi:10.1000/4", "exclude", stage="full_text", criterion="EC1"
    )
    assert response.headers["Location"].endswith("/record?id=doi:10.1000/4")
    html = client.get(response.headers["Location"]).get_data(True)
    assert "No full-text decisions left to screen." in html


def test_the_next_full_text_decision_needs_the_full_text(tmp_path: Path) -> None:
    """Records still waiting for their PDF are skipped, and counted (#100)."""
    included = {"screen_stage": "title_abstract", "screen_decision": "include"}
    records = [
        record(1, **included, fulltext_path="fulltext/1.pdf"),
        record(2, **included),  # no PDF yet
        record(3, **included, fulltext_path="fulltext/gone.pdf"),  # not on disk
        record(4, **included, fulltext_path="fulltext/4.pdf"),
    ]
    client, out = app_for(tmp_path, records)
    (out / "fulltext").mkdir()
    for n in (1, 4):
        (out / "fulltext" / f"{n}.pdf").write_bytes(b"%PDF-1.4")
    response = decide(client, "doi:10.1000/1", "include", stage="full_text")
    assert response.headers["Location"].endswith("/record?id=doi:10.1000/4")
    response = decide(client, "doi:10.1000/4", "include", stage="full_text")
    assert response.headers["Location"].endswith("/record?id=doi:10.1000/4")
    html = client.get(response.headers["Location"]).get_data(True)
    assert (
        "No full-text decisions left to screen; 2 records still need their full text."
        in html
    )


def test_an_exclusion_without_a_criterion_is_saved_with_a_warning(
    tmp_path: Path,
) -> None:
    """Saved, but the page says PRISMA counts it as '(no criterion)' (#86)."""
    client, out = app_for(tmp_path, [record(1), record(2)], criteria=CRITERIA)
    response = decide(client, "doi:10.1000/1", "exclude")
    # It stays on the record, though "then next to screen" is ticked.
    assert response.headers["Location"].endswith("/record?id=doi:10.1000/1")
    assert read_corpus(out)["doi:10.1000/1"]["screen_decision"] == "exclude"
    html = client.get(response.headers["Location"]).get_data(True)
    assert "Saved without a criterion" in html
    assert "Decide again with one of EC1, EC2." in html
    # Named, it saves quietly and moves on.
    response = decide(client, "doi:10.1000/1", "exclude", criterion="EC1")
    assert response.headers["Location"].endswith("/record?id=doi:10.1000/2")
    assert "without a criterion" not in client.get("/").get_data(True)


def test_a_criterion_of_the_other_kind_is_flagged(tmp_path: Path) -> None:
    """An exclusion citing IC1, or an inclusion citing EC2, is pointed out."""
    client, _ = app_for(tmp_path, [record(1), record(2)], criteria=CRITERIA)
    response = decide(client, "doi:10.1000/1", "exclude", criterion="IC1")
    html = client.get(response.headers["Location"]).get_data(True)
    assert "IC1 is an inclusion criterion, but the record was excluded." in html
    response = decide(client, "doi:10.1000/2", "include", criterion="EC2")
    html = client.get(response.headers["Location"]).get_data(True)
    assert "EC2 is an exclusion criterion, but the record was included." in html
    # Without criteria in the protocol, the warning has no codes to offer.
    plain, _ = app_for(tmp_path / "plain", [record(1)])
    response = decide(plain, "doi:10.1000/1", "exclude", then="")
    html = plain.get(response.headers["Location"]).get_data(True)
    assert "Saved without a criterion" in html and "Decide again" not in html
