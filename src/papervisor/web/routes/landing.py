"""
Landing page routes for Papervisor web app (refactored).
"""

from flask import current_app, render_template, redirect, url_for, Flask
from typing import Any

from papervisor.web.services.project_service import ProjectService

# Dependency injection: pass papervisor instance to route handlers


def register_landing_routes(app: Flask, papervisor: Any) -> None:
    """Register the index redirect and the multi-project landing page."""

    @app.route("/")
    def index() -> Any:
        # Single project mode: redirect to review page (to be handled)
        # Multi-project mode: show landing page
        return redirect(url_for("landing_page"))

    @app.route("/projects")
    def landing_page() -> str:
        try:
            project_service = ProjectService(
                papervisor, current_app.config.get("DATA_DIR", "data")
            )
            return render_template(
                "landing.html", **project_service.get_projects_with_stats()
            )
        except Exception as e:
            return render_template("error.html", error=str(e))
