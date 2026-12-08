"""
Text extraction page data for Papervisor web app (refactored).
"""

import json
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd

from papervisor.web.services.text_extraction_service import (
    STATUS_FAILED,
    STATUS_PARTIAL,
    STATUS_SUCCESS,
    find_downloaded_pdfs,
    load_status,
    non_duplicate_papers,
    normalize_status,
)

# Readable names for the section keys the extractor stores.
SECTION_NAMES = {
    "abstract": "Abstract",
    "introduction": "Introduction",
    "intro": "Introduction",
    "methods": "Methods",
    "methodology": "Methodology",
    "results": "Results",
    "discussion": "Discussion",
    "conclusion": "Conclusion",
    "conclusions": "Conclusion",
    "references": "References",
    "bibliography": "References",
    "literature_review": "Literature Review",
    "literature": "Literature Review",
    "background": "Background",
    "related": "Related Work",
    "evaluation": "Evaluation",
    "experiment": "Experiments",
    "experiments": "Experiments",
    "analysis": "Analysis",
    "limitations": "Limitations",
    "future": "Future Work",
    "future_work": "Future Work",
    "implementation": "Implementation",
    "validation": "Validation",
    "acknowledgments": "Acknowledgments",
    "acknowledgements": "Acknowledgments",
}
METRIC_KEYS = (
    "word_count",
    "text_length",
    "total_pages",
    "section_extraction_percentage",
)


def readable_section(section: str) -> str:
    """Return the display name of an extracted section key."""
    key = section.lower()
    if key in SECTION_NAMES:
        return SECTION_NAMES[key]
    for known, name in SECTION_NAMES.items():
        if known in key or key in known:
            return name
    return section.replace("_", " ").title()


class ExtractionService:
    """Builds the rows and KPIs shown on the text extraction page."""

    def __init__(self, papervisor: Any, data_dir: str) -> None:
        self.papervisor = papervisor
        self.data_dir = Path(data_dir)

    def get_extraction_data(self, project_id: str) -> Dict[str, Any]:
        """Return the downloaded, non-duplicate papers with extraction state.

        Rows carry ``extraction_status`` (one of ``EXTRACTION_STATUSES``),
        ``extracted_sections``, ``is_downloaded``, ``screening_action``,
        ``json_file`` and quality metrics; the KPIs count those rows.
        """
        current_project = self.papervisor.get_project(project_id)
        if not current_project:
            raise ValueError(f"Project '{project_id}' not found")
        project_path = self.data_dir / current_project.project_path
        consolidated_path = project_path / "pdfs" / "consolidated_papers.csv"
        if not consolidated_path.exists():
            raise FileNotFoundError(
                "No consolidated papers file found. "
                "Please run the download process first."
            )
        papers_df = non_duplicate_papers(pd.read_csv(consolidated_path))
        extraction_status = load_status(project_path / "extraction_status.json")
        downloaded = find_downloaded_pdfs(project_path)
        extracted_dir = project_path / "pdfs" / "extracted_texts"
        papers_data: List[Dict[str, Any]] = []
        for idx, paper in papers_df.iterrows():
            paper_id = str(idx)
            if paper_id not in downloaded:
                continue
            pdf_path, source = downloaded[paper_id]
            entry = extraction_status.get(paper_id, {})
            papers_data.append(
                {
                    "paper_id": paper_id,
                    "title": paper.get("title", paper.get("Title", "Unknown Title")),
                    "authors": paper.get("authors", paper.get("Authors", "")),
                    "year": paper.get("year", paper.get("Year", "Unknown")),
                    "is_downloaded": True,
                    "downloaded_file": pdf_path.name,
                    "download_source": source,
                    "extraction_status": normalize_status(entry.get("status")),
                    "extracted_sections": [
                        readable_section(s) for s in entry.get("sections", [])
                    ],
                    "json_file": entry.get("json_file", ""),
                    "screening_action": entry.get("screening_action", ""),
                    "error": entry.get("error", ""),
                    **self._quality_metrics(entry, extracted_dir),
                }
            )
        statuses = [p["extraction_status"] for p in papers_data]
        return {
            "papers": papers_data,
            "total_papers": len(papers_data),
            "processed_success": statuses.count(STATUS_SUCCESS),
            "processed_partial": statuses.count(STATUS_PARTIAL),
            "processed_failed": statuses.count(STATUS_FAILED),
        }

    @staticmethod
    def _quality_metrics(entry: Dict[str, Any], extracted_dir: Path) -> Dict[str, Any]:
        """Return the template's quality metrics for one status entry.

        Uses the metadata stored in the status file, falling back to the
        extracted JSON file's ``extraction_metadata`` when it is absent.
        """
        metadata = entry.get("extraction_metadata") or {}
        json_file = entry.get("json_file")
        if not metadata and json_file:
            try:
                with open(extracted_dir / json_file, "r", encoding="utf-8") as f:
                    metadata = json.load(f).get("extraction_metadata") or {}
            except (OSError, ValueError, AttributeError):
                metadata = {}
        values = {key: metadata.get(key) or 0 for key in METRIC_KEYS}
        return {
            "word_count": values["word_count"],
            "character_count": values["text_length"],
            "pages_count": values["total_pages"],
            "section_extraction_percentage": values["section_extraction_percentage"],
        }
