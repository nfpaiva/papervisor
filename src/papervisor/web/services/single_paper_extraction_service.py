"""
Service for extracting text from a single paper in a project.

Uses the same worker, statuses and status-file locking as the project-wide
extraction in ``text_extraction_service``.
"""

from pathlib import Path
from typing import Any, Dict

from papervisor.web.services.text_extraction_service import (
    STATUS_FAILED,
    extract_paper,
    find_downloaded_pdfs,
    replace_paper_status,
)


class SinglePaperExtractionService:
    """Extracts the text of one downloaded paper on request."""

    def __init__(self, papervisor: Any, data_dir: str = "data") -> None:
        """Bind the service to a Papervisor instance and data directory."""
        self.papervisor = papervisor
        self.data_dir = data_dir

    def extract_single_paper(self, project_id: str, paper_id: str) -> Dict[str, Any]:
        """Extract one paper's PDF and record its final status.

        Returns ``{"error": ...}`` for bad input or a missing PDF, otherwise
        the final status (``success``, ``partial`` or ``failed``, the last with
        a ``message``).
        """
        if not project_id or not paper_id:
            return {"error": "Project ID and Paper ID are required."}
        project = self.papervisor.get_project(project_id)
        if not project:
            return {"error": f"Project '{project_id}' not found."}
        project_path = Path(self.data_dir) / project.project_path
        status_file = project_path / "extraction_status.json"
        pdf_path, _source = find_downloaded_pdfs(project_path).get(paper_id, (None, ""))
        entry = extract_paper(paper_id, pdf_path, "", project_path)
        replace_paper_status(status_file, paper_id, entry)
        if pdf_path is None:
            return {"error": f"PDF file for paper {paper_id} not found."}
        result: Dict[str, Any] = {
            "status": entry["status"],
            "paper_id": paper_id,
            "project_id": project_id,
        }
        if entry["status"] == STATUS_FAILED:
            result["message"] = f"Text extraction failed: {entry.get('error', '')}"
        return result
