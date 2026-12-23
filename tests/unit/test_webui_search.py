"""The search page of the web UI (#62): the table, the job, the filters."""

import json
import re
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
from flask.testing import FlaskClient

from papervisor.protocol.model import Seed
from papervisor.protocol.queries import SourceQuery
from papervisor.search import Page, SearchContext
from papervisor.seedcheck.lookup import Found as LookedUp
from papervisor.webui import ReviewStore, create_app
from papervisor.webui.jobs import JOB_JSON, JobRunner, JobRunning
from papervisor.webui.search_routes import keys_set
from papervisor.webui.start import DEFAULT_SOURCES

from .test_search_status import TITLES, FakeSource, paper, search, write_protocol


class NoLookup:
    """A seed lookup that finds nothing, without the network."""

    def openalex(self, seed: Seed) -> LookedUp:
        return LookedUp(indexed=False)

    def arxiv(self, seed: Seed) -> LookedUp:
        return LookedUp(indexed=False)

    def semantic_scholar(self, seed: Seed) -> LookedUp:
        return LookedUp(indexed=False)


class Review:
    """A review folder, its app and its job runner over fake sources."""

    def __init__(
        self,
        tmp_path: Path,
        failing: Tuple[str, ...] = (),
        background: bool = False,
        **protocol: Any,
    ) -> None:
        self.out = tmp_path / "out"
        self.path = write_protocol(tmp_path, **protocol)
        self.sources: Dict[str, Any] = {
            s: FakeSource(s, TITLES, "HTTP 503" if s in failing else None)
            for s in ("openalex", "arxiv")
        }
        store = ReviewStore(self.path, self.out, "ada")
        self.jobs = JobRunner(
            store,
            connector_for=lambda source: self.sources[source],
            lookup_for=lambda env: NoLookup(),
            background=background,
        )
        app = create_app(store, jobs=self.jobs)
        app.config["TESTING"] = True
        self.client: FlaskClient = app.test_client()

    def page(self, url: str = "/search", **query: Any) -> str:
        """The HTML of a page."""
        response = self.client.get(url, query_string=query)
        assert response.status_code == 200, response.get_data(True)
        return response.get_data(True)

    def post(self, url: str, **data: Any) -> Any:
        """Post a form of the search page, with its token."""
        found = re.search(r'name="csrf_token" value="([0-9a-f]+)"', self.page())
        assert found
        return self.client.post(url, data={"csrf_token": found.group(1), **data})

    def titles(self, **query: Any) -> List[str]:
        """The numbers of the papers the records list shows."""
        html = self.page("/records", **query)
        return sorted(re.findall(r">Paper number (\d) on", html))


SEEDS = [{"title": paper(1), "year": 2020}, {"title": "A paper no search finds at all"}]


def test_a_run_from_the_page_searches_merges_and_checks_the_seeds(
    tmp_path: Path,
) -> None:
    """One button: the three steps, each with its result, and the table after."""
    review = Review(tmp_path, seeds=SEEDS)
    html = review.page()
    assert "No search has been run yet" in html and "No seed check yet" in html
    response = review.post("/search/run", source=["openalex", "arxiv"])
    assert response.status_code == 302
    job = review.jobs.job
    assert job is not None and job.state == "done"
    assert [(s.name, s.state) for s in job.steps] == [
        ("search", "done"),
        ("merge", "done"),
        ("seed_check", "done"),
    ]
    assert job.step("search").text == "6 records from 4 searches"
    assert job.step("merge").text.startswith("corpus 0 → 4 records (4 new")
    assert job.step("seed_check").text == "found 1 of 2 known papers"
    assert job.lines[("openalex", "q2")].text == "done (3 records)"
    saved = json.loads((Path(job.run_dir) / JOB_JSON).read_text("utf-8"))
    assert saved["state"] == "done" and saved["run_id"] == job.run_id
    html = review.page()
    assert "Last run from this page" in html and "found 1 of 2 known papers" in html
    assert (
        f'<a href="/records?found_query=q2&amp;found_source=openalex&amp;'
        f'found_run={job.run_id}" title="The records of run {job.run_id}">3</a>'
    ) in html
    assert '<a href="/records?found_query=q1&amp;only=1">1</a>' in html
    assert "Found by at least one search: 1 of 2" in html
    assert "Not found: A paper no search finds at all" in html
    assert (review.out / "corpus.jsonl").is_file()


def test_a_failing_source_is_shown_and_the_rest_is_merged(tmp_path: Path) -> None:
    """The job goes on; the failed searches say why, on the job and the table."""
    review = Review(tmp_path, failing=("arxiv",))
    review.post("/search/run", source=["openalex", "arxiv"])
    job = review.jobs.job
    assert job is not None and job.state == "done"
    assert job.step("search").text == "5 records from 4 searches; 2 failed"
    assert job.lines[("arxiv", "q1")].state == "failed"
    assert job.lines[("arxiv", "q1")].text == "error: SearchError: HTTP 503"
    assert job.step("merge").state == "done"
    assert job.step("seed_check").state == "skipped"  # the protocol lists no papers
    html = review.page()
    assert 'title="SearchError: HTTP 503">failed</span>' in html
    assert "error: SearchError: HTTP 503" in html


def test_when_every_search_fails_nothing_is_merged(tmp_path: Path) -> None:
    """No good search: the merge and the seed check are skipped."""
    review = Review(tmp_path, failing=("openalex", "arxiv"))
    review.post("/search/run", source=["openalex", "arxiv"])
    job = review.jobs.job
    assert job is not None
    assert [s.state for s in job.steps] == ["done", "skipped", "skipped"]
    assert job.step("merge").text == "skipped: no search ended well"
    assert not (review.out / "corpus.jsonl").exists()


def test_only_the_sources_ticked_are_searched(tmp_path: Path) -> None:
    """A choice of sources; none is an error, an unknown one too."""
    review = Review(tmp_path)
    review.post("/search/run")
    assert review.jobs.job is None
    assert "Tick at least one source" in review.page()
    review.post("/search/run", source=["scopus"])
    assert review.jobs.job is None and "not in protocol sources" in review.page()
    review.post("/search/run", source=["openalex"])
    job = review.jobs.job
    assert job is not None and sorted(job.lines) == [
        ("openalex", "q1"),
        ("openalex", "q2"),
    ]


class StoppingSource(FakeSource):
    """A source during whose first search the person presses Stop."""

    def __init__(self, review: Review) -> None:
        super().__init__("openalex", TITLES)
        self.review = review

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        assert self.review.jobs.stop()
        return super().search(query, context)


def test_a_stopped_job_leaves_a_run_that_is_not_merged(tmp_path: Path) -> None:
    """Stop ends the job after the request in flight; no run.json, no merge."""
    review = Review(tmp_path)
    review.sources["openalex"] = StoppingSource(review)
    review.post("/search/run", source=["openalex", "arxiv"])
    job = review.jobs.job
    assert job is not None and job.state == "stopped"
    assert [s.state for s in job.steps] == ["stopped", "skipped", "skipped"]
    run_dir = Path(job.run_dir)
    assert not (run_dir / "run.json").exists()
    assert json.loads((run_dir / JOB_JSON).read_text("utf-8"))["state"] == "stopped"
    assert job.lines[("arxiv", "q1")].state == "waiting"
    assert not (review.out / "corpus.jsonl").exists()
    html = review.page()
    assert "has no <code>run.json</code>" in html
    assert "no run.json: interrupted" not in html  # no run to list it under yet
    assert not review.jobs.stop()
    review.post("/search/stop")
    assert "No search is running." in review.page()
    # The next run is merged, and the stopped one is skipped.
    review.sources["openalex"] = FakeSource("openalex", TITLES)
    review.post("/search/run", source=["openalex", "arxiv"])
    assert review.jobs.job is not None and review.jobs.job.state == "done"
    assert f"Runs skipped: {run_dir.name} (no run.json: interrupted)" in review.page()


class StoppedWhileFailing(FakeSource):
    """The last source to be searched: it fails, and Stop is pressed meanwhile."""

    def __init__(self, review: Review) -> None:
        super().__init__("arxiv", TITLES, error="HTTP 503")
        self.review = review

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        if query.query_id == "q2":  # the last search of the run
            assert self.review.jobs.stop()
        return super().search(query, context)


def test_a_stop_during_a_last_request_that_fails_still_stops(tmp_path: Path) -> None:
    """A failed request ends its query without a page: the stop still holds."""
    review = Review(tmp_path)
    review.sources["arxiv"] = StoppedWhileFailing(review)
    review.post("/search/run", source=["openalex", "arxiv"])
    job = review.jobs.job
    assert job is not None and job.state == "stopped"
    assert not (Path(job.run_dir) / "run.json").exists()
    assert not (review.out / "corpus.jsonl").exists()


class StopDuringLookup(NoLookup):
    """A seed lookup during which the person tries to stop the job."""

    def __init__(self, review: Review) -> None:
        self.review, self.refused = review, False

    def openalex(self, seed: Seed) -> LookedUp:
        job = self.review.jobs.job
        assert job is not None and job.running and not job.can_stop
        self.refused = not self.review.jobs.stop()
        return super().openalex(seed)


def test_a_job_cannot_be_stopped_once_its_run_is_written(tmp_path: Path) -> None:
    """After the searches, the merge and the seed check finish: no half state."""
    review = Review(tmp_path, seeds=SEEDS)
    lookup = StopDuringLookup(review)
    review.jobs.lookup_for = lambda env: lookup
    review.post("/search/run", source=["openalex", "arxiv"])
    job = review.jobs.job
    assert lookup.refused and job is not None and job.state == "done"
    assert [s.state for s in job.steps] == ["done", "done", "done"]
    assert (Path(job.run_dir) / "run.json").is_file()


class WaitingSource(FakeSource):
    """A source that waits to be released, so the job stays running."""

    def __init__(self) -> None:
        super().__init__("openalex", TITLES)
        self.started, self.release = threading.Event(), threading.Event()

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        self.started.set()
        assert self.release.wait(timeout=10)
        return super().search(query, context)


def test_a_second_start_while_one_runs_is_refused(tmp_path: Path) -> None:
    """One job at a time; a reload shows it running, with a stop button."""
    review = Review(tmp_path, background=True)
    waiting = WaitingSource()
    review.sources["openalex"] = waiting
    try:
        review.post("/search/run", source=["openalex", "arxiv"])
        assert waiting.started.wait(timeout=10)
        first = review.jobs.job
        assert first is not None and first.running
        html = review.page()
        assert 'data-running="yes"' in html and 'action="/search/stop"' in html
        assert '<td class="state-running">running</td>' in html
        fragment = review.page("/search/job")
        assert 'data-running="yes"' in fragment and "<html" not in fragment
        review.post("/search/run", source=["openalex"])
        assert "A search is already running for this review." in review.page()
        with pytest.raises(JobRunning):
            review.jobs.start(["openalex"])
        assert review.jobs.job is first
    finally:
        waiting.release.set()
        review.jobs.wait(timeout=10)
    assert first.state == "done" and 'data-running="no"' in review.page()


def test_a_job_that_breaks_is_recorded_as_failed(tmp_path: Path) -> None:
    """An unexpected error ends the job with its message, not the server."""
    review = Review(tmp_path)

    def broken(source: str) -> Any:
        raise RuntimeError("no such connector")

    review.jobs.connector_for = broken
    review.post("/search/run", source=["openalex"])
    job = review.jobs.job
    assert job is not None and job.state == "failed"
    assert job.error == "RuntimeError: no such connector"
    assert [s.state for s in job.steps] == ["failed", "skipped", "skipped"]
    assert "RuntimeError: no such connector" in review.page()


def test_a_post_needs_the_form_token(tmp_path: Path) -> None:
    """Another site cannot start or stop a search."""
    review = Review(tmp_path)
    data = {"csrf_token": "wrong", "source": "openalex"}
    assert review.client.post("/search/run", data=data).status_code == 400
    assert review.client.post("/search/stop", data=data).status_code == 400
    assert review.jobs.job is None


def test_the_page_says_which_keys_are_set_never_their_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Set or not set, per key."""
    monkeypatch.setenv("OPENALEX_API_KEY", "s3cret-value")
    monkeypatch.delenv("SEMANTIC_SCHOLAR_API_KEY", raising=False)
    html = Review(tmp_path).page()
    assert "s3cret-value" not in html
    assert '<code>OPENALEX_API_KEY</code> <span class="include">set</span>' in html
    assert (
        '<code>SEMANTIC_SCHOLAR_API_KEY</code> <span class="borderline">not set</span>'
        in html
    )
    assert keys_set({"OPENALEX_API_KEY": " "})["OPENALEX_API_KEY"] is False


def test_the_table_marks_edited_searches_and_the_run_before(tmp_path: Path) -> None:
    """After the protocol changes, the cells say so until searched again."""
    review = Review(tmp_path)
    search(review.path, review.out)
    search(review.path, review.out, {**TITLES, ("openalex", "q1"): [paper(1)]})
    write_protocol(tmp_path, blocks={"a": ["call center"], "b": ["dispatch"]})
    html = review.page()
    assert "2 searches (a query on a source) were edited" in html
    assert html.count(">edited</span>") == 2
    assert '<span class="muted">was 2</span>' in html
    assert ">cap</span>" in html


def test_records_filter_by_query_and_source(tmp_path: Path) -> None:
    """Query, source and 'only this query' combine with the decision filter."""
    review = Review(tmp_path)
    search(review.path, review.out)
    assert review.titles() == ["1", "2", "3", "4"]
    assert review.titles(found_query="q1") == ["1", "2"]
    assert review.titles(found_query="q2") == ["2", "3", "4"]
    assert review.titles(found_query="q1", only="1") == ["1"]
    assert review.titles(found_source="arxiv") == ["1"]
    assert review.titles(found_query="q2", found_source="arxiv") == []
    assert review.titles(found_query="q2", q="number 3") == ["3"]
    assert review.titles(only="1") == ["1", "2", "3", "4"]  # 'only' needs a query
    # A cell's count is its run's: an earlier run's records are not mixed in.
    search(review.path, review.out, {**TITLES, ("openalex", "q1"): [paper(1)]})
    first, second = sorted(p.name for p in (review.out / "runs").iterdir())
    cell = {"found_query": "q1", "found_source": "openalex"}
    assert review.titles(**cell) == ["1", "2"]
    assert review.titles(**cell, found_run=second) == ["1"]
    assert review.titles(**cell, found_run=first) == ["1", "2"]
    html = review.page("/records", **cell, found_run=second)
    assert f"in run {second}" in html and f'name="found_run" value="{second}"' in html
    html = review.page("/records", found_query="q1", only="1", show="to_screen")
    assert "1 record found only by q1" in html
    assert 'href="/records?show=include&amp;found_query=q1&amp;only=1"' in html
    assert '<option value="q1" selected>q1</option>' in html
    assert ">Search</a>" in html


def test_a_search_note_shows_on_its_line() -> None:
    """Rows left out for their year are said on the page too (#87)."""
    from papervisor.webui.jobs import Line, _finish_line

    line = Line("gscholar_pop", "q1")
    note = "1 row outside the protocol's years 2015-2025 left out"
    _finish_line(line, {"status": "ok", "records": 17, "note": note})
    assert line.text == f"done (17 records; {note})"


def test_a_paid_source_is_left_unticked(tmp_path: Path) -> None:
    """Running the searches does not spend a paid plan unless it is ticked."""
    assert "gscholar_serpapi" not in DEFAULT_SOURCES
    html = Review(tmp_path, sources=["openalex", "gscholar_serpapi"]).page()
    assert 'name="source" value="openalex" checked>' in html
    assert 'value="gscholar_serpapi" > gscholar_serpapi (paid, per request)' in html
