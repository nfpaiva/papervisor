"""The search run: files written, run.json, failures, and the CLI."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
import yaml

from papervisor.cli import main
from papervisor.identifiers import make_record_id, normalize_title
from papervisor.progress import ProgressEvent
from papervisor.protocol import load_protocol
from papervisor.protocol.queries import SourceQuery
from papervisor.search import (
    MissingImportError,
    Page,
    PoliteClient,
    Record,
    SearchContext,
    SearchError,
)
from papervisor.search.records import SCREENING_FIELDS
from papervisor.search.runner import run_search

NOW = datetime(2026, 12, 8, 21, 0, 0, tzinfo=timezone.utc)


def write_protocol(tmp_path: Path, **overrides: Any) -> Path:
    """Write a two-query, two-source protocol and return its path."""
    data: Dict[str, Any] = {
        "id": "demo",
        "version": "2",
        "sources": ["openalex", "arxiv"],
        "max_results_per_query": 3,
        "blocks": {"a": ["call center"], "b": ["routing"]},
        "queries": {"q1": {"blocks": ["a", "b"]}, "q2": {"blocks": ["a"]}},
        **overrides,
    }
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


class FakeConnector:
    """Returns two pages of numbered records, or raises a scripted error."""

    def __init__(self, name: str, error: Exception | None = None) -> None:
        self.name = name
        self.error = error
        self.seen: List[SourceQuery] = []

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        self.seen.append(query)
        for page in (1, 2):
            if self.error is not None and page == 2:
                raise self.error
            records = [
                Record(
                    title=f"{self.name} {query.query_id} paper {page}-{i}", year=2020
                )
                for i in range(2)
            ]
            yield Page(
                raw=f'{{"page": {page}}}'.encode(),
                raw_ext="json",
                records=records,
                total_available=40,
                request={"page": page},
            )


def run(tmp_path: Path, connectors: Dict[str, FakeConnector], **kwargs: Any) -> Any:
    """Run the protocol in tmp_path with fake connectors."""
    protocol_path = write_protocol(tmp_path, **kwargs.pop("protocol", {}))
    return run_search(
        load_protocol(protocol_path),
        protocol_path,
        tmp_path / "out",
        lambda source: connectors[source],
        env={},
        now=NOW,
        **kwargs,
    )


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    """Read a JSON-lines file."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_run_writes_raw_pages_records_and_run_json(tmp_path: Path) -> None:
    """Every search gets its raw pages and capped records; run.json sums up."""
    connectors = {s: FakeConnector(s) for s in ("openalex", "arxiv")}
    result = run(tmp_path, connectors)
    assert result.run_id == "20261208T210000Z"
    query_dir = result.run_dir / "openalex" / "q1"
    assert sorted(p.name for p in query_dir.iterdir()) == [
        "page_001.json",
        "page_002.json",
        "records.jsonl",
    ]
    records = read_jsonl(query_dir / "records.jsonl")
    assert len(records) == 3  # max_results_per_query caps 4 found records
    assert records[0]["found_by"] == [
        {"source": "openalex", "query_id": "q1", "run": "20261208T210000Z"}
    ]
    assert all(records[0][name] is None for name in SCREENING_FIELDS)
    assert records[0]["record_id"] == make_record_id(None, records[0]["title"], 2020)

    run_json = json.loads((result.run_dir / "run.json").read_text())
    assert (
        run_json["protocol"]["id"] == "demo" and run_json["protocol"]["version"] == "2"
    )
    assert len(run_json["protocol"]["sha256"]) == 64
    assert [(q["source"], q["query_id"]) for q in run_json["queries"]] == [
        ("openalex", "q1"),
        ("arxiv", "q1"),
        ("openalex", "q2"),
        ("arxiv", "q2"),
    ]
    first = run_json["queries"][0]
    assert first["status"] == "ok" and first["records"] == 3
    assert first["total_available"] == 40 and first["pages"] == 2
    assert first["query"].startswith('"call center"')
    assert run_json["counts"]["records_total"] == 12
    assert run_json["counts"]["records_per_source"] == {"openalex": 6, "arxiv": 6}


def test_one_connector_per_source_for_the_whole_run(tmp_path: Path) -> None:
    """Rate limits hold across queries: the factory is asked once per source."""
    created: List[str] = []

    def factory(source: str) -> FakeConnector:
        created.append(source)
        return FakeConnector(source)

    protocol_path = write_protocol(tmp_path)
    run_search(
        load_protocol(protocol_path),
        protocol_path,
        tmp_path / "out",
        factory,
        env={},
        now=NOW,
    )
    assert sorted(created) == ["arxiv", "openalex"]


def test_failure_is_recorded_and_the_run_continues(tmp_path: Path) -> None:
    """A source error keeps the pages so far and does not stop other searches."""
    connectors = {
        "openalex": FakeConnector("openalex", SearchError("gave up: HTTP 429")),
        "arxiv": FakeConnector("arxiv"),
    }
    result = run(tmp_path, connectors)
    assert len(result.failed) == 2
    run_json = json.loads((result.run_dir / "run.json").read_text())
    failed = run_json["queries"][0]
    assert failed["status"] == "error" and "HTTP 429" in failed["error"]
    assert failed["records"] == 2 and failed["pages"] == 1
    assert run_json["queries"][1]["status"] == "ok"
    assert run_json["counts"]["queries_failed"] == 2


def test_missing_import_is_not_a_failure(tmp_path: Path) -> None:
    """A missing Publish or Perish export is reported but does not fail the run."""
    connectors = {"openalex": FakeConnector("openalex", MissingImportError("no file"))}
    result = run(tmp_path, connectors, protocol={"sources": ["openalex"]})
    assert result.failed == []
    run_json = json.loads((result.run_dir / "run.json").read_text())
    assert run_json["counts"]["queries_missing_import"] == 2


def test_runs_never_overwrite_each_other(tmp_path: Path) -> None:
    """Two runs in the same second get distinct directories."""
    connectors = {s: FakeConnector(s) for s in ("openalex", "arxiv")}
    first = run(tmp_path, connectors)
    second = run(tmp_path, connectors)
    assert first.run_dir != second.run_dir
    assert second.run_id == "20261208T210000Z-2"


def test_source_selection(tmp_path: Path) -> None:
    """--source limits the run to the chosen sources."""
    connectors = {s: FakeConnector(s) for s in ("openalex", "arxiv")}
    run(tmp_path, connectors, sources=["arxiv"])
    assert connectors["openalex"].seen == []
    assert len(connectors["arxiv"].seen) == 2


def test_run_json_hashes_the_protocol_as_searched(tmp_path: Path) -> None:
    """Editing the protocol file during a run does not change the recorded hash."""
    protocol_path = write_protocol(tmp_path)
    original = hashlib.sha256(protocol_path.read_bytes()).hexdigest()

    class EditingConnector(FakeConnector):
        def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
            protocol_path.write_text("edited: true\n", encoding="utf-8")
            yield from super().search(query, context)

    connectors = {s: EditingConnector(s) for s in ("openalex", "arxiv")}
    result = run_search(
        load_protocol(protocol_path),
        protocol_path,
        tmp_path / "out",
        lambda source: connectors[source],
        env={},
        now=NOW,
    )
    run_json = json.loads((result.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_json["protocol"]["sha256"] == original


def test_repeated_source_runs_once(tmp_path: Path) -> None:
    """--source arxiv --source arxiv searches arXiv once per query."""
    connectors = {s: FakeConnector(s) for s in ("openalex", "arxiv")}
    result = run(tmp_path, connectors, sources=["arxiv", "arxiv"])
    assert len(connectors["arxiv"].seen) == 2
    assert len(result.outcomes) == 2


def test_record_ids_ignore_case_accents_and_punctuation() -> None:
    """Title-based ids are stable across trivial differences."""
    assert normalize_title("  Réal-Time  Decisions! ") == "real time decisions"
    assert make_record_id(None, "Réal-time decisions", 2020) == make_record_id(
        None, "real time DECISIONS.", 2020
    )
    assert make_record_id(None, "x", 2020) != make_record_id(None, "x", 2021)
    assert make_record_id("https://doi.org/10.1000/ABC", "x", 1) == "doi:10.1000/abc"
    assert make_record_id(None, "", None) is None


# --- CLI ----------------------------------------------------------------------


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run papervisor with argv and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def test_cli_dry_run_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """--dry-run lists the searches and creates no run directory."""
    protocol_path = write_protocol(tmp_path)
    out = tmp_path / "out"
    code = run_cli(
        monkeypatch,
        "search",
        "--protocol",
        str(protocol_path),
        "--out",
        str(out),
        "--dry-run",
    )
    assert code == 0
    assert "4 searches; nothing was sent" in capsys.readouterr().out
    assert not out.exists()


def test_cli_search_runs_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """The CLI runs every search and exits 1 when one failed."""
    connectors = {
        "openalex": FakeConnector("openalex"),
        "arxiv": FakeConnector("arxiv", SearchError("HTTP 503")),
    }
    monkeypatch.setattr("papervisor.search.default_connector", lambda s: connectors[s])
    protocol_path = write_protocol(tmp_path)
    code = run_cli(
        monkeypatch,
        "search",
        "--protocol",
        str(protocol_path),
        "--out",
        str(tmp_path / "out"),
    )
    out = capsys.readouterr().out
    assert code == 1
    assert "openalex         q1           3 of 40" in out
    assert "[error] SearchError: HTTP 503" in out
    assert "written to" in out


def test_cli_reports_publish_or_perish_rows_outside_the_years(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """The example's 2011 row is left out, said so, and kept in run.json (#87)."""
    example = Path(__file__).resolve().parents[2] / "examples" / "protocol.example.yaml"
    out = tmp_path / "out"
    argv = ["search", "--protocol", str(example), "--out", str(out)]
    code = run_cli(monkeypatch, *argv, "--source", "gscholar_pop")
    printed = capsys.readouterr().out
    assert code == 0
    assert (
        "gscholar_pop     q1           17 of 18  "
        "(1 row outside the protocol's years 2015-2025 left out)" in printed
    )
    [run_dir] = (out / "runs").iterdir()
    first = json.loads((run_dir / "run.json").read_text())["queries"][0]
    assert first["records"] == 17 and first["requests"][0]["outside_years"] == 1
    assert first["note"] == "1 row outside the protocol's years 2015-2025 left out"
    kept = read_jsonl(run_dir / "gscholar_pop" / "q1" / "records.jsonl")
    assert all(2015 <= r["year"] <= 2025 for r in kept)


def test_cli_requires_out(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """There is no default output directory inside the repository."""
    protocol_path = write_protocol(tmp_path)
    assert run_cli(monkeypatch, "search", "--protocol", str(protocol_path)) == 2


# --- progress (#65) -----------------------------------------------------------


def test_progress_reports_each_query_as_it_starts_and_ends(tmp_path: Path) -> None:
    """The callback gets the run folder, then start, pages and end per query."""
    events: List[ProgressEvent] = []
    connectors = {
        "openalex": FakeConnector("openalex"),
        "arxiv": FakeConnector("arxiv", SearchError("HTTP 503")),
    }
    result = run(tmp_path, connectors, progress=events.append)
    assert events[0].kind == "run_started"
    assert events[0].data["run_dir"] == str(result.run_dir)
    assert events[0].data["total"] == 4
    first = [e for e in events if e.data.get("number") == 1]
    assert [e.kind for e in first] == [
        "query_started",
        "query_page",
        "query_page",
        "query_finished",
    ]
    assert first[0].message == "[1/4] openalex q1 ..."
    assert first[1].detail and first[1].data["page"] == 1
    assert first[1].data["total_available"] == 40
    assert first[-1].message == "[1/4] openalex q1 ... 3 records (2 pages)"
    assert first[-1].data["records"] == 3 and first[-1].data["status"] == "ok"
    failed = [e for e in events if e.kind == "query_finished"][1]
    assert failed.data["source"] == "arxiv" and failed.data["status"] == "error"
    assert failed.message == (
        "[2/4] arxiv q1 ... 2 records (1 page)  [error] SearchError: HTTP 503"
    )


class RetryingConnector(FakeConnector):
    """A connector whose HTTP client meets one HTTP 429 per query."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.client = PoliteClient(min_interval=0)

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        assert self.client.on_retry is not None
        self.client.on_retry("HTTP 429", 7.0)
        return super().search(query, context)


def test_progress_reports_retries(tmp_path: Path) -> None:
    """A retry of the connector's HTTP client is an event naming the source."""
    events: List[ProgressEvent] = []
    connectors = {"openalex": RetryingConnector("openalex")}
    run(tmp_path, connectors, sources=["openalex"], progress=events.append)
    retries = [e for e in events if e.kind == "retry"]
    assert len(retries) == 2
    assert retries[0].message == "  openalex: HTTP 429, retrying in 7 s"
    assert retries[0].data == {"source": "openalex", "problem": "HTTP 429", "wait": 7.0}


def test_the_retry_hook_lasts_only_for_the_run(tmp_path: Path) -> None:
    """A connector used again later gets back the hook it had, also on Ctrl-C."""
    connector = RetryingConnector("openalex")
    connector.client.on_retry = earlier = lambda problem, wait: None
    connectors = {"openalex": connector}
    run(tmp_path, connectors, sources=["openalex"], progress=lambda event: None)
    assert connector.client.on_retry is earlier

    def interrupt(event: ProgressEvent) -> None:
        if event.kind == "retry":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, connectors, sources=["openalex"], progress=interrupt)
    assert connector.client.on_retry is earlier


def test_an_interrupt_while_writing_run_json_leaves_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run.json is written whole or not at all, so dedupe can skip the run."""

    def interrupted(*args: Any, **kwargs: Any) -> None:
        args[1].write('{"run_id": ')
        raise KeyboardInterrupt

    monkeypatch.setattr("papervisor.search.runner.json.dump", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, {"openalex": FakeConnector("openalex")}, sources=["openalex"])
    (run_dir,) = (tmp_path / "out" / "runs").iterdir()
    assert not list(run_dir.glob("run.json*"))


def search_argv(tmp_path: Path) -> List[str]:
    """The arguments of a search of the test protocol into tmp_path/out."""
    protocol_path = write_protocol(tmp_path)
    return ["search", "--protocol", str(protocol_path), "--out", str(tmp_path / "out")]


def test_cli_progress_goes_to_stderr_and_quiet_silences_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """Progress lines are on stderr; stdout is the same with --quiet."""
    connectors = {s: FakeConnector(s) for s in ("openalex", "arxiv")}
    monkeypatch.setattr("papervisor.search.default_connector", lambda s: connectors[s])
    argv = search_argv(tmp_path)
    assert run_cli(monkeypatch, *argv) == 0
    loud = capsys.readouterr()
    assert "[1/4] openalex q1 ...\n" in loud.err
    assert "[4/4] arxiv q2 ... 3 records (2 pages)" in loud.err
    assert "page 1" not in loud.err
    assert "[1/4]" not in loud.out
    assert run_cli(monkeypatch, *argv, "--quiet") == 0
    quiet = capsys.readouterr()
    assert quiet.err == ""
    assert quiet.out.splitlines()[:4] == loud.out.splitlines()[:4]


class InterruptedConnector(FakeConnector):
    """A connector the person stops with Ctrl-C during the first query."""

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        raise KeyboardInterrupt


def test_cli_interrupted_search_names_the_folder_it_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """Ctrl-C exits 130 and says the run folder has no run.json, even quiet."""
    connectors = {s: InterruptedConnector(s) for s in ("openalex", "arxiv")}
    monkeypatch.setattr("papervisor.search.default_connector", lambda s: connectors[s])
    assert run_cli(monkeypatch, *search_argv(tmp_path), "--quiet") == 130
    (run_dir,) = (tmp_path / "out" / "runs").iterdir()
    assert not (run_dir / "run.json").exists()
    err = capsys.readouterr().err
    assert f"The run folder {run_dir} is incomplete" in err
    assert "'papervisor dedupe' will skip it" in err
