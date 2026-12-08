"""Tests for the download management flow (routes, worker, stats, CLI boundary)."""

import io
import json
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

import pandas as pd
import pytest
from flask.testing import FlaskClient

from papervisor.pdf_downloader import PDFDownloader
from papervisor.web.models.download_models import DownloadStatus, PaperDownloadResult
from papervisor.web.services import download_service as ds
from papervisor.web.services.download_progress_service import DOWNLOAD_PROGRESS
from papervisor.web_server import create_app

PROJECT = "dl_project"
PDF_BYTES = b"%PDF-1.4 test"

INDEX_YAML = f"""projects:
  - project_id: {PROJECT}
    title: Download Project
    description: Test
    created_date: '2025-01-01'
    status: active
    lead_researcher: Test
    project_path: literature_reviews/{PROJECT}
    search_queries_file: ''
    results_directory: ''
    analysis_directory: ''
    total_queries: 0
    tags: []
"""


class FakeResponse:
    """Minimal stand-in for ``requests.Response``."""

    def __init__(self, status_code: int, content: bytes, content_type: str) -> None:
        """Store the response fields."""
        self.status_code = status_code
        self.content = content
        self.headers = {"content-type": content_type}

    def json(self) -> Dict[str, Any]:
        """Return an empty JSON body (OA API lookups find nothing)."""
        return {}


def pdf_response() -> FakeResponse:
    """Return a successful PDF response."""
    return FakeResponse(200, PDF_BYTES, "application/pdf")


def html_response() -> FakeResponse:
    """Return an HTML landing-page response."""
    return FakeResponse(200, b"<html></html>", "text/html")


class FakeRequests:
    """Record requested URLs and answer with PDFs for URLs ending in .pdf."""

    def __init__(self, hook: Optional[Callable[[str], None]] = None) -> None:
        """Create the fake; ``hook`` runs before each response."""
        self.urls: List[str] = []
        self.hook = hook

    def get(self, url: str, timeout: float = 0, **_: Any) -> FakeResponse:
        """Answer one GET request."""
        self.urls.append(url)
        if self.hook is not None:
            self.hook(url)
        if url.endswith(".pdf"):
            return pdf_response()
        if "api." in url:
            return FakeResponse(404, b"", "application/json")
        return html_response()


def paper_row(paper_id: int, **fields: Any) -> Dict[str, Any]:
    """Return a consolidated-CSV row with sensible defaults."""
    row: Dict[str, Any] = {
        "paper_id": paper_id,
        "title": f"Paper {paper_id}",
        "authors": "A Author",
        "year": 2020,
        "source_queries": "q1",
        "FullTextURL": f"https://example.org/{paper_id}.pdf",
        "article_url": "",
        "is_duplicate": False,
        "is_reference": False,
        "will_progress": True,
        "auto_download_status": "",
        "auto_download_message": "",
        "available_url": "",
        "manual_dw_file_url": "",
    }
    row.update(fields)
    return row


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Create an isolated data directory with one project."""
    root = tmp_path / "data"
    (root / "literature_reviews" / PROJECT / "pdfs").mkdir(parents=True)
    (root / "projects_index.yaml").write_text(INDEX_YAML)
    return root


@pytest.fixture
def project_path(data_dir: Path) -> Path:
    """Return the project directory."""
    return data_dir / "literature_reviews" / PROJECT


@pytest.fixture
def csv_path(project_path: Path) -> Path:
    """Return the consolidated CSV path."""
    return project_path / "pdfs" / "consolidated_papers.csv"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Skip the polite delay and reset shared progress between tests."""
    monkeypatch.setattr(ds, "time", types.SimpleNamespace(sleep=lambda _s: None))
    DOWNLOAD_PROGRESS.clear()
    yield
    DOWNLOAD_PROGRESS.clear()


@pytest.fixture
def fake_requests(monkeypatch: pytest.MonkeyPatch) -> FakeRequests:
    """Replace network access with :class:`FakeRequests`."""
    fake = FakeRequests()
    monkeypatch.setattr(ds.requests, "get", fake.get)
    return fake


@pytest.fixture
def client(data_dir: Path) -> Iterator[FlaskClient]:
    """Flask test client bound to the isolated data directory."""
    app = create_app(project_id=PROJECT, data_dir=str(data_dir))
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


def write_csv(csv_path: Path, rows: List[Dict[str, Any]]) -> None:
    """Write the consolidated CSV."""
    pd.DataFrame(rows).to_csv(csv_path, index=False)


def read_csv(csv_path: Path) -> pd.DataFrame:
    """Read the consolidated CSV indexed by paper_id."""
    return pd.read_csv(csv_path, keep_default_na=False).set_index("paper_id")


def wait_idle(timeout: float = 5.0) -> Dict[str, Any]:
    """Wait for the project's background job to finish and return its progress."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        progress = DOWNLOAD_PROGRESS.snapshot(PROJECT)
        if progress is not None and not progress["is_running"]:
            return progress
        time.sleep(0.01)
    raise AssertionError("background download did not finish")


# ----------------------------------------------------------------------
# Duplicate-review selection (will_progress helper)
# ----------------------------------------------------------------------
def test_progressing_mask_parses_csv_strings() -> None:
    """'True'/'False'/'' and bools parse; all-empty means every row progresses."""
    df = pd.DataFrame({"will_progress": [True, "True", "False", "", None, "true"]})
    assert ds.progressing_mask(df).tolist() == [True, True, False, False, False, True]
    empty = pd.DataFrame({"will_progress": ["", None]})
    assert ds.progressing_mask(empty).tolist() == [True, True]
    assert ds.progressing_mask(pd.DataFrame({"x": [1, 2]})).tolist() == [True, True]


def test_page_lists_unique_and_reference_papers(
    client: FlaskClient, csv_path: Path
) -> None:
    """Unique (non-reference) papers are listed; deselected duplicates are not."""
    write_csv(
        csv_path,
        [
            paper_row(1, title="Unique paper", is_reference=False),
            paper_row(2, title="Reference paper", is_reference=True),
            paper_row(3, title="Dropped duplicate", will_progress=False),
        ],
    )
    page = client.get(f"/project/{PROJECT}/downloads").get_data(as_text=True)
    assert "Unique paper" in page
    assert "Reference paper" in page
    assert "Dropped duplicate" not in page


def test_page_renders_polling_script(client: FlaskClient, csv_path: Path) -> None:
    """The page JS is in the block base.html renders (extra_scripts)."""
    write_csv(csv_path, [paper_row(1)])
    page = client.get(f"/project/{PROJECT}/downloads").get_data(as_text=True)
    assert "function updateDownloadStatus" in page


# ----------------------------------------------------------------------
# Status polling JSON
# ----------------------------------------------------------------------
def test_status_json_has_message_and_manual_fields(
    client: FlaskClient, csv_path: Path
) -> None:
    """Polling returns the fields the page JS reads; empty cells are not 'nan'."""
    write_csv(
        csv_path,
        [
            paper_row(
                1, auto_download_status="Failed", auto_download_message="HTTP 404"
            ),
            paper_row(2, manual_dw_file_url="2_manual.pdf"),
        ],
    )
    response = client.get(f"/project/{PROJECT}/download_status")
    assert response.status_code == 200
    papers = {p["paper_id"]: p for p in response.get_json()["papers"]}
    assert papers["1"]["auto_download_message"] == "HTTP 404"
    assert papers["1"]["manual_dw_file_url"] == ""
    assert papers["2"]["manual_dw_file_url"] == "2_manual.pdf"


def test_empty_manual_cell_is_not_manual_download(
    client: FlaskClient, csv_path: Path
) -> None:
    """NaN manual_dw_file_url cells must not render as 'Manual Downloaded'."""
    write_csv(csv_path, [paper_row(1)])  # manual_dw_file_url column all empty
    page = client.get(f"/project/{PROJECT}/downloads").get_data(as_text=True)
    table = page.split("<tbody>")[1].split("</tbody>")[0]
    assert "Not Requested" in table
    assert "Manual Downloaded" not in table


# ----------------------------------------------------------------------
# Background workers
# ----------------------------------------------------------------------
def test_download_all_keeps_manual_and_skips_dropped_duplicates(
    client: FlaskClient, csv_path: Path, project_path: Path, fake_requests: FakeRequests
) -> None:
    """Files are named by paper_id, manual links survive, deselected rows are left alone."""
    write_csv(
        csv_path,
        [
            paper_row(10, manual_dw_file_url="10_manual.pdf"),
            paper_row(11, will_progress=False, auto_download_status="Failed"),
        ],
    )
    client.post(f"/project/{PROJECT}/download_all_pdfs")
    progress = wait_idle()

    assert progress["completed"] == 1 and progress["success"] == 1
    assert (project_path / "pdfs" / "automatic" / "10_consolidated.pdf").exists()
    assert fake_requests.urls == ["https://example.org/10.pdf"]
    df = read_csv(csv_path)
    assert df.loc[10, "auto_download_status"] == "Downloaded"
    assert df.loc[10, "manual_dw_file_url"] == "10_manual.pdf"
    assert df.loc[11, "auto_download_status"] == "Failed"
    status = client.get(f"/project/{PROJECT}/download_status").get_json()
    assert status["papers"][0]["downloaded_file"] == "10_consolidated.pdf"


def test_retry_failed_updates_only_failed_rows_in_full_csv(
    client: FlaskClient, csv_path: Path, fake_requests: FakeRequests
) -> None:
    """Retry skips 'Downloaded' rows and keeps every row of the canonical CSV."""
    write_csv(
        csv_path,
        [
            paper_row(1, auto_download_status="Downloaded", available_url="x.pdf"),
            paper_row(2, auto_download_status="Failed", manual_dw_file_url="2_m.pdf"),
            paper_row(3),
            paper_row(4, will_progress=False),
        ],
    )
    client.post(f"/project/{PROJECT}/download_failed_pdfs")
    wait_idle()

    assert sorted(fake_requests.urls) == [
        "https://example.org/2.pdf",
        "https://example.org/3.pdf",
    ]
    df = read_csv(csv_path)
    assert sorted(df.index) == [1, 2, 3, 4]
    assert df.loc[1, "available_url"] == "x.pdf"
    assert df.loc[2, "auto_download_status"] == "Downloaded"
    assert df.loc[2, "manual_dw_file_url"] == "2_m.pdf"


def test_retry_failed_downloads_endpoint_runs_retry(
    client: FlaskClient, csv_path: Path, fake_requests: FakeRequests
) -> None:
    """The legacy retry endpoint really retries failed papers."""
    write_csv(csv_path, [paper_row(1, auto_download_status="Failed")])
    client.post(f"/project/{PROJECT}/retry_failed_downloads")
    assert wait_idle()["success"] == 1
    assert read_csv(csv_path).loc[1, "auto_download_status"] == "Downloaded"


def test_download_all_missing_skips_papers_with_local_pdf(
    client: FlaskClient, csv_path: Path, project_path: Path, fake_requests: FakeRequests
) -> None:
    """Only papers without an automatic or manual PDF are downloaded."""
    write_csv(csv_path, [paper_row(1), paper_row(2), paper_row(3)])
    for folder, name in (
        ("automatic", "1_consolidated.pdf"),
        ("manual", "2_manual.pdf"),
    ):
        (project_path / "pdfs" / folder).mkdir(parents=True, exist_ok=True)
        (project_path / "pdfs" / folder / name).write_bytes(PDF_BYTES)
    client.post(f"/project/{PROJECT}/download_all_missing")
    wait_idle()
    assert fake_requests.urls == ["https://example.org/3.pdf"]


def _blocking_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FakeRequests, threading.Event, threading.Event]:
    """Install fake requests that block on the first download until released."""
    entered, release = threading.Event(), threading.Event()

    def hook(_url: str) -> None:
        """Signal entry, then block until the test releases the download."""
        entered.set()
        assert release.wait(5)

    fake = FakeRequests(hook)
    monkeypatch.setattr(ds.requests, "get", fake.get)
    return fake, entered, release


def test_progress_and_cancel_stop_the_worker(
    client: FlaskClient, csv_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Progress is reported while running and cancel stops before the next paper."""
    write_csv(csv_path, [paper_row(1), paper_row(2), paper_row(3)])
    fake, entered, release = _blocking_requests(monkeypatch)
    client.post(f"/project/{PROJECT}/download_all_pdfs")
    assert entered.wait(5)

    running = client.get(f"/project/{PROJECT}/api/download_progress").get_json()
    assert running["is_running"] is True and running["total_papers"] == 3
    client.post(f"/project/{PROJECT}/cancel_download")
    cancelled = client.get(f"/project/{PROJECT}/api/download_progress").get_json()
    assert cancelled["cancel_requested"] is True
    release.set()
    progress = wait_idle()

    assert progress["completed"] == 1
    assert len(fake.urls) == 1
    df = read_csv(csv_path)
    assert list(df["auto_download_status"]) == ["Downloaded", "Pending", "Pending"]


def test_second_start_is_refused_while_running(
    client: FlaskClient,
    data_dir: Path,
    csv_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second download request does not reset rows of the running job."""
    write_csv(csv_path, [paper_row(1), paper_row(2)])
    _fake, entered, release = _blocking_requests(monkeypatch)
    client.post(f"/project/{PROJECT}/download_all_pdfs")
    assert entered.wait(5)
    from papervisor import Papervisor

    service = ds.DownloadService(Papervisor(str(data_dir)), str(data_dir))
    result = service.start_background_download(PROJECT, "all")
    release.set()
    wait_idle()
    assert "error" in result


def test_worker_does_not_clobber_concurrent_manual_upload(
    client: FlaskClient, csv_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manual upload made while the worker runs survives the worker's writes."""
    write_csv(csv_path, [paper_row(1), paper_row(2)])
    _fake, entered, release = _blocking_requests(monkeypatch)
    client.post(f"/project/{PROJECT}/download_all_pdfs")
    assert entered.wait(5)

    client.post(
        f"/project/{PROJECT}/manual_upload/2",
        data={"manual_upload_pdf_2": (io.BytesIO(PDF_BYTES), "p.pdf")},
        content_type="multipart/form-data",
    )
    release.set()
    wait_idle()
    df = read_csv(csv_path)
    assert df.loc[2, "manual_dw_file_url"] == "2_manual.pdf"
    assert list(df["auto_download_status"]) == ["Downloaded", "Downloaded"]


# ----------------------------------------------------------------------
# Single-paper download logic
# ----------------------------------------------------------------------
def test_landing_page_url_falls_back_to_resolved_pdf(
    tmp_path: Path, fake_requests: FakeRequests
) -> None:
    """An HTML article_url does not stop resolution via publisher heuristics."""
    service = ds.DownloadService(None, str(tmp_path), delay=0)
    paper = {"paper_id": 5, "article_url": "https://link.springer.com/article/10.1/x"}
    result = service._download_paper_pdf(paper, tmp_path, "consolidated")
    assert result["status"] == "success"
    assert result["url"] == "https://link.springer.com/content/pdf/10.1/x.pdf"
    assert fake_requests.urls[0] == paper["article_url"]
    assert (tmp_path / "5_consolidated.pdf").read_bytes() == PDF_BYTES


def test_paper_id_wins_over_row_index(
    tmp_path: Path, fake_requests: FakeRequests
) -> None:
    """A positional row index never replaces an existing paper_id in file names."""
    service = ds.DownloadService(None, str(tmp_path), delay=0)
    paper = {"paper_id": 10.0, "FullTextURL": "https://e.org/a.pdf"}
    result = service._download_paper_pdf(paper, tmp_path, "consolidated", 0)
    assert Path(result["file_path"]).name == "10_consolidated.pdf"


def test_query_download_names_files_by_row_index(
    tmp_path: Path, fake_requests: FakeRequests
) -> None:
    """Query rows without an ID column get distinct per-row file names."""
    service = ds.DownloadService(None, str(tmp_path), delay=0)
    df = pd.DataFrame({"Title": ["a", "b"], "FullTextURL": ["https://e/a.pdf"] * 2})
    results = service.download_query_pdfs(tmp_path, "q1", df)
    names = sorted(Path(r["file_path"]).name for r in results)
    assert names == ["0_q1.pdf", "1_q1.pdf"]


def test_no_url_is_manual_required(tmp_path: Path, fake_requests: FakeRequests) -> None:
    """A paper without any URL needs a manual download."""
    service = ds.DownloadService(None, str(tmp_path), delay=0)
    result = service._download_paper_pdf({"paper_id": 1}, tmp_path, "consolidated")
    assert result["status"] == "manual_required"
    assert result["error"] == ds.NO_URL_ERROR


# ----------------------------------------------------------------------
# Public API / CLI boundary
# ----------------------------------------------------------------------
def test_pdf_downloader_returns_results_grouped_by_query(
    project_path: Path, csv_path: Path, fake_requests: FakeRequests
) -> None:
    """download_consolidated_pdfs returns PaperDownloadResult lists per source query."""
    rows = [
        paper_row(1, source_queries="q1,q2"),
        paper_row(2, source_queries="q2", FullTextURL="https://e.org/landing"),
    ]
    write_csv(csv_path, rows)
    downloader = PDFDownloader(project_path, delay_between_requests=0)
    results = downloader.download_consolidated_pdfs(PROJECT, pd.read_csv(csv_path))

    assert sorted(results) == ["q1", "q2"]
    assert all(isinstance(r, PaperDownloadResult) for r in results["q2"])
    assert [r.status for r in results["q2"]] == [
        DownloadStatus.SUCCESS,
        DownloadStatus.FAILED,
    ]
    json.dumps(results["q1"][0].to_dict())
    assert read_csv(csv_path).loc[2, "auto_download_status"] == "Failed"


def _stats_csv(csv_path: Path, project_path: Path) -> None:
    """Write a CSV covering every statistics bucket."""
    write_csv(
        csv_path,
        [
            paper_row(1, source_queries="q1", auto_download_status="Downloaded"),
            paper_row(2, source_queries="q1,q2", auto_download_status="Failed"),
            paper_row(
                3,
                source_queries="q2",
                auto_download_status="Failed",
                auto_download_message=ds.NO_URL_ERROR,
            ),
            paper_row(4, source_queries="q2", auto_download_status="Failed"),
            paper_row(5, source_queries="q2"),
            paper_row(6, source_queries="q2", will_progress=False),
        ],
    )
    (project_path / "pdfs" / "manual").mkdir(parents=True, exist_ok=True)
    (project_path / "pdfs" / "manual" / "4_manual.pdf").write_bytes(PDF_BYTES)


def test_download_statistics_from_persisted_state(
    data_dir: Path, project_path: Path, csv_path: Path
) -> None:
    """Papervisor.get_download_statistics reflects the CSV and local PDFs."""
    from papervisor import Papervisor

    _stats_csv(csv_path, project_path)
    papervisor = Papervisor(str(data_dir))
    stats = papervisor.get_download_statistics(PROJECT)

    summary = stats["summary"]
    assert summary["total_papers"] == 5
    assert summary["successful_downloads"] == 1
    assert summary["failed_downloads"] == 1
    assert summary["manual_required"] == 1
    assert summary["already_existed"] == 1
    assert summary["pending"] == 1
    assert stats["by_query"]["q1"]["total_papers"] == 2
    assert papervisor.get_download_statistics(PROJECT, "q2")["total_papers"] == 4


def test_cli_status_and_download_print_real_numbers(
    data_dir: Path,
    project_path: Path,
    csv_path: Path,
    fake_requests: FakeRequests,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`pdf status` and `pdf download` print summaries instead of failing."""
    from papervisor import cli
    from papervisor.core import Papervisor

    _stats_csv(csv_path, project_path)
    argv = ["papervisor", "pdf", "status", PROJECT, "--data-dir", str(data_dir)]
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    out = capsys.readouterr().out
    assert "Total papers: 5" in out and "Successfully downloaded: 1" in out

    monkeypatch.setattr(Papervisor, "consolidate_project_csvs", lambda _s, _p: csv_path)
    argv = ["papervisor", "pdf", "download", PROJECT, "--data-dir", str(data_dir)]
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    out = capsys.readouterr().out
    assert "q1: 2 downloaded" in out
    assert "Successfully downloaded: " in out
