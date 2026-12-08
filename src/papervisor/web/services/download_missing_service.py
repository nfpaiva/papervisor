"""
Service for triggering download of all missing papers for a project.
"""

from typing import Any, Dict

from papervisor.web.services.download_service import DownloadService


class DownloadMissingService:
    """Download only the papers that have no usable local PDF yet."""

    def __init__(self, papervisor: Any, data_dir: str = "data") -> None:
        """Bind the service to a Papervisor instance and data directory."""
        self.papervisor = papervisor
        self.data_dir = data_dir

    def download_all_missing(self, project_id: str) -> Dict[str, Any]:
        """Start a background download of progressing papers without a local PDF."""
        if not project_id:
            return {"error": "Project ID is required."}
        service = DownloadService(self.papervisor, self.data_dir)
        return service.start_background_download(project_id, "missing")
