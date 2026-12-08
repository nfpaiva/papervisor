"""
Service for retrying failed downloads for a project.
"""

from typing import Any, Dict

from papervisor.web.services.download_service import DownloadService


class RetryFailedDownloadsService:
    """Retry papers whose automatic download has not succeeded."""

    def __init__(self, papervisor: Any, data_dir: str = "data") -> None:
        """Bind the service to a Papervisor instance and data directory."""
        self.papervisor = papervisor
        self.data_dir = data_dir

    def retry_failed_downloads(self, project_id: str) -> Dict[str, Any]:
        """Start a background retry of progressing papers not yet downloaded."""
        if not project_id:
            return {"error": "Project ID is required."}
        service = DownloadService(self.papervisor, self.data_dir)
        return service.start_background_download(project_id, "failed")
