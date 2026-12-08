"""Tests for the landing, project dashboard and duplicate-review web flows."""

import shutil
from pathlib import Path
from typing import Iterator

import pandas as pd
import pytest
from flask.testing import FlaskClient
from werkzeug.datastructures import MultiDict

from papervisor.web.services.project_service import ProjectService, normalise_paper_id
from papervisor.web_server import create_app

REPO_DATA = Path(__file__).resolve().parents[2] / "data"
PROJECT_ID = "demo_contact_center_ai"
PROJECT_REL = Path("literature_reviews") / PROJECT_ID

INDEX_YAML = f"""projects:
  - project_id: "{PROJECT_ID}"
    title: "AI in Contact Centers - Demo Project"
    description: "Demo"
    created_date: "2025-08-12"
    status: "demo"
    lead_researcher: "Papervisor Demo"
    project_path: "{PROJECT_REL.as_posix()}"
    search_queries_file: "{(PROJECT_REL / 'search_queries.yaml').as_posix()}"
    results_directory: "{(PROJECT_REL / 'results').as_posix()}"
    analysis_directory: "{(PROJECT_REL / 'analysis').as_posix()}"
    total_queries: 2
    tags: ["demo"]
"""


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Copy the demo project into an isolated data directory."""
    target = tmp_path / "data"
    shutil.copytree(REPO_DATA / PROJECT_REL, target / PROJECT_REL)
    (target / "projects_index.yaml").write_text(INDEX_YAML)
    return target


@pytest.fixture
def client(data_dir: Path) -> Iterator[FlaskClient]:
    """Flask test client bound to the copied data directory."""
    app = create_app(project_id=PROJECT_ID, data_dir=str(data_dir))
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


def _consolidated(data_dir: Path) -> Path:
    """Return the consolidated CSV path of the copied demo project."""
    return data_dir / PROJECT_REL / "pdfs" / "consolidated_papers.csv"


def _as_bool(series: pd.Series) -> pd.Series:
    """Normalise a CSV boolean column read back by pandas."""
    return series.astype(str).str.lower() == "true"


def test_landing_shows_links_and_counts_when_consolidated(
    client: FlaskClient, data_dir: Path
) -> None:
    """A consolidated project offers review/dashboard/downloads, not consolidation."""
    total = len(pd.read_csv(_consolidated(data_dir)))
    html = client.get("/projects").get_data(as_text=True)
    assert f"/project/{PROJECT_ID}/review" in html
    assert f'href="/project/{PROJECT_ID}"' in html
    assert f"/project/{PROJECT_ID}/downloads" in html
    assert "Consolidate Queries" not in html
    assert f"<strong>{total}</strong>" in html
    assert "Real-Time Decision Systems in Contact Centers" in html


def test_landing_offers_consolidation_without_csv(
    client: FlaskClient, data_dir: Path
) -> None:
    """Without a consolidated CSV the landing page offers consolidation only."""
    _consolidated(data_dir).unlink()
    html = client.get("/projects").get_data(as_text=True)
    assert "Consolidate Queries" in html
    assert f"/project/{PROJECT_ID}/review" not in html


def test_project_dashboard_shows_project(client: FlaskClient, data_dir: Path) -> None:
    """The per-project dashboard renders the project and its statistics."""
    response = client.get(f"/project/{PROJECT_ID}")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "AI in Contact Centers - Demo Project" in html
    assert "No literature review projects" not in html
    assert str(len(pd.read_csv(_consolidated(data_dir)))) in html


def test_review_page_lists_search_queries(client: FlaskClient) -> None:
    """The review page loads the project's search queries via Papervisor."""
    html = client.get(f"/project/{PROJECT_ID}/review").get_data(as_text=True)
    assert "Search Queries Used" in html
    assert "Call Center Optimization with AI" in html


def test_resolve_keeps_all_group_members_and_progresses_unique(
    client: FlaskClient, data_dir: Path
) -> None:
    """Repeated group_* values form one group; unique papers still progress."""
    response = client.post(
        f"/project/{PROJECT_ID}/resolve_duplicates_and_proceed",
        data=MultiDict(
            [
                ("group_group_0", "0"),
                ("group_group_0", "1"),
                ("group_group_0", "2"),
                ("reference_group_0", "1"),
            ]
        ),
    )
    assert response.status_code == 302
    df = pd.read_csv(_consolidated(data_dir))
    is_dup = _as_bool(df["is_duplicate"])
    is_ref = _as_bool(df["is_reference"])
    progress = _as_bool(df["will_progress"])
    assert is_dup.tolist()[:3] == [True, True, True]
    assert not is_dup.iloc[3:].any()
    assert is_ref.tolist()[:3] == [False, True, False]
    assert progress.tolist()[:3] == [False, True, False]
    assert progress.iloc[3:].all()  # unique papers continue
    assert (progress == (is_ref | ~is_dup)).all()


def test_resolve_without_paper_id_column_uses_row_index(
    client: FlaskClient, data_dir: Path
) -> None:
    """CSVs from the core/CLI consolidation (no paper_id) resolve by row index."""
    path = _consolidated(data_dir)
    pd.read_csv(path).drop(columns=["paper_id"]).to_csv(path, index=False)
    client.post(
        f"/project/{PROJECT_ID}/resolve_duplicates_and_proceed",
        data=MultiDict([("group_g", "3"), ("group_g", "4"), ("reference_g", "4")]),
    )
    df = pd.read_csv(path)
    assert df["paper_id"].astype(str).tolist() == [str(i) for i in range(len(df))]
    assert _as_bool(df["will_progress"]).sum() == len(df) - 1
    assert not _as_bool(df["will_progress"]).iloc[3]


def test_mark_duplicates_persists_assignments(
    client: FlaskClient, data_dir: Path
) -> None:
    """The legacy mark_duplicates endpoint writes duplicate_of to the CSV."""
    before = _as_bool(pd.read_csv(_consolidated(data_dir))["is_duplicate"])
    response = client.post(
        f"/project/{PROJECT_ID}/mark_duplicates",
        data={"duplicate_of_1": "0", "duplicate_of_2": ""},
    )
    assert response.status_code == 302
    assert f"/project/{PROJECT_ID}/downloads" in response.headers["Location"]
    df = pd.read_csv(_consolidated(data_dir))
    is_dup = _as_bool(df["is_duplicate"])
    assert is_dup.tolist()[:3] == [False, True, False]
    assert normalise_paper_id(df.loc[1, "duplicate_of"]) == "0"
    is_ref = _as_bool(df["is_reference"])
    assert is_ref.iloc[0]
    progress = _as_bool(df["will_progress"])
    assert not progress.iloc[1]
    # Papers that were not duplicates before (other than paper 1) still progress
    assert progress[~before].drop(index=1).all()
    assert (progress == (is_ref | ~is_dup)).all()


def test_consolidate_creates_missing_pdfs_dir(
    client: FlaskClient, data_dir: Path
) -> None:
    """Consolidation works for a project that only has query results."""
    shutil.rmtree(data_dir / PROJECT_REL / "pdfs")
    response = client.post("/consolidate", data={"project_id": PROJECT_ID})
    assert response.status_code == 302
    assert _consolidated(data_dir).is_file()


def test_parse_form_data_reads_multidict_groups() -> None:
    """Group fields keep every value; references stay scalar with a fallback."""
    service = ProjectService(papervisor=None)
    form = MultiDict(
        [
            ("group_a", "1"),
            ("group_a", "2"),
            ("reference_a", "2"),
            ("group_b", "5"),
            ("group_b", "6"),
        ]
    )
    paper_to_group, group_to_papers, refs = service._parse_form_data(form)
    assert group_to_papers == {"a": ["1", "2"], "b": ["5", "6"]}
    assert paper_to_group == {"1": "a", "2": "a", "5": "b", "6": "b"}
    assert refs == {"a": "2", "b": "5"}
