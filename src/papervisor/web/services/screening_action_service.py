"""
Service for saving screening actions for papers in a project.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from papervisor.web.services.text_extraction_service import update_status

SCREENING_ACTIONS = ("include", "exclude")


class ScreeningActionService:
    """Stores the include/exclude screening choice made on the extraction page."""

    def __init__(self, papervisor: Any, data_dir: str = "data") -> None:
        self.papervisor = papervisor
        self.data_dir = data_dir

    def save_screening_actions(
        self, project_id: str, screening_actions: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Save each paper's ``include``/``exclude`` action to the status file."""
        if not project_id or not screening_actions:
            return {"error": "Project ID and screening actions are required."}
        invalid = sorted(
            str(a) for a in screening_actions.values() if a not in SCREENING_ACTIONS
        )
        if invalid:
            return {"error": f"Invalid screening action(s): {', '.join(invalid)}"}
        project = self.papervisor.get_project(project_id)
        if not project:
            return {"error": f"Project '{project_id}' not found."}
        status_file = (
            Path(self.data_dir) / project.project_path / "extraction_status.json"
        )
        updated = datetime.now(timezone.utc).isoformat()
        update_status(
            status_file,
            {
                str(paper_id): {
                    "screening_action": action,
                    "screening_updated": updated,
                }
                for paper_id, action in screening_actions.items()
            },
        )
        return {
            "status": "success",
            "project_id": project_id,
            "count": len(screening_actions),
        }
