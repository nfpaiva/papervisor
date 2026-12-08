"""
Download management routes for Papervisor web app (refactored).
"""

from flask import (
    render_template,
    current_app,
    request,
    redirect,
    url_for,
    flash,
)
from papervisor.web.services.download_service import (
    CONSOLIDATED_CSV,
    DownloadService,
    update_csv_row,
)
from pathlib import Path
from typing import Any, Dict
from flask import Flask


_STATUS_FIELDS = (
    "auto_download_status",
    "auto_download_message",
    "available_url",
    "downloaded_file",
    "download_source",
    "manual_dw_file_url",
)


def _status_fields(paper: Dict[str, Any]) -> Dict[str, Any]:
    """Return the per-paper fields the download page's polling script reads."""
    fields = {key: paper.get(key) or "" for key in _STATUS_FIELDS}
    return {"paper_id": paper["paper_id"], **fields}


def _flash_manual_record(
    project_path: Path, paper_id: str, filename: str, verb: str
) -> None:
    """Record a manual PDF in the consolidated CSV (under its lock) and flash the outcome."""
    row_idx = int(paper_id) if paper_id.isdigit() else None
    csv_path = project_path / "pdfs" / CONSOLIDATED_CSV
    fields = {"manual_dw_file_url": filename}
    if update_csv_row(csv_path, paper_id, row_idx, fields):
        flash(f"Manual PDF {verb} successfully.", "success")
    else:
        flash(f"Paper ID {paper_id} not found in CSV.", "error")


def register_download_routes(app: Flask, papervisor: Any) -> None:
    """Register the download management routes on ``app``."""

    @app.route("/project/<project_id>/downloads")
    def download_management(project_id: str) -> Any:
        """Render the download management page."""
        try:
            download_service = DownloadService(
                papervisor, current_app.config.get("DATA_DIR", "data")
            )
            data = download_service.get_download_data(project_id)
            return render_template(
                "download_management.html",
                project_id=project_id,
                papers=data["papers"],
                download_stats=data["download_stats"],
                total_papers=data["total_papers"],
                downloaded_count=data["downloaded_count"],
                manual_count=data["manual_count"],
                total_papers_in_file=data["total_papers_in_file"],
                total_after_duplicate_filter=data["total_after_duplicate_filter"],
                success_rate=int(
                    (data["downloaded_count"] / data["total_papers"] * 100)
                    if data["total_papers"] > 0
                    else 0
                ),
            )
        except Exception as e:
            return render_template("error.html", error=str(e))

    @app.route("/project/<project_id>/download_all_pdfs", methods=["POST"])
    def download_all_pdfs(project_id: str) -> Any:
        """Start a background download of every paper that progresses."""
        return _start_download(project_id, "all", "Download of")

    @app.route("/project/<project_id>/download_failed_pdfs", methods=["POST"])
    def download_failed_pdfs(project_id: str) -> Any:
        """Start a background retry of papers without a successful auto download."""
        return _start_download(project_id, "failed", "Retry of")

    def _start_download(project_id: str, mode: str, label: str) -> Any:
        """Start a background download job and flash its outcome."""
        download_service = DownloadService(
            papervisor, current_app.config.get("DATA_DIR", "data")
        )
        result = download_service.start_background_download(project_id, mode)
        if "error" in result:
            flash(result["error"], "error")
        else:
            flash(f"{label} {result['count']} papers started in background.", "success")
        return redirect(url_for("download_management", project_id=project_id))

    @app.route("/project/<project_id>/download_status", methods=["GET"])
    def download_status(project_id: str) -> Any:
        """Return current download status for AJAX polling."""
        try:
            download_service = DownloadService(
                papervisor, current_app.config.get("DATA_DIR", "data")
            )
            data = download_service.get_download_data(project_id)
            return {
                "papers": [_status_fields(p) for p in data["papers"]],
                "downloaded_count": data["downloaded_count"],
                "manual_count": data["manual_count"],
                "total_papers": data["total_papers"],
            }, 200
        except Exception as e:
            return {"error": str(e)}, 500

    @app.route("/project/<project_id>/downloaded_file/<path:filename>")
    def serve_downloaded_file(project_id: str, filename: str) -> Any:
        """Serve a downloaded PDF file from the automatic directory."""
        import logging
        from flask import send_from_directory, abort, current_app
        import os

        download_service = DownloadService(
            papervisor, current_app.config.get("DATA_DIR", "data")
        )
        current_project = papervisor.get_project(project_id)
        if not current_project:
            logging.error(f"Project not found: {project_id}")
            abort(404, description=f"Project not found: {project_id}")
        project_path = download_service.data_dir / current_project.project_path
        pdf_dir = project_path / "pdfs" / "automatic"
        pdf_dir_abs = os.path.abspath(str(pdf_dir))
        file_path = pdf_dir / filename
        if not file_path.exists():
            logging.error(f"File not found: {file_path}")
            abort(404, description=f"File not found: {file_path}")
        logging.info(
            f"Serving file from directory: {pdf_dir_abs}, filename: {filename}"
        )
        try:
            return send_from_directory(pdf_dir_abs, str(filename), as_attachment=False)
        except Exception as e:
            logging.exception(f"Error serving file {file_path}: {e}")
            abort(404, description=f"Error serving file: {e}")

    @app.route("/project/<project_id>/manual_download/<paper_id>", methods=["POST"])
    def manual_download_pdf(project_id: str, paper_id: str) -> Any:
        """Download a PDF from a user-provided URL to the manual folder and update the CSV."""
        url = request.form.get(f"manual_download_url_{paper_id}")
        if not url or not url.lower().startswith("http"):
            flash("Invalid or missing URL for manual download.", "error")
            return redirect(url_for("download_management", project_id=project_id))
        download_service = DownloadService(
            papervisor, current_app.config.get("DATA_DIR", "data")
        )
        current_project = papervisor.get_project(project_id)
        if not current_project:
            flash(f"Project '{project_id}' not found.", "error")
            return redirect(url_for("download_management", project_id=project_id))
        project_path = download_service.data_dir / current_project.project_path
        manual_dir = project_path / "pdfs" / "manual"
        manual_dir.mkdir(parents=True, exist_ok=True)
        try:
            import requests

            response = requests.get(url, timeout=20)
            if response.status_code == 200 and response.headers.get(
                "content-type", ""
            ).startswith("application/pdf"):
                filename = f"{paper_id}_manual.pdf"
                file_path = manual_dir / filename
                with open(file_path, "wb") as f:
                    f.write(response.content)
                _flash_manual_record(project_path, paper_id, filename, "downloaded")
            else:
                flash(
                    f"Manual download failed: HTTP {response.status_code} or not a PDF.",
                    "error",
                )
        except Exception as e:
            flash(f"Manual download failed: {e}", "error")
        return redirect(url_for("download_management", project_id=project_id))

    @app.route("/project/<project_id>/manual_file/<path:filename>")
    def serve_manual_file(project_id: str, filename: str) -> Any:
        """Serve a manually downloaded or uploaded PDF."""
        from flask import send_from_directory, abort

        download_service = DownloadService(
            papervisor, current_app.config.get("DATA_DIR", "data")
        )
        current_project = papervisor.get_project(project_id)
        if not current_project:
            abort(404)
        project_path = download_service.data_dir / current_project.project_path
        manual_dir = project_path / "pdfs" / "manual"
        try:
            return send_from_directory(manual_dir, filename, as_attachment=False)
        except Exception:
            abort(404)

    @app.route("/project/<project_id>/manual_upload/<paper_id>", methods=["POST"])
    def manual_upload_pdf(project_id: str, paper_id: str) -> Any:
        """Handle manual PDF upload to the manual folder and update the CSV."""
        file = request.files.get(f"manual_upload_pdf_{paper_id}")
        if not file or file.filename == "":
            flash("No file selected for upload.", "error")
            return redirect(url_for("download_management", project_id=project_id))
        if not file.filename or not file.filename.lower().endswith(".pdf"):
            flash("Only PDF files are allowed for manual upload.", "error")
            return redirect(url_for("download_management", project_id=project_id))
        download_service = DownloadService(
            papervisor, current_app.config.get("DATA_DIR", "data")
        )
        current_project = papervisor.get_project(project_id)
        if not current_project:
            flash(f"Project '{project_id}' not found.", "error")
            return redirect(url_for("download_management", project_id=project_id))
        project_path = download_service.data_dir / current_project.project_path
        manual_dir = project_path / "pdfs" / "manual"
        manual_dir.mkdir(parents=True, exist_ok=True)
        try:
            filename = f"{paper_id}_manual.pdf"
            file.save(manual_dir / filename)
            _flash_manual_record(project_path, paper_id, filename, "uploaded")
        except Exception as e:
            flash(f"Manual upload failed: {e}", "error")
        return redirect(url_for("download_management", project_id=project_id))
