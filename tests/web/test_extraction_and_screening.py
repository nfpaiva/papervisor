"""Text extraction and screening pages, and the extraction status contract."""

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Tuple

import pytest
from flask.testing import FlaskClient

from papervisor.web.services import text_extraction_service as tes
from papervisor.web_server import create_app

DEMO_ID = "demo_contact_center_ai"
DEMO_DIR = Path(__file__).parent.parent.parent / "data/literature_reviews" / DEMO_ID
INDEX = f"""projects:
  - project_id: {DEMO_ID}
    title: Demo
    description: Demo
    created_date: '2025-01-01'
    status: demo
    lead_researcher: Test
    project_path: literature_reviews/{DEMO_ID}
    search_queries_file: ''
    results_directory: ''
    analysis_directory: ''
    total_queries: 0
    tags: []
"""


@pytest.fixture
def demo(tmp_path: Path) -> Iterator[Tuple[FlaskClient, Path]]:
    """Yield a test client over a copy of the demo project, and its path."""
    data_dir = tmp_path / "data"
    project_path = data_dir / "literature_reviews" / DEMO_ID
    shutil.copytree(DEMO_DIR, project_path)
    (data_dir / "projects_index.yaml").write_text(INDEX)
    app = create_app(project_id=DEMO_ID, data_dir=str(data_dir))
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield client, project_path


def _status(project_path: Path) -> Dict[str, Any]:
    """Read the project's extraction status file."""
    data: Dict[str, Any] = json.loads(
        (project_path / "extraction_status.json").read_text()
    )
    return data


def _wait_until_final(project_path: Path, timeout: float = 180.0) -> Dict[str, Any]:
    """Wait for the background worker to leave no paper ``processing``.

    Extracting the demo's 1.8 MB PDF takes about 2 s, but 20 s or more under
    coverage while earlier tests' workers still run, hence the long timeout.
    """
    deadline = time.monotonic() + timeout
    while True:
        status = _status(project_path)
        busy = [k for k, v in status.items() if v.get("status") == "processing"]
        if not busy:
            return status
        if time.monotonic() > deadline:
            pytest.fail(f"papers {busy} still processing after {timeout:.0f} s")
        time.sleep(0.05)


def test_text_extraction_page_renders_status_and_kpis(
    demo: Tuple[FlaskClient, Path],
) -> None:
    """The page lists downloaded papers with their stored extraction data."""
    client, _ = demo
    response = client.get(f"/text_extraction?project_id={DEMO_ID}")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Text Extraction & Processing" in html
    assert "Predicting call center performance with machine learning" in html
    # Demo: papers 0-4 are downloaded; 4 extracted fully, 1 partially.
    kpis = {
        label: value
        for value, label in re.findall(
            r'kpi-number">([^<]*)</span>\s*<span class="kpi-label">([^<]*)<', html
        )
    }
    assert kpis == {
        "Papers to Process": "5",
        "Full Success": "4",
        "Partial Success": "1",
        "Failed": "0",
        "Success Rate": "80%",
        "For Screening": "0",
    }
    assert html.count("✅ Success") == 4
    assert html.count("⚠️ Partial") == 1
    assert "✅ Ready" in html and "No PDF" not in html
    assert ">Abstract</span>" in html
    assert "0_li_2018_predicting_call_center.json" in html
    assert "15,420" in html  # character count from extraction_metadata
    assert f"save_screening_actions?project_id={DEMO_ID}" in html


def test_screening_page_without_included_papers(
    demo: Tuple[FlaskClient, Path],
) -> None:
    """The screening page renders, without the removed automatic screening."""
    client, _ = demo
    response = client.get(f"/project/{DEMO_ID}/screening")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Screening Results" in html
    assert "No papers marked for screening yet." in html
    assert "start_screening" not in html and "Start Screening" not in html


def test_saved_screening_actions_and_results_show_on_screening_page(
    demo: Tuple[FlaskClient, Path],
) -> None:
    """Included papers show their screening result, or Pending without one."""
    client, project_path = demo
    response = client.post(
        f"/save_screening_actions?project_id={DEMO_ID}",
        data={
            "screening_action_0": "include",
            "screening_action_1": "include",
            "screening_action_2": "exclude",
        },
    )
    assert response.status_code == 302
    status = _status(project_path)
    assert status["0"]["screening_action"] == "include"
    assert status["0"]["status"] == "success"  # extraction data kept
    assert status["2"]["screening_action"] == "exclude"
    (project_path / "screening_results.json").write_text(
        json.dumps({"0": {"result": "Yes", "justification": "On topic."}})
    )

    html = client.get(f"/project/{DEMO_ID}/screening").get_data(as_text=True)
    assert "✅ Yes" in html and "On topic." in html
    assert "⏳ Pending" in html
    assert "Intelligent call routing" in html
    assert "Adaptive call center" not in html  # excluded paper
    extraction = client.get(f"/text_extraction?project_id={DEMO_ID}")
    assert 'value="include" selected' in extraction.get_data(as_text=True)


def test_run_extraction_persists_final_status_for_missing_pdfs(
    tmp_path: Path,
) -> None:
    """Papers without a PDF must not stay ``processing`` after the worker."""
    status_file = tmp_path / "extraction_status.json"
    status_file.write_text(
        json.dumps(
            {
                "7": {"status": "processing", "screening_action": "exclude"},
                "8": {"status": "in_progress"},
            }
        )
    )
    tes.run_extraction(
        [("7", None, "No PDF"), ("8", tmp_path / "8_gone.pdf", "Deleted PDF")],
        tmp_path,
    )
    status = _status(tmp_path)
    for paper_id in ("7", "8"):
        assert status[paper_id]["status"] == "failed"
        assert status[paper_id]["error"] == "PDF file not found"
    assert status["7"]["screening_action"] == "exclude"


@pytest.mark.parametrize(
    "endpoint", ["start_text_extraction", "retry_all_text_extraction"]
)
def test_extraction_workers_leave_no_paper_in_progress(
    demo: Tuple[FlaskClient, Path], monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    """Every queued paper, including one whose PDF vanished, ends final."""
    client, project_path = demo
    real_find = tes.find_downloaded_pdfs

    def find_with_vanished_pdf(path: Path) -> Dict[str, Tuple[Path, str]]:
        """Pretend paper 5 was downloaded but its PDF is gone by extraction."""
        found = real_find(path)
        found["5"] = (path / "pdfs" / "automatic" / "5_gone.pdf", "automatic")
        return found

    monkeypatch.setattr(tes, "find_downloaded_pdfs", find_with_vanished_pdf)
    response = client.post(f"/{endpoint}?project_id={DEMO_ID}")
    assert response.status_code == 200
    assert response.get_json() == {"status": "started"}

    status = _wait_until_final(project_path)
    finals = {"success", "partial", "failed"}
    assert all(entry["status"] in finals for entry in status.values()), status
    assert status["5"] == {
        "status": "failed",
        "sections": [],
        "json_file": "",
        "error": "PDF file not found",
    }
    if endpoint == "start_text_extraction":
        # Already-extracted papers are skipped; only retry re-processes them.
        assert status["0"]["json_file"] == "0_li_2018_predicting_call_center.json"


def test_retry_rewrites_extracted_papers(demo: Tuple[FlaskClient, Path]) -> None:
    """Retry re-extracts downloaded papers and writes the JSON it links to."""
    client, project_path = demo
    client.post(f"/retry_all_text_extraction?project_id={DEMO_ID}")
    status = _wait_until_final(project_path)
    assert status["0"]["status"] in {"success", "partial", "failed"}
    if status["0"]["status"] != "failed":
        json_file = project_path / "pdfs/extracted_texts" / status["0"]["json_file"]
        assert json.loads(json_file.read_text())["paper_id"] == "0"
    html = client.get(f"/text_extraction?project_id={DEMO_ID}").get_data(True)
    assert "🔄 Processing" not in html.split("<tbody>")[1].split("</tbody>")[0]


@pytest.mark.parametrize(
    "stored, shown",
    [
        ("done", "success"),
        ("in_progress", "processing"),
        ("missing_pdf", "failed"),
        (None, "pending"),
        ("bogus", "pending"),
    ],
)
def test_normalize_status_maps_legacy_values(stored: Any, shown: str) -> None:
    """Values written by other workers map onto the statuses the page knows."""
    assert tes.normalize_status(stored) == shown
