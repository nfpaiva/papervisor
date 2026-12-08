"""
Service for cancelling ongoing downloads for a project.
"""

from typing import Any, Dict

from papervisor.web.services.download_progress_service import DOWNLOAD_PROGRESS


class CancelDownloadService:
    """Signal a running background download to stop."""

    def __init__(self, papervisor: Any) -> None:
        """Keep the Papervisor instance for interface compatibility."""
        self.papervisor = papervisor

    def cancel_download(self, project_id: str) -> Dict[str, Any]:
        """Cancel the project's running download; the worker stops before its next paper."""
        if not project_id:
            return {"error": "Project ID is required."}
        if DOWNLOAD_PROGRESS.cancel(project_id):
            return {"status": "cancelled", "project_id": project_id}
        return {"error": "No active download to cancel."}
