"""
Service for attaching a manually supplied PDF to a paper in a project.

Uploaded (and URL-submitted) PDFs are stored as ``<paper_id>_manual.pdf`` in
the project's ``pdfs/manual`` directory and recorded in the
``manual_dw_file_url`` column of ``consolidated_papers.csv``. This is the
convention the download management routes use, so the rest of the app finds
the file by its ``<paper_id>_`` prefix. The client-supplied filename is never
used to build a path.
"""

import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Optional

import pandas as pd

from papervisor.web.services.download_service import csv_lock

PDF_MAGIC = b"%PDF-"
# The PDF specification allows the header anywhere in the first 1024 bytes.
PDF_HEADER_WINDOW = 1024
MANUAL_COLUMN = "manual_dw_file_url"
# Paper ids end up in a filename: no path separators, no leading dot.
_SAFE_PAPER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class ManualPDFError(ValueError):
    """A manual PDF could not be attached; the message is user-facing."""


@dataclass(frozen=True)
class ManualPDFTarget:
    """Where a paper's manual PDF goes and which CSV row records it."""

    paper_id: str
    manual_dir: Path
    consolidated_path: Path

    @property
    def filename(self) -> str:
        """Server-generated filename for the paper's manual PDF."""
        return f"{self.paper_id}_manual.pdf"


def looks_like_pdf(head: bytes) -> bool:
    """Return True if ``head`` (the start of a file) carries a PDF header."""
    return PDF_MAGIC in head[:PDF_HEADER_WINDOW]


def _find_paper_row(papers_df: pd.DataFrame, paper_id: str) -> Optional[Any]:
    """Return the index label of the row for ``paper_id``, or None.

    Matches the ``paper_id`` column when present (as text, then numerically so
    "3" and "3.0" agree), otherwise treats ``paper_id`` as a row position --
    the same identification ``DownloadService`` uses.
    """
    if "paper_id" not in papers_df.columns:
        if paper_id.isascii() and paper_id.isdigit() and int(paper_id) < len(papers_df):
            return papers_df.index[int(paper_id)]
        return None
    ids = papers_df["paper_id"]
    matches = papers_df.index[ids.astype(str) == paper_id]
    if len(matches) == 0:
        try:
            wanted = float(paper_id)
        except ValueError:
            return None
        matches = papers_df.index[pd.to_numeric(ids, errors="coerce") == wanted]
    return matches[0] if len(matches) else None


def _canonical_paper_id(papers_df: pd.DataFrame, row: Any) -> str:
    """Return the paper id the rest of the app uses for ``row``."""
    if "paper_id" in papers_df.columns:
        return str(papers_df.at[row, "paper_id"])
    return str(papers_df.index.get_loc(row))


def resolve_manual_target(
    papervisor: Any, data_dir: Path, project_id: str, paper_id: str
) -> ManualPDFTarget:
    """Validate the project and paper and return where its manual PDF goes.

    Raises:
        ManualPDFError: if the project, its consolidated CSV or the paper is
            missing, or the paper id is not safe to use in a filename.
    """
    project = papervisor.get_project(project_id)
    if not project:
        raise ManualPDFError(f"Project '{project_id}' not found.")
    pdfs_dir = Path(data_dir) / project.project_path / "pdfs"
    consolidated_path = pdfs_dir / "consolidated_papers.csv"
    if not consolidated_path.exists():
        raise ManualPDFError(
            "No consolidated papers file found. Please run the download process first."
        )
    papers_df = pd.read_csv(consolidated_path)
    row = _find_paper_row(papers_df, str(paper_id).strip())
    if row is None:
        raise ManualPDFError(f"Paper ID '{paper_id}' not found in project.")
    canonical_id = _canonical_paper_id(papers_df, row)
    if not _SAFE_PAPER_ID.match(canonical_id):
        raise ManualPDFError(f"Paper ID '{paper_id}' cannot be used as a filename.")
    return ManualPDFTarget(canonical_id, pdfs_dir / "manual", consolidated_path)


def _record_manual_pdf(target: ManualPDFTarget) -> None:
    """Point the paper's ``manual_dw_file_url`` at its manual PDF.

    Re-reads the CSV and rewrites it atomically under the same per-file lock
    the download workers use, so concurrent updates are not lost.
    """
    with csv_lock(target.consolidated_path):
        _record_manual_pdf_unlocked(target)


def _record_manual_pdf_unlocked(target: ManualPDFTarget) -> None:
    """Set the paper's ``manual_dw_file_url``; caller holds the CSV lock."""
    papers_df = pd.read_csv(target.consolidated_path)
    row = _find_paper_row(papers_df, target.paper_id)
    if row is None:
        raise ManualPDFError(f"Paper ID '{target.paper_id}' not found in project.")
    if MANUAL_COLUMN not in papers_df.columns:
        papers_df[MANUAL_COLUMN] = ""
    papers_df[MANUAL_COLUMN] = papers_df[MANUAL_COLUMN].astype(object)
    papers_df.at[row, MANUAL_COLUMN] = target.filename
    _atomic_write(
        target.consolidated_path,
        lambda fh: papers_df.to_csv(fh, index=False, mode="wb"),
    )


def _atomic_write(path: Path, write: Callable[[BinaryIO], object]) -> None:
    """Write ``path`` via a temp file in the same directory, then rename.

    The result keeps the existing file's permissions (mkstemp creates 0600),
    or gets 0644 when the file is new.
    """
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            write(fh)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def store_manual_pdf(
    target: ManualPDFTarget, write: Callable[[BinaryIO], object]
) -> Path:
    """Write the paper's manual PDF with ``write`` and record it in the CSV.

    Returns:
        The path of the stored PDF.
    """
    target.manual_dir.mkdir(parents=True, exist_ok=True)
    file_path = target.manual_dir / target.filename
    # Defence in depth: the generated name must stay inside manual_dir.
    if file_path.resolve().parent != target.manual_dir.resolve():
        raise ManualPDFError("Refusing to write outside the manual PDF directory.")
    _atomic_write(file_path, write)
    _record_manual_pdf(target)
    return file_path


class PDFUploadService:
    """Attach an uploaded PDF file to a paper in a project."""

    def __init__(self, papervisor: Any, data_dir: str = "data") -> None:
        """Create the service for ``papervisor`` rooted at ``data_dir``."""
        self.papervisor = papervisor
        self.data_dir = Path(data_dir)

    def upload_pdf(
        self, project_id: str, paper_id: str, uploaded_file: Any
    ) -> Dict[str, Any]:
        """Store ``uploaded_file`` as the manual PDF of ``paper_id``.

        Returns a dict with ``status``/``filename`` on success or ``error``.
        """
        if not project_id or not paper_id:
            return {"error": "Project ID and Paper ID are required."}
        error = _validate_upload(uploaded_file)
        if error:
            return {"error": error}
        try:
            target = resolve_manual_target(
                self.papervisor, self.data_dir, project_id, paper_id
            )
            store_manual_pdf(target, uploaded_file.save)
        except ManualPDFError as e:
            return {"error": str(e)}
        return {
            "status": "success",
            "filename": target.filename,
            "project_id": project_id,
            "paper_id": target.paper_id,
        }


def _validate_upload(uploaded_file: Any) -> Optional[str]:
    """Return an error message if ``uploaded_file`` is not a PDF upload."""
    if not uploaded_file or not getattr(uploaded_file, "filename", ""):
        return "Please select a PDF file to upload."
    if not str(uploaded_file.filename).lower().endswith(".pdf"):
        return "Please upload a PDF file."
    head = uploaded_file.stream.read(PDF_HEADER_WINDOW)
    uploaded_file.stream.seek(0)
    if not looks_like_pdf(head):
        return "The uploaded file is not a valid PDF."
    return None
