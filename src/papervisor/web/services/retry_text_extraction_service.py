"""
Service for retrying text extraction for all papers in a project.
"""

from typing import Any, Dict

from papervisor.web.services.text_extraction_service import TextExtractionService


class RetryTextExtractionService(TextExtractionService):
    """Re-extracts every downloaded paper, including already extracted ones."""

    def retry_all_text_extraction(self, project_id: str) -> Dict[str, Any]:
        """Queue all downloaded papers for extraction, whatever their status.

        The worker is the one in ``text_extraction_service``: it writes each
        paper's final status (``success``, ``partial`` or ``failed``) to
        ``extraction_status.json``, including papers whose PDF is missing.
        """
        return self._start(project_id, reprocess_all=True)
