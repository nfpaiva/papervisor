"""
Download management business logic for Papervisor web app (refactored).
"""

import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set

import pandas as pd
import requests

from papervisor.web.services.download_progress_service import DOWNLOAD_PROGRESS
from papervisor.web.utils import get_downloaded_files_with_source, get_paper_urls

CONSOLIDATED_CSV = "consolidated_papers.csv"
SUCCESS_STATUS = "Downloaded"
FAILED_STATUS = "Failed"
PENDING_STATUS = "Pending"
NO_URL_ERROR = "No valid PDF URL found"
DOWNLOAD_MODES = ("all", "failed", "missing")

_CSV_LOCKS: Dict[str, threading.Lock] = {}
_CSV_LOCKS_GUARD = threading.Lock()


def clean_str(value: Any) -> str:
    """Return ``value`` as a stripped string, mapping None/NaN to ''."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def format_paper_id(value: Any) -> Optional[str]:
    """Normalise a paper ID read from CSV (10, 10.0, '10') to '10'; None if empty."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = clean_str(value)
    return text or None


def is_success_status(value: Any) -> bool:
    """Return True for a persisted successful automatic-download status."""
    return clean_str(value).lower() in {"downloaded", "success"}


def _parse_bool(value: Any) -> bool:
    """Parse a bool that may have been round-tripped through CSV."""
    if isinstance(value, bool):
        return value
    return clean_str(value).lower() in {"true", "1", "1.0", "yes"}


def progressing_mask(papers_df: pd.DataFrame) -> "pd.Series[bool]":
    """Return which rows progress past duplicate review.

    Uses ``will_progress`` when it holds at least one non-empty value;
    otherwise every row progresses.
    """
    if "will_progress" in papers_df.columns:
        column = papers_df["will_progress"]
        if column.map(clean_str).ne("").any():
            return column.map(_parse_bool).astype(bool)
    return pd.Series(True, index=papers_df.index, dtype=bool)


def select_progressing_papers(papers_df: pd.DataFrame) -> pd.DataFrame:
    """Return a copy of the rows that progress past duplicate review."""
    return papers_df[progressing_mask(papers_df)].copy()


def split_source_queries(value: Any) -> List[str]:
    """Split a ``source_queries`` cell ('q1,q2' or 'q1; q2') into query IDs."""
    return [q for q in re.split(r"[,;\s]+", clean_str(value)) if q]


def csv_lock(csv_path: Path) -> threading.Lock:
    """Return the process-wide lock guarding read-modify-write of ``csv_path``."""
    key = str(Path(csv_path).resolve())
    with _CSV_LOCKS_GUARD:
        return _CSV_LOCKS.setdefault(key, threading.Lock())


def _row_mask(
    papers_df: pd.DataFrame, paper_id: Optional[str], row_idx: Any
) -> "pd.Series[bool]":
    """Locate a paper by its ``paper_id`` column, else by its row index."""
    if paper_id is not None and "paper_id" in papers_df.columns:
        return papers_df["paper_id"].map(format_paper_id) == paper_id
    return pd.Series(papers_df.index == row_idx, index=papers_df.index)


def _set_fields(
    papers_df: pd.DataFrame, mask: "pd.Series[bool]", fields: Dict[str, Any]
) -> None:
    """Assign ``fields`` on the masked rows, widening column dtypes as needed."""
    for column, value in fields.items():
        if column not in papers_df.columns:
            papers_df[column] = ""
        papers_df[column] = papers_df[column].astype(object)
        papers_df.loc[mask, column] = value


def update_csv_row(
    csv_path: Path, paper_id: Optional[str], row_idx: Any, fields: Dict[str, Any]
) -> bool:
    """Update one paper's fields in the latest CSV on disk, under its lock.

    Returns False (and writes nothing) when the paper is not found.
    """
    with csv_lock(csv_path):
        papers_df = pd.read_csv(csv_path)
        mask = _row_mask(papers_df, paper_id, row_idx)
        if not mask.any():
            return False
        _set_fields(papers_df, mask, fields)
        papers_df.to_csv(csv_path, index=False)
        return True


def local_pdf_ids(project_path: Path) -> Set[str]:
    """Return paper IDs that have a PDF in ``pdfs/automatic`` or ``pdfs/manual``."""
    files = get_downloaded_files_with_source(project_path)
    return {info["filename"].split("_", 1)[0] for info in files}


def _result_fields(result: Dict[str, Any]) -> Dict[str, Any]:
    """Map a download result to the CSV columns it updates."""
    if result["status"] == "success":
        file_path = result.get("file_path") or ""
        return {
            "auto_download_status": SUCCESS_STATUS,
            "auto_download_message": "",
            "available_url": file_path,
            "downloaded_file": Path(file_path).name if file_path else "",
        }
    return {
        "auto_download_status": FAILED_STATUS,
        "auto_download_message": result.get("error", ""),
        "available_url": "",
        "downloaded_file": "",
    }


_RESET_FIELDS = {
    "auto_download_status": PENDING_STATUS,
    "auto_download_message": "",
    "available_url": "",
    "download_source": "",
}


@dataclass
class _DownloadJob:
    """One batch of papers to download and persist."""

    csv_path: Path
    output_dir: Path
    rows: pd.DataFrame
    label: str = "consolidated"
    progress_key: Optional[str] = None

    def cancelled(self) -> bool:
        """Return True if the job's progress entry was cancelled."""
        return self.progress_key is not None and DOWNLOAD_PROGRESS.is_cancelled(
            self.progress_key
        )


class DownloadService:
    """Download PDFs for a project and expose download state to the web UI."""

    def __init__(self, papervisor: Any, data_dir: str, delay: float = 1.0):
        """Create the service for ``data_dir``; ``delay`` is the pause between papers."""
        self.papervisor = papervisor
        self.data_dir = Path(data_dir)
        self.delay = delay

    # ------------------------------------------------------------------
    # Download management page
    # ------------------------------------------------------------------
    def get_download_data(self, project_id: str) -> Dict[str, Any]:
        """
        Returns papers, download_stats, and related info for the downloads page.
        Only lists papers that progress past duplicate review (see
        :func:`progressing_mask`).
        """
        project_path, papers_df = self._load_project_data(project_id)
        filtered_df = select_progressing_papers(papers_df)
        downloaded_files_info = get_downloaded_files_with_source(project_path)

        papers_data = self._process_papers_data(filtered_df, downloaded_files_info)

        return self._build_download_response(papers_data, papers_df)

    def project_path(self, project_id: str) -> Path:
        """Return the project's directory; raise ValueError if it is unknown."""
        current_project = self.papervisor.get_project(project_id)
        if not current_project:
            raise ValueError(f"Project '{project_id}' not found")
        return Path(self.data_dir / current_project.project_path)

    def _load_project_data(self, project_id: str) -> tuple[Path, Any]:
        """Load and validate project data."""
        project_path = self.project_path(project_id)
        consolidated_path = project_path / "pdfs" / CONSOLIDATED_CSV
        if not consolidated_path.exists():
            raise FileNotFoundError(
                "No consolidated papers file found. Please run the download process first."
            )
        papers_df = pd.read_csv(consolidated_path)
        logging.debug(
            f"Loaded consolidated_papers.csv with shape: {papers_df.shape} and columns: {list(papers_df.columns)}"
        )
        return project_path, papers_df

    def _process_papers_data(
        self, filtered_df: Any, downloaded_files_info: Any
    ) -> list[Dict[str, Any]]:
        """Process DataFrame rows into papers data."""
        papers_data = []
        downloaded_files = [info["filename"] for info in downloaded_files_info]

        for idx, paper in filtered_df.iterrows():
            if not hasattr(paper, "get") or paper.isnull().all():
                continue

            try:
                paper_data = self._extract_paper_data(
                    paper, idx, downloaded_files, downloaded_files_info
                )
                papers_data.append(paper_data)
            except Exception as e:
                logging.exception(f"[PAPER LOOP] Exception for idx={idx}: {e}")
                continue

        return papers_data

    def _extract_paper_data(
        self,
        paper: Any,
        idx: Any,
        downloaded_files: list[str],
        downloaded_files_info: Any,
    ) -> Dict[str, Any]:
        """Extract data for a single paper."""
        paper_id = format_paper_id(paper.get("paper_id")) or str(idx)

        # Basic paper info
        title = paper.get("title", paper.get("Title", "Unknown Title"))
        authors = paper.get("authors", paper.get("Authors", "Unknown Authors"))
        year = paper.get("year", paper.get("Year", "Unknown"))
        source_queries = paper.get("source_queries", "")
        doi = clean_str(paper.get("DOI", ""))

        # Download status
        filename_pattern = f"{paper_id}_"
        is_downloaded = any(f.startswith(filename_pattern) for f in downloaded_files)
        downloaded_file, download_source = self._find_downloaded_file(
            paper_id, downloaded_files_info
        )

        # URLs and status
        urls = get_paper_urls(paper) if hasattr(paper, "get") else []
        url_data = self._extract_url_data(paper)

        return {
            "paper_id": paper_id,
            "title": title,
            "authors": authors,
            "year": year,
            "source_queries": source_queries,
            "is_downloaded": is_downloaded,
            "downloaded_file": downloaded_file,
            "download_source": download_source,
            "urls": urls,
            "doi": doi,
            "has_duplicates": False,
            "duplicate_count": 0,
            "auto_download_failed": not is_downloaded and download_source is None,
            "manual_download_failed": False,
            **url_data,
        }

    def _find_downloaded_file(
        self, paper_id: str, downloaded_files_info: Any
    ) -> tuple[Any, Any]:
        """Find downloaded file and source for a paper."""
        filename_pattern = f"{paper_id}_"
        for file_info in downloaded_files_info:
            if file_info["filename"].startswith(filename_pattern):
                return file_info["filename"], file_info["source"]
        return None, None

    def _extract_url_data(self, paper: Any) -> Dict[str, str]:
        """Extract URL-related data from paper (missing CSV cells become '')."""
        auto_download_message = clean_str(paper.get("auto_download_message"))
        if len(auto_download_message) > 60:
            auto_download_message = auto_download_message[:57] + "..."

        original_url = clean_str(paper.get("FullTextURL")) or clean_str(
            paper.get("article_url")
        )
        available_url = clean_str(paper.get("available_url"))
        manual_dw_file_url = clean_str(paper.get("manual_dw_file_url"))

        return {
            "auto_download_status": clean_str(paper.get("auto_download_status")),
            "auto_download_message": auto_download_message,
            "original_url": original_url,
            "downloaded_file_url": available_url.split("/")[-1],
            "available_url": available_url,
            "manual_dw_file_url": manual_dw_file_url.split("/")[-1],
        }

    def _build_download_response(
        self, papers_data: list[Dict[str, Any]], papers_df: Any
    ) -> Dict[str, Any]:
        """Build the final response dictionary."""
        downloaded = sum(
            1 for p in papers_data if p["auto_download_status"] == SUCCESS_STATUS
        )
        return {
            "papers": papers_data,
            "download_stats": {},
            "total_papers": len(papers_data),
            "downloaded_count": downloaded,
            "manual_count": sum(1 for p in papers_data if p["manual_dw_file_url"]),
            "total_papers_in_file": len(papers_df),
            "total_after_duplicate_filter": len(papers_data),
        }

    # ------------------------------------------------------------------
    # Background downloads (web UI)
    # ------------------------------------------------------------------
    def start_background_download(self, project_id: str, mode: str) -> Dict[str, Any]:
        """Start a background download of the project's papers.

        ``mode`` selects the papers among those that progress past duplicate
        review: ``all``, ``failed`` (no successful automatic download yet) or
        ``missing`` (no usable local PDF). Only the selected rows are reset
        and updated in the consolidated CSV; manual download links are kept.
        """
        if mode not in DOWNLOAD_MODES:
            return {"error": f"Unknown download mode '{mode}'."}
        try:
            project_path = self.project_path(project_id)
        except ValueError as e:
            return {"error": str(e)}
        csv_path = project_path / "pdfs" / CONSOLIDATED_CSV
        if not csv_path.exists():
            return {
                "error": "No consolidated papers file found. Please run the download process first."
            }
        if not DOWNLOAD_PROGRESS.start(project_id, 0):
            return {"error": "A download is already running for this project."}
        return self._launch(project_id, project_path, csv_path, mode)

    def _launch(
        self, project_id: str, project_path: Path, csv_path: Path, mode: str
    ) -> Dict[str, Any]:
        """Select and reset the papers, then run the job on a daemon thread."""
        try:
            rows = self._prepare_rows(project_path, csv_path, mode)
        except Exception as e:
            DOWNLOAD_PROGRESS.finish(project_id, str(e))
            return {"error": f"Could not start download: {e}"}
        DOWNLOAD_PROGRESS.set_total(project_id, len(rows))
        output_dir = project_path / "pdfs" / "automatic"
        output_dir.mkdir(parents=True, exist_ok=True)
        job = _DownloadJob(csv_path, output_dir, rows, progress_key=project_id)
        threading.Thread(target=self._run_job, args=(job,), daemon=True).start()
        return {"status": "started", "project_id": project_id, "count": len(rows)}

    def _prepare_rows(
        self, project_path: Path, csv_path: Path, mode: str
    ) -> pd.DataFrame:
        """Pick the rows for ``mode`` and mark them Pending in the CSV."""
        with csv_lock(csv_path):
            papers_df = pd.read_csv(csv_path)
            mask = progressing_mask(papers_df) & self._mode_mask(
                papers_df, project_path, mode
            )
            if mask.any():
                _set_fields(papers_df, mask, _RESET_FIELDS)
                papers_df.to_csv(csv_path, index=False)
            return papers_df[mask].copy()

    def _mode_mask(
        self, papers_df: pd.DataFrame, project_path: Path, mode: str
    ) -> "pd.Series[bool]":
        """Return the rows selected by ``mode`` (before duplicate filtering)."""
        if mode == "failed":
            status = papers_df.get("auto_download_status")
            if status is None:
                return pd.Series(True, index=papers_df.index, dtype=bool)
            return ~status.map(is_success_status).astype(bool)
        if mode == "missing":
            have_pdf = local_pdf_ids(project_path)
            ids = self._row_ids(papers_df)
            return ~ids.isin(have_pdf)
        return pd.Series(True, index=papers_df.index, dtype=bool)

    @staticmethod
    def _row_ids(papers_df: pd.DataFrame) -> "pd.Series[str]":
        """Return each row's paper ID (the ``paper_id`` column, else the index)."""
        if "paper_id" in papers_df.columns:
            ids = papers_df["paper_id"].map(format_paper_id)
            fallback = pd.Series(papers_df.index.astype(str), index=papers_df.index)
            return ids.fillna(fallback).astype(str)
        return pd.Series(papers_df.index.astype(str), index=papers_df.index)

    def _run_job(self, job: _DownloadJob) -> None:
        """Thread entry point: download the job's papers, then mark it finished."""
        error = ""
        try:
            self._download_rows(job)
        except Exception as e:  # keep the progress entry consistent
            logging.exception(f"Background download failed: {e}")
            error = str(e)
        finally:
            if job.progress_key is not None:
                DOWNLOAD_PROGRESS.finish(job.progress_key, error)

    def _download_rows(self, job: _DownloadJob) -> List[Dict[str, Any]]:
        """Download each selected row, persisting each result as it completes."""
        results = []
        for row_idx, row in job.rows.iterrows():
            if job.cancelled():
                logging.info("Download cancelled by user")
                break
            results.append(self._process_row(job, row_idx, row.to_dict()))
        return results

    def _process_row(
        self, job: _DownloadJob, row_idx: Any, paper: Dict[Any, Any]
    ) -> Dict[str, Any]:
        """Download one paper and merge its result into the CSV on disk."""
        if job.progress_key is not None:
            DOWNLOAD_PROGRESS.set_current(
                job.progress_key, clean_str(paper.get("title"))
            )
        result = self._safe_download(paper, job.output_dir, job.label, row_idx)
        update_csv_row(
            job.csv_path,
            format_paper_id(paper.get("paper_id")),
            row_idx,
            _result_fields(result),
        )
        if job.progress_key is not None:
            DOWNLOAD_PROGRESS.record(job.progress_key, result["status"] == "success")
        if self.delay > 0:
            time.sleep(self.delay)  # polite delay between papers
        return result

    def _safe_download(
        self, paper: Dict[Any, Any], output_dir: Path, label: str, row_idx: Any
    ) -> Dict[str, Any]:
        """Run :meth:`_download_paper_pdf`, turning exceptions into failures."""
        try:
            return self._download_paper_pdf(paper, output_dir, label, row_idx)
        except Exception as e:
            return {
                **self._result_base(paper, row_idx),
                "status": "failed",
                "error": str(e),
                "file_path": None,
            }

    # ------------------------------------------------------------------
    # Synchronous downloads (CLI / Papervisor API)
    # ------------------------------------------------------------------
    def download_query_pdfs(
        self,
        project_path: Path,
        query_id: str,
        papers_df: pd.DataFrame,
        max_downloads: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Download PDFs for all papers in a query result."""
        query_auto_dir = project_path / "pdfs" / "automatic" / query_id
        query_auto_dir.mkdir(parents=True, exist_ok=True)
        results = []
        papers_to_process = (
            papers_df.head(max_downloads) if max_downloads else papers_df
        )
        for idx, paper in papers_to_process.iterrows():
            # The row index is the fallback file ID when there is no ID column.
            result = self._safe_download(paper.to_dict(), query_auto_dir, query_id, idx)
            results.append(result)
            if self.delay > 0:
                time.sleep(self.delay)
        return results

    def download_project_pdfs(
        self,
        project_path: Path,
        project_id: str,
        query_ids: List[str],
        papers_data: Dict[str, pd.DataFrame],
        max_downloads: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Download PDFs for all queries in a project."""
        all_results = {}
        for query_id, df in papers_data.items():
            try:
                results = self.download_query_pdfs(
                    project_path, query_id, df, max_downloads
                )
                all_results[query_id] = results
            except Exception:
                all_results[query_id] = []
        return all_results

    def download_consolidated_pdfs(
        self,
        project_path: Path,
        project_id: str,
        consolidated_df: pd.DataFrame,
        max_downloads: Optional[int] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Download the progressing papers of the consolidated CSV.

        Each result is merged into ``pdfs/consolidated_papers.csv`` as it
        completes. Results are returned grouped by source query.
        """
        output_dir = project_path / "pdfs" / "automatic"
        output_dir.mkdir(parents=True, exist_ok=True)
        rows = select_progressing_papers(consolidated_df)
        if max_downloads:
            rows = rows.head(max_downloads)
        job = _DownloadJob(project_path / "pdfs" / CONSOLIDATED_CSV, output_dir, rows)
        results = self._download_rows(job)
        return self._organize_results_by_source_queries(results)

    @staticmethod
    def _organize_results_by_source_queries(
        results: List[Dict[str, Any]],
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Group results by each paper's source queries ('consolidated' if none)."""
        by_query: Dict[str, List[Dict[str, Any]]] = {}
        for result in results:
            for query_id in split_source_queries(result.get("source_queries")) or [
                "consolidated"
            ]:
                by_query.setdefault(query_id, []).append(result)
        return by_query

    # ------------------------------------------------------------------
    # Statistics
    # ------------------------------------------------------------------
    def compute_download_statistics(
        self, project_path: Path, query_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Summarise download state from the consolidated CSV and local PDFs.

        With ``query_id`` returns that query's summary; otherwise the project
        summary (top level and under ``summary``) plus ``by_query``.
        """
        csv_path = project_path / "pdfs" / CONSOLIDATED_CSV
        if not csv_path.exists():
            return _empty_stats() if query_id else _project_stats({}, {})
        papers_df = select_progressing_papers(pd.read_csv(csv_path))
        categories = self._categorise(papers_df, project_path)
        queries = [
            split_source_queries(q) for q in _column(papers_df, "source_queries")
        ]
        if query_id:
            return _summarise(c for c, q in zip(categories, queries) if query_id in q)
        return _project_stats(_summarise(categories), _by_query(categories, queries))

    def _categorise(self, papers_df: pd.DataFrame, project_path: Path) -> List[str]:
        """Return each paper's statistics bucket (see :func:`_classify`)."""
        have_pdf = local_pdf_ids(project_path)
        ids = self._row_ids(papers_df)
        return [
            _classify(row, paper_id in have_pdf)
            for paper_id, (_, row) in zip(ids, papers_df.iterrows())
        ]

    def resolve_pdf_url(self, paper: Dict[str, Any]) -> Optional[str]:
        """
        Try to resolve a PDF URL for a paper using OA APIs and publisher heuristics.
        Returns a valid PDF URL string or None if not found.
        """
        doi = self._extract_doi(paper)

        # Try open access APIs first
        if doi:
            url = self._try_unpaywall(doi)
            if url:
                return url
            url = self._try_openalex(doi)
            if url:
                return url
            url = self._try_semantic_scholar(doi)
            if url:
                return url

        # Try publisher heuristics
        url = self._try_publisher_heuristics(paper)
        if url:
            return url

        # Fallback to existing PDF URLs
        return self._try_fallback_urls(paper)

    def _extract_doi(self, paper: Dict[str, Any]) -> Optional[str]:
        """Extract and normalize DOI from paper data."""
        doi = paper.get("DOI") or paper.get("doi")
        if doi and isinstance(doi, str):
            doi = doi.strip().lower()
            if doi.startswith("http"):
                doi = doi.split("doi.org/")[-1]
            return str(doi)
        return None

    def _try_unpaywall(self, doi: str) -> Optional[str]:
        """Try to get PDF URL from Unpaywall API."""
        try:
            r = requests.get(
                f"https://api.unpaywall.org/v2/{doi}?email=demo@papervisor.org",
                timeout=10,
            )
            if r.status_code == 200:
                data = r.json()
                unpaywall_url = data.get("best_oa_location", {}).get("url_for_pdf")
                if (
                    unpaywall_url
                    and isinstance(unpaywall_url, str)
                    and unpaywall_url.lower().endswith(".pdf")
                ):
                    return str(unpaywall_url)
        except Exception as e:
            print(f"[OA] Unpaywall error for DOI {doi}: {e}")
        return None

    def _try_openalex(self, doi: str) -> Optional[str]:
        """Try to get PDF URL from OpenAlex API."""
        try:
            r = requests.get(
                f"https://api.openalex.org/works/https://doi.org/{doi}", timeout=10
            )
            if r.status_code == 200:
                data = r.json()
                for loc in data.get("primary_location", {}), *data.get(
                    "alternate_locations", []
                ):
                    if loc and loc.get("pdf_url"):
                        openalex_url = loc["pdf_url"]
                        if isinstance(
                            openalex_url, str
                        ) and openalex_url.lower().endswith(".pdf"):
                            return str(openalex_url)
        except Exception as e:
            print(f"[OA] OpenAlex error for DOI {doi}: {e}")
        return None

    def _try_semantic_scholar(self, doi: str) -> Optional[str]:
        """Try to get PDF URL from Semantic Scholar API."""
        try:
            r = requests.get(
                f"https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}?fields=title,openAccessPdf",
                timeout=10,
            )
            if r.status_code == 200:
                data = r.json()
                semantic_url = data.get("openAccessPdf", {}).get("url")
                if (
                    semantic_url
                    and isinstance(semantic_url, str)
                    and semantic_url.lower().endswith(".pdf")
                ):
                    return str(semantic_url)
        except Exception as e:
            print(f"[OA] Semantic Scholar error for DOI {doi}: {e}")
        return None

    def _try_publisher_heuristics(self, paper: Dict[str, Any]) -> Optional[str]:
        """Try publisher-specific URL patterns."""
        article_url = paper.get("article_url") or paper.get("FullTextURL")
        if not (article_url and isinstance(article_url, str)):
            return None

        # Springer
        if "link.springer.com" in article_url and "/article/" in article_url:
            return str(article_url.replace("/article/", "/content/pdf/") + ".pdf")

        # Elsevier/ScienceDirect
        if "sciencedirect.com/science/article/pii/" in article_url:
            pii = article_url.split("pii/")[-1].split("/")[0]
            return f"https://www.sciencedirect.com/science/article/pii/{pii}/pdfft?isDTMRedir=true&download=true"

        # IEEE Xplore
        if "ieeexplore.ieee.org/document/" in article_url:
            doc_id = article_url.split("/document/")[-1].split("/")[0]
            return f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={doc_id}"

        return None

    def _try_fallback_urls(self, paper: Dict[str, Any]) -> Optional[str]:
        """Try any available URL that looks like a PDF."""
        for k in ["FullTextURL", "article_url", "available_url"]:
            url = paper.get(k)
            if url and isinstance(url, str) and url.lower().endswith(".pdf"):
                return str(url)
        return None

    @staticmethod
    def _resolve_paper_id(paper: Dict[Any, Any], row_idx: Any = None) -> str:
        """Return the file ID: paper_id, then ID/id, then the row index."""
        for key in ("paper_id", "ID", "id"):
            paper_id = format_paper_id(paper.get(key))
            if paper_id is not None:
                return paper_id
        return format_paper_id(row_idx) or "unknown"

    def _result_base(self, paper: Dict[Any, Any], row_idx: Any) -> Dict[str, Any]:
        """Return the identifying fields shared by every download result."""
        return {
            "paper_id": self._resolve_paper_id(paper, row_idx),
            "title": clean_str(paper.get("title", paper.get("Title")))
            or "Unknown Title",
            "source_queries": clean_str(paper.get("source_queries")),
        }

    def _iter_candidate_urls(self, paper: Dict[str, Any]) -> Iterator[str]:
        """Yield URLs to try: the paper's own links, then a resolved PDF URL.

        Resolution (OA APIs, publisher heuristics) only runs if the direct
        links did not yield a PDF, e.g. because they are landing pages.
        """
        seen: Set[str] = set()
        for key in ("FullTextURL", "article_url", "ArticleURL"):
            url = clean_str(paper.get(key))
            if url.lower().startswith("http") and url not in seen:
                seen.add(url)
                yield url
        resolved = clean_str(self.resolve_pdf_url(paper))
        if resolved.lower().startswith("http") and resolved not in seen:
            yield resolved

    @staticmethod
    def _fetch_pdf(url: str, file_path: Path) -> Optional[str]:
        """Download ``url`` to ``file_path`` if it is a PDF; return an error or None."""
        try:
            response = requests.get(url, timeout=20)
        except Exception as e:
            return str(e)
        content_type = response.headers.get("content-type", "")
        is_pdf = content_type.startswith("application/pdf") or response.content[
            :5
        ].startswith(b"%PDF")
        if response.status_code != 200 or not is_pdf:
            return f"HTTP {response.status_code} or not a PDF"
        file_path.write_bytes(response.content)
        return None

    def _download_paper_pdf(
        self, paper: Any, output_dir: Path, query_id: str, row_idx: Any = None
    ) -> Dict[str, Any]:
        """
        Attempt to download a PDF for a paper, trying its direct links first
        and resolved PDF URLs after. The file is named ``<paper_id>_<query_id>.pdf``.
        Returns a dict with status ('success', 'failed' or 'manual_required'),
        file path and error message.
        """
        base = self._result_base(paper, row_idx)
        file_path = output_dir / f"{base['paper_id']}_{query_id}.pdf"
        error, last_url = NO_URL_ERROR, None
        for url in self._iter_candidate_urls(paper):
            logging.info(f"[DOWNLOAD] paper_id={base['paper_id']} trying {url}")
            last_url = url
            fetch_error = self._fetch_pdf(url, file_path)
            if fetch_error is None:
                return {
                    **base,
                    "status": "success",
                    "file_path": str(file_path),
                    "url": url,
                }
            error = fetch_error
        status = "manual_required" if last_url is None else "failed"
        logging.info(f"[DOWNLOAD] paper_id={base['paper_id']} {status}: {error}")
        return {
            **base,
            "status": status,
            "error": error,
            "file_path": None,
            "url": last_url,
        }


_STAT_KEYS = (
    "successful_downloads",
    "already_existed",
    "failed_downloads",
    "manual_required",
    "pending",
)


def _column(papers_df: pd.DataFrame, name: str) -> List[Any]:
    """Return a column's values, or empty strings if the column is absent."""
    if name in papers_df.columns:
        return list(papers_df[name])
    return [""] * len(papers_df)


def _classify(paper: Any, has_local_pdf: bool) -> str:
    """Return the statistics bucket for one paper."""
    if is_success_status(paper.get("auto_download_status")):
        return "successful_downloads"
    if has_local_pdf:
        return "already_existed"
    if clean_str(paper.get("auto_download_status")).lower() != "failed":
        return "pending"
    if clean_str(paper.get("auto_download_message")) == NO_URL_ERROR:
        return "manual_required"
    return "failed_downloads"


def _empty_stats() -> Dict[str, Any]:
    """Return a statistics summary with every counter at zero."""
    stats: Dict[str, Any] = {"total_papers": 0, "skipped": 0}
    stats.update({key: 0 for key in _STAT_KEYS})
    return stats


def _summarise(categories: Any) -> Dict[str, Any]:
    """Count paper categories into the CLI's statistics schema."""
    stats = _empty_stats()
    for category in categories:
        stats[category] += 1
        stats["total_papers"] += 1
    stats["skipped"] = stats["already_existed"]
    return stats


def _by_query(
    categories: List[str], queries: List[List[str]]
) -> Dict[str, Dict[str, Any]]:
    """Summarise categories per source query."""
    grouped: Dict[str, List[str]] = {}
    for category, query_list in zip(categories, queries):
        for query_id in query_list:
            grouped.setdefault(query_id, []).append(category)
    return {qid: _summarise(cats) for qid, cats in sorted(grouped.items())}


def _project_stats(
    summary: Dict[str, Any], by_query: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    """Return project statistics: summary at top level, under 'summary', plus by_query."""
    summary = summary or _empty_stats()
    return {**summary, "summary": summary, "by_query": by_query}
