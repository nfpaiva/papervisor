"""PDF downloader module for automatic paper retrieval."""

from pathlib import Path
from typing import Any, Dict, List, Optional

from papervisor.web.models.download_models import PaperDownloadResult
from papervisor.web.services.download_service import DownloadService


def _to_results(results: List[Dict[str, Any]]) -> List[PaperDownloadResult]:
    """Convert DownloadService result dicts to the public result objects."""
    return [PaperDownloadResult.from_dict(result) for result in results]


class PDFDownloader:
    """
    Thin wrapper over DownloadService for the CLI and the Papervisor API.

    It keeps the public contract: downloads return PaperDownloadResult objects.
    """

    def __init__(self, project_path: Path, delay_between_requests: float = 1.0):
        """Initialize the PDF downloader.

        Args:
            project_path: Path to the literature review project
            delay_between_requests: Delay in seconds between download requests
        """
        self.project_path = project_path

        # Create required directory structure
        self._create_directories()

        self.service = DownloadService(
            None, str(project_path.parent), delay=delay_between_requests
        )

    def download_query_pdfs(
        self, query_id: str, papers_df: Any, max_downloads: Optional[int] = None
    ) -> List[PaperDownloadResult]:
        """Download PDFs for all papers in a query result.

        Args:
            query_id: Query identifier (e.g., 'q1', 'q2')
            papers_df: DataFrame with paper information
            max_downloads: Maximum number of papers to download (for testing)

        Returns:
            List of download results
        """
        return _to_results(
            self.service.download_query_pdfs(
                self.project_path, query_id, papers_df, max_downloads
            )
        )

    def download_project_pdfs(
        self,
        project_id: str,
        query_ids: Any,
        papers_data: Any,
        max_downloads: Optional[int] = None,
    ) -> Dict[str, List[PaperDownloadResult]]:
        """Download PDFs for all queries in a project.

        Args:
            project_id: Project identifier
            query_ids: List of query identifiers
            papers_data: Dictionary mapping query IDs to DataFrames
            max_downloads: Maximum number of downloads per query (for testing)

        Returns:
            Dictionary mapping query IDs to download results
        """
        results = self.service.download_project_pdfs(
            self.project_path, project_id, query_ids, papers_data, max_downloads
        )
        return {query_id: _to_results(items) for query_id, items in results.items()}

    def download_consolidated_pdfs(
        self, project_id: str, consolidated_df: Any, max_downloads: Optional[int] = None
    ) -> Dict[str, List[PaperDownloadResult]]:
        """
        Download PDFs using the consolidated CSV approach.

        This method processes the consolidated CSV that contains unique papers
        and their source queries, downloading them to a unified directory.

        Args:
            project_id: Project identifier
            consolidated_df: DataFrame with consolidated paper data
            max_downloads: Maximum number of downloads (for testing)

        Returns:
            Dictionary mapping source query IDs to download results
        """
        results = self.service.download_consolidated_pdfs(
            self.project_path, project_id, consolidated_df, max_downloads
        )
        return {query_id: _to_results(items) for query_id, items in results.items()}

    def get_download_statistics(self, query_id: Optional[str] = None) -> Dict[str, Any]:
        """Return download statistics for the project or one query."""
        return self.service.compute_download_statistics(self.project_path, query_id)

    def _create_directories(self) -> None:
        """Create required directory structure."""
        (self.project_path / "pdfs" / "automatic").mkdir(parents=True, exist_ok=True)
        (self.project_path / "pdfs" / "manual").mkdir(parents=True, exist_ok=True)
        (self.project_path / "pdfs" / "automatic" / "reports").mkdir(
            parents=True, exist_ok=True
        )
