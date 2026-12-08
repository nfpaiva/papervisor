"""Tests for manual PDF upload, URL submission, PDF serving and single-paper
extraction responses (review fixes for PR #36)."""

import io
from pathlib import Path
from typing import Any, Iterator, List, Optional
from unittest.mock import MagicMock

import pandas as pd
import pytest
from flask.testing import FlaskClient

from papervisor.web.services import url_submission_service
from papervisor.web_server import create_app

PROJECT_ID = "test_project"
# Deliberately not literature_reviews/<project_id>: uploads must follow it.
PROJECT_PATH = "reviews/custom_location"
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Build a minimal data dir with one project and three papers."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "projects_index.yaml").write_text(
        "projects:\n"
        f"  - project_id: {PROJECT_ID}\n"
        "    title: Test Project\n"
        "    description: Test\n"
        "    created_date: '2025-01-01'\n"
        "    status: active\n"
        "    lead_researcher: Test\n"
        f"    project_path: {PROJECT_PATH}\n"
        "    search_queries_file: ''\n"
        "    results_directory: ''\n"
        "    analysis_directory: ''\n"
        "    total_queries: 0\n"
        "    tags: []\n"
    )
    pdfs_dir = data_dir / PROJECT_PATH / "pdfs"
    (pdfs_dir / "automatic").mkdir(parents=True)
    pd.DataFrame(
        {
            "paper_id": [0, 1, 2],
            "title": ["Alpha", "Beta", "Gamma"],
            "year": [2020, 2021, 2022],
        }
    ).to_csv(pdfs_dir / "consolidated_papers.csv", index=False)
    (data_dir / PROJECT_PATH / "extraction_status.json").write_text("{}")
    return data_dir


@pytest.fixture
def client(data_dir: Path) -> Iterator[FlaskClient]:
    """Flask test client for the app over ``data_dir``."""
    app = create_app(project_id=PROJECT_ID, data_dir=str(data_dir))
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


def _pdfs_dir(data_dir: Path) -> Path:
    return data_dir / PROJECT_PATH / "pdfs"


def _manual_column(data_dir: Path) -> List[Any]:
    df = pd.read_csv(_pdfs_dir(data_dir) / "consolidated_papers.csv")
    if "manual_dw_file_url" not in df.columns:
        return [None] * len(df)
    return [None if pd.isna(v) else v for v in df["manual_dw_file_url"]]


def _flashes(client: FlaskClient) -> List[Any]:
    with client.session_transaction() as session:
        return list(session.get("_flashes", []))


def _all_files(root: Path) -> List[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


def _upload(
    client: FlaskClient,
    paper_id: str = "1",
    filename: str = "paper.pdf",
    content: bytes = PDF_BYTES,
    url: Optional[str] = None,
) -> Any:
    return client.post(
        url or f"/project/{PROJECT_ID}/upload_pdf",
        data={"paper_id": paper_id, "pdf_file": (io.BytesIO(content), filename)},
        content_type="multipart/form-data",
    )


# --- upload -----------------------------------------------------------------


def test_upload_stores_pdf_for_paper_and_records_it(
    client: FlaskClient, data_dir: Path
) -> None:
    response = _upload(client)
    assert response.status_code == 302
    stored = _pdfs_dir(data_dir) / "manual" / "1_manual.pdf"
    assert stored.read_bytes() == PDF_BYTES
    assert _manual_column(data_dir) == [None, "1_manual.pdf", None]
    assert _flashes(client)[-1][0] == "success"
    # Nothing was written under the default literature_reviews location.
    assert not (data_dir / "literature_reviews").exists()


@pytest.mark.parametrize(
    "filename",
    ["../../../evil.pdf", "../consolidated_papers.pdf", "/ABSOLUTE/evil.pdf"],
)
def test_upload_ignores_client_filename_path(
    client: FlaskClient, data_dir: Path, tmp_path: Path, filename: str
) -> None:
    if filename.startswith("/ABSOLUTE"):
        filename = str(tmp_path / "evil.pdf")
    before = set(_all_files(tmp_path))
    _upload(client, filename=filename)
    created = set(_all_files(tmp_path)) - before
    assert created == {_pdfs_dir(data_dir) / "manual" / "1_manual.pdf"}


@pytest.mark.parametrize("paper_id", ["../x", "../../evil", "/etc/passwd", "99"])
def test_upload_rejects_unknown_or_unsafe_paper_id(
    client: FlaskClient, data_dir: Path, paper_id: str
) -> None:
    before = _all_files(data_dir)
    _upload(client, paper_id=paper_id)
    assert _all_files(data_dir) == before
    assert _flashes(client)[-1][0] == "error"


@pytest.mark.parametrize(
    "filename,content",
    [("paper.pdf", b"<html>not a pdf</html>"), ("paper.txt", PDF_BYTES)],
)
def test_upload_rejects_non_pdf(
    client: FlaskClient, data_dir: Path, filename: str, content: bytes
) -> None:
    _upload(client, filename=filename, content=content)
    assert not (_pdfs_dir(data_dir) / "manual").exists()
    assert _manual_column(data_dir) == [None, None, None]
    assert _flashes(client)[-1][0] == "error"


def test_upload_unknown_project(client: FlaskClient, data_dir: Path) -> None:
    before = _all_files(data_dir)
    _upload(client, url="/project/nope/upload_pdf")
    assert _all_files(data_dir) == before
    assert "not found" in _flashes(client)[-1][1]


def test_legacy_upload_route_processes_post(
    client: FlaskClient, data_dir: Path
) -> None:
    response = _upload(client, paper_id="2", url=f"/upload_pdf?project_id={PROJECT_ID}")
    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/project/{PROJECT_ID}/downloads")
    assert (_pdfs_dir(data_dir) / "manual" / "2_manual.pdf").exists()
    assert _manual_column(data_dir) == [None, None, "2_manual.pdf"]


# --- URL submission ---------------------------------------------------------


def _fake_get(monkeypatch: pytest.MonkeyPatch, status: int, body: bytes) -> MagicMock:
    response = MagicMock()
    response.status_code = status
    response.iter_content.return_value = [body]
    response.__enter__.return_value = response
    get = MagicMock(return_value=response)
    monkeypatch.setattr(url_submission_service.requests, "get", get)
    return get


def test_submit_url_downloads_and_records(
    client: FlaskClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    get = _fake_get(monkeypatch, 200, PDF_BYTES)
    response = client.post(
        f"/project/{PROJECT_ID}/submit_url",
        data={"paper_id": "0", "url": "https://example.org/a.pdf"},
    )
    assert response.status_code == 302
    assert get.call_args.args[0] == "https://example.org/a.pdf"
    assert (_pdfs_dir(data_dir) / "manual" / "0_manual.pdf").read_bytes() == PDF_BYTES
    assert _manual_column(data_dir) == ["0_manual.pdf", None, None]
    assert _flashes(client)[-1][0] == "success"


@pytest.mark.parametrize(
    "status,body", [(200, b"<html>paywall</html>"), (404, b"%PDF-1.4")]
)
def test_submit_url_reports_failed_download(
    client: FlaskClient,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: bytes,
) -> None:
    _fake_get(monkeypatch, status, body)
    client.post(
        f"/project/{PROJECT_ID}/submit_url",
        data={"paper_id": "0", "url": "https://example.org/a.pdf"},
    )
    assert not (_pdfs_dir(data_dir) / "manual" / "0_manual.pdf").exists()
    assert _manual_column(data_dir) == [None, None, None]
    assert _flashes(client)[-1][0] == "error"


@pytest.mark.parametrize(
    "form",
    [
        {"url": "https://example.org/a.pdf"},
        {"paper_id": "0", "url": "file:///etc/passwd"},
        {"paper_id": "../x", "url": "https://example.org/a.pdf"},
    ],
)
def test_submit_url_rejects_bad_input_without_fetching(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, form: dict
) -> None:
    get = _fake_get(monkeypatch, 200, PDF_BYTES)
    client.post(f"/project/{PROJECT_ID}/submit_url", data=form)
    get.assert_not_called()
    assert _flashes(client)[-1][0] == "error"


# --- serving ----------------------------------------------------------------


def test_serve_pdf_from_allowed_sources(client: FlaskClient, data_dir: Path) -> None:
    (_pdfs_dir(data_dir) / "automatic" / "0_auto.pdf").write_bytes(PDF_BYTES)
    response = client.get(f"/project/{PROJECT_ID}/pdfs/automatic/0_auto.pdf")
    assert response.status_code == 200
    assert response.data == PDF_BYTES
    response.close()
    legacy = client.get(f"/pdfs/automatic/0_auto.pdf?project_id={PROJECT_ID}")
    assert legacy.status_code == 200
    legacy.close()


@pytest.mark.parametrize(
    "path",
    [
        f"/project/{PROJECT_ID}/pdfs/%2E%2E/extraction_status.json",
        f"/project/{PROJECT_ID}/pdfs/../extraction_status.json",
        f"/pdfs/%2E%2E/extraction_status.json?project_id={PROJECT_ID}",
        f"/project/{PROJECT_ID}/pdfs/extracted_texts/x.txt",
        f"/project/{PROJECT_ID}/pdfs/automatic/%2E%2E",
    ],
)
def test_serve_pdf_rejects_other_directories(client: FlaskClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 404
    assert b"{}" != response.data


# --- single paper extraction ------------------------------------------------


def test_extract_single_paper_failure_is_reported(
    client: FlaskClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import PyPDF2

    def broken_reader(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("corrupt pdf")

    monkeypatch.setattr(PyPDF2, "PdfReader", broken_reader)
    manual_dir = _pdfs_dir(data_dir) / "manual"
    manual_dir.mkdir()
    (manual_dir / "1_manual.pdf").write_bytes(PDF_BYTES)
    response = client.post(f"/extract_single_paper?paper_id=1&project_id={PROJECT_ID}")
    assert response.status_code == 500
    payload = response.get_json()
    assert payload["status"] == "error"
    assert "corrupt pdf" in payload["message"]


def test_extract_single_paper_success_writes_final_status(
    client: FlaskClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful single extraction records 'success' and a JSON file."""
    import json

    import PyPDF2

    class Page:
        def extract_text(self) -> str:
            return "Some extracted text"

    class Reader:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.pages = [Page()]

    monkeypatch.setattr(PyPDF2, "PdfReader", Reader)
    manual_dir = _pdfs_dir(data_dir) / "manual"
    manual_dir.mkdir()
    (manual_dir / "1_manual.pdf").write_bytes(PDF_BYTES)
    response = client.post(f"/extract_single_paper?paper_id=1&project_id={PROJECT_ID}")
    assert response.status_code == 200
    assert response.get_json()["result"]["status"] == "success"
    project_dir = _pdfs_dir(data_dir).parent
    status = json.loads((project_dir / "extraction_status.json").read_text())
    assert status["1"]["status"] == "success"
    assert (_pdfs_dir(data_dir) / "extracted_texts" / status["1"]["json_file"]).exists()


def test_extract_single_paper_missing_pdf_is_final(
    client: FlaskClient, data_dir: Path
) -> None:
    """A paper without a PDF ends 'failed', never stuck in progress."""
    import json

    response = client.post(f"/extract_single_paper?paper_id=1&project_id={PROJECT_ID}")
    assert response.status_code == 400
    project_dir = _pdfs_dir(data_dir).parent
    status = json.loads((project_dir / "extraction_status.json").read_text())
    assert status["1"]["status"] == "failed"
