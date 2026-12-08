"""The web app must use the data directory it was created for."""

from pathlib import Path

import pandas as pd

from papervisor.web_server import PapervisorWebServer, create_app

DEMO_CSV = (
    Path(__file__).parent.parent.parent
    / "data/literature_reviews/demo_contact_center_ai/pdfs/consolidated_papers.csv"
)


def test_create_app_sets_data_dir(tmp_path: Path) -> None:
    """Services read DATA_DIR, so it must match the injected Papervisor."""
    app = create_app(project_id="x", data_dir=str(tmp_path))
    assert app.config["DATA_DIR"] == str(tmp_path)


def test_web_server_accepts_cli_positional_args(tmp_path: Path) -> None:
    """The CLI calls PapervisorWebServer(project_id, data_dir) positionally."""
    server = PapervisorWebServer("demo", str(tmp_path))
    assert server.app.config["DATA_DIR"] == str(tmp_path)


def test_demo_paper_ids_are_unique_row_indices() -> None:
    """paper_id must identify rows: duplicate_of and PDF names use row indices."""
    papers = pd.read_csv(DEMO_CSV)
    assert list(papers["paper_id"]) == list(range(len(papers)))
