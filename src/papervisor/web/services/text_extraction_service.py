"""
Text extraction for the downloaded papers of a project.

This module owns the ``extraction_status.json`` contract shared by the
extraction workers, the text extraction page and the screening pages.  Each
entry is keyed by the paper's row index in ``consolidated_papers.csv`` and
holds a ``status`` that is one of ``EXTRACTION_STATUSES``.
"""

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

STATUS_PENDING = "pending"
STATUS_PROCESSING = "processing"
STATUS_SUCCESS = "success"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
EXTRACTION_STATUSES = (
    STATUS_PENDING,
    STATUS_PROCESSING,
    STATUS_SUCCESS,
    STATUS_PARTIAL,
    STATUS_FAILED,
)
# Values written by older or other workers, mapped onto the canonical set.
STATUS_ALIASES = {
    "done": STATUS_SUCCESS,
    "in_progress": STATUS_PROCESSING,
    "missing_pdf": STATUS_FAILED,
}
# Keys set by the user on the extraction page; extraction never clears them.
USER_KEYS = ("screening_action", "screening_updated")

# One lock for every read-modify-write of a status file in this process, so a
# worker and a screening-action save cannot overwrite each other's changes.
_status_lock = threading.Lock()

# Paper to extract: (paper_id, PDF path or None when no PDF was found, title).
QueueItem = Tuple[str, Optional[Path], str]


def normalize_status(value: Any) -> str:
    """Map a stored status value onto one of ``EXTRACTION_STATUSES``."""
    status = STATUS_ALIASES.get(str(value), str(value)) if value else STATUS_PENDING
    return status if status in EXTRACTION_STATUSES else STATUS_PENDING


def load_status(status_file: Path) -> Dict[str, Any]:
    """Read an extraction status file; return an empty dict if absent or bad."""
    if not status_file.exists():
        return {}
    try:
        with open(status_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"Error loading extraction status: {e}")
        return {}
    return data if isinstance(data, dict) else {}


def _save_status(status_file: Path, status: Dict[str, Any]) -> None:
    """Write an extraction status file atomically.

    Readers (the extraction page) never see a half-written file: the JSON is
    written to a temporary sibling that then replaces the status file.
    """
    tmp_file = status_file.with_name(f".{status_file.name}.{threading.get_ident()}")
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2)
    os.replace(tmp_file, status_file)


def update_status(status_file: Path, updates: Dict[str, Dict[str, Any]]) -> None:
    """Merge per-paper field updates into the status file under the lock."""
    with _status_lock:
        status = load_status(status_file)
        for paper_id, fields in updates.items():
            status.setdefault(paper_id, {}).update(fields)
        _save_status(status_file, status)


def replace_paper_status(
    status_file: Path, paper_id: str, entry: Dict[str, Any]
) -> None:
    """Replace one paper's extraction entry, keeping the user's screening keys."""
    with _status_lock:
        status = load_status(status_file)
        previous = status.get(paper_id, {})
        kept = {key: previous[key] for key in USER_KEYS if key in previous}
        status[paper_id] = {**entry, **kept}
        _save_status(status_file, status)


def non_duplicate_papers(papers_df: pd.DataFrame) -> pd.DataFrame:
    """Return the papers not flagged as duplicates."""
    if "is_duplicate" not in papers_df.columns:
        return papers_df
    duplicates = papers_df["is_duplicate"].astype("boolean").fillna(False)
    return papers_df[~duplicates.astype(bool)]


def find_downloaded_pdfs(project_path: Path) -> Dict[str, Tuple[Path, str]]:
    """Map paper ids to their downloaded PDF and its source directory.

    Downloads are named ``<paper_id>_<slug>.pdf``; automatic downloads take
    precedence over manual uploads, as in the download page.
    """
    found: Dict[str, Tuple[Path, str]] = {}
    for source in ("automatic", "manual"):
        source_dir = project_path / "pdfs" / source
        if not source_dir.exists():
            continue
        for pdf in sorted(source_dir.glob("*.pdf")):
            paper_id, sep, _ = pdf.name.partition("_")
            if sep:
                found.setdefault(paper_id, (pdf, source))
    return found


def _paper_title(paper: pd.Series) -> str:
    """Return a paper's title from either CSV column spelling."""
    return str(paper.get("title", paper.get("Title", "Unknown Title")))


def _now() -> str:
    """Return the current UTC time as an ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _failed(error: str) -> Dict[str, Any]:
    """Return the final status entry of a paper whose extraction failed."""
    return {"status": STATUS_FAILED, "sections": [], "json_file": "", "error": error}


def extract_paper(
    paper_id: str, pdf_path: Optional[Path], title: str, project_path: Path
) -> Dict[str, Any]:
    """Extract one PDF's text to a JSON file and return its final status entry.

    Never returns a non-final status: a missing PDF or a read error gives
    ``failed`` with an ``error`` message, a PDF without text gives ``partial``.
    """
    if pdf_path is None or not pdf_path.exists():
        return _failed("PDF file not found")
    try:
        from PyPDF2 import PdfReader

        reader = PdfReader(str(pdf_path))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        metadata = {
            "total_pages": len(reader.pages),
            "text_length": len(text),
            "word_count": len(text.split()),
        }
        extracted_dir = project_path / "pdfs" / "extracted_texts"
        extracted_dir.mkdir(parents=True, exist_ok=True)
        json_file = f"paper_{paper_id}_extracted.json"
        with open(extracted_dir / json_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "paper_id": paper_id,
                    "title": title,
                    "full_text": text,
                    "extraction_metadata": metadata,
                },
                f,
                indent=2,
                ensure_ascii=False,
            )
    except Exception as e:  # PyPDF2 raises many unrelated exception types
        return _failed(str(e))
    return {
        "status": STATUS_SUCCESS if text.strip() else STATUS_PARTIAL,
        "sections": [],
        "json_file": json_file,
        "extracted_at": _now(),
        "extraction_metadata": metadata,
    }


def run_extraction(queue: List[QueueItem], project_path: Path) -> None:
    """Extract every queued paper, persisting each paper's final status."""
    status_file = project_path / "extraction_status.json"
    for paper_id, pdf_path, title in queue:
        entry = extract_paper(paper_id, pdf_path, title, project_path)
        replace_paper_status(status_file, paper_id, entry)


class TextExtractionService:
    """Starts background text extraction for a project's downloaded papers."""

    def __init__(self, papervisor: Any, data_dir: str = "data") -> None:
        self.papervisor = papervisor
        self.data_dir = data_dir

    def start_text_extraction(self, project_id: str) -> Dict[str, Any]:
        """Extract downloaded papers that have not been extracted yet."""
        return self._start(project_id, reprocess_all=False)

    def _start(self, project_id: str, reprocess_all: bool) -> Dict[str, Any]:
        """Queue papers, mark them ``processing`` and start the worker thread.

        With ``reprocess_all`` every downloaded paper is queued; otherwise
        papers whose last extraction succeeded (fully or partially) are skipped.
        """
        if not project_id:
            return {"error": "Project ID is required."}
        project = self.papervisor.get_project(project_id)
        if not project:
            return {"error": f"Project '{project_id}' not found."}
        project_path = Path(self.data_dir) / project.project_path
        consolidated_path = project_path / "pdfs" / "consolidated_papers.csv"
        if not consolidated_path.exists():
            return {
                "error": "No consolidated papers file found. "
                "Please run the download process first."
            }
        papers_df = non_duplicate_papers(pd.read_csv(consolidated_path))
        status_file = project_path / "extraction_status.json"
        current = load_status(status_file)
        downloaded = find_downloaded_pdfs(project_path)
        done = (STATUS_SUCCESS, STATUS_PARTIAL)
        queue: List[QueueItem] = []
        for idx, paper in papers_df.iterrows():
            paper_id = str(idx)
            if paper_id not in downloaded:
                continue
            previous = normalize_status(current.get(paper_id, {}).get("status"))
            if reprocess_all or previous not in done:
                queue.append((paper_id, downloaded[paper_id][0], _paper_title(paper)))
        update_status(
            status_file,
            {paper_id: {"status": STATUS_PROCESSING} for paper_id, _, _ in queue},
        )
        thread = threading.Thread(
            target=run_extraction, args=(queue, project_path), daemon=True
        )
        thread.start()
        return {"status": "started", "project_id": project_id, "count": len(queue)}
