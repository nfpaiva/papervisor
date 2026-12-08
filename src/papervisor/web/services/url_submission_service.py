"""
Service for downloading a paper's PDF from a user-submitted URL.

The PDF is stored and recorded exactly like a manual upload (see
``pdf_upload_service``): ``pdfs/manual/<paper_id>_manual.pdf`` plus the
paper's ``manual_dw_file_url`` in ``consolidated_papers.csv``.
"""

from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlparse

import requests

from papervisor.web.services.pdf_upload_service import (
    ManualPDFError,
    looks_like_pdf,
    resolve_manual_target,
    store_manual_pdf,
)

DOWNLOAD_TIMEOUT_SECONDS = 30
MAX_PDF_BYTES = 100 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; papervisor)"}


class URLSubmissionService:
    """Download a PDF from a submitted URL and attach it to a paper."""

    def __init__(self, papervisor: Any, data_dir: str = "data") -> None:
        """Create the service for ``papervisor`` rooted at ``data_dir``."""
        self.papervisor = papervisor
        self.data_dir = Path(data_dir)

    def submit_url(self, project_id: str, paper_id: str, url: str) -> Dict[str, Any]:
        """Download ``url`` as the manual PDF of ``paper_id``.

        Returns a dict with ``status``/``filename`` on success or ``error``.
        """
        if not project_id or not paper_id or not url:
            return {"error": "Project ID, Paper ID and URL are required."}
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return {"error": "The URL must start with http:// or https://."}
        try:
            target = resolve_manual_target(
                self.papervisor, self.data_dir, project_id, paper_id
            )
            content = fetch_pdf(url)
            store_manual_pdf(target, lambda fh: fh.write(content))
        except ManualPDFError as e:
            return {"error": str(e)}
        except requests.RequestException as e:
            return {"error": f"Failed to download PDF: {e}"}
        return {
            "status": "success",
            "filename": target.filename,
            "project_id": project_id,
            "paper_id": target.paper_id,
            "url": url,
        }


def fetch_pdf(url: str) -> bytes:
    """Download ``url`` and return its bytes if they are a PDF.

    Raises:
        ManualPDFError: on a non-200 response, an oversized body or a body
            that is not a PDF.
        requests.RequestException: on network errors.
    """
    with requests.get(
        url, headers=_HEADERS, timeout=DOWNLOAD_TIMEOUT_SECONDS, stream=True
    ) as response:
        if response.status_code != 200:
            raise ManualPDFError(
                f"Failed to download PDF: HTTP {response.status_code}."
            )
        chunks = []
        total = 0
        for chunk in response.iter_content(_CHUNK_SIZE):
            total += len(chunk)
            if total > MAX_PDF_BYTES:
                raise ManualPDFError("Failed to download PDF: file is too large.")
            chunks.append(chunk)
    content = b"".join(chunks)
    if not looks_like_pdf(content):
        raise ManualPDFError("The URL did not return a PDF file.")
    return content
