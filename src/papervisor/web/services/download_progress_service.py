"""
Shared, thread-safe download progress state and the service that reads it.

Background download workers register a job here, update its counters after
each paper and check :meth:`DownloadProgressStore.is_cancelled` between papers.
The progress API and the cancel endpoint read and update the same store.
"""

import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional


@dataclass
class DownloadProgress:
    """Progress of one project's background download job."""

    project_id: str
    total_papers: int = 0
    completed: int = 0
    failed: int = 0
    success: int = 0
    current_paper: str = ""
    is_running: bool = False
    error_message: str = ""
    start_time: float = 0.0
    cancel_requested: bool = False


class DownloadProgressStore:
    """Thread-safe registry of download jobs, keyed by project ID."""

    def __init__(self) -> None:
        """Create an empty store."""
        self._lock = threading.Lock()
        self._jobs: Dict[str, DownloadProgress] = {}

    def start(self, project_id: str, total_papers: int) -> bool:
        """Register a running job; return False if one is already running."""
        with self._lock:
            current = self._jobs.get(project_id)
            if current is not None and current.is_running:
                return False
            self._jobs[project_id] = DownloadProgress(
                project_id=project_id,
                total_papers=total_papers,
                is_running=True,
                start_time=time.time(),
            )
            return True

    def set_total(self, project_id: str, total_papers: int) -> None:
        """Set how many papers the job will process."""
        with self._lock:
            job = self._jobs.get(project_id)
            if job is not None:
                job.total_papers = total_papers

    def set_current(self, project_id: str, title: str) -> None:
        """Record the paper the worker is currently downloading."""
        with self._lock:
            job = self._jobs.get(project_id)
            if job is not None:
                job.current_paper = title

    def record(self, project_id: str, succeeded: bool) -> None:
        """Count one finished paper as a success or a failure."""
        with self._lock:
            job = self._jobs.get(project_id)
            if job is None:
                return
            job.completed += 1
            if succeeded:
                job.success += 1
            else:
                job.failed += 1

    def finish(self, project_id: str, error_message: str = "") -> None:
        """Mark the job as no longer running."""
        with self._lock:
            job = self._jobs.get(project_id)
            if job is not None:
                job.is_running = False
                job.current_paper = ""
                if error_message:
                    job.error_message = error_message

    def cancel(self, project_id: str) -> bool:
        """Ask a running job to stop; return False if none is running.

        The job stays ``is_running`` until its worker finishes the current
        paper and calls :meth:`finish`.
        """
        with self._lock:
            job = self._jobs.get(project_id)
            if job is None or not job.is_running:
                return False
            job.cancel_requested = True
            job.error_message = "Cancelled by user"
            return True

    def is_cancelled(self, project_id: str) -> bool:
        """Return True when the job was cancelled, finished or never started."""
        with self._lock:
            job = self._jobs.get(project_id)
            return job is None or job.cancel_requested or not job.is_running

    def snapshot(self, project_id: str) -> Optional[Dict[str, Any]]:
        """Return a copy of the job's progress, or None if there is none."""
        with self._lock:
            job = self._jobs.get(project_id)
            return asdict(job) if job is not None else None

    def clear(self) -> None:
        """Forget every job (used by tests)."""
        with self._lock:
            self._jobs.clear()


DOWNLOAD_PROGRESS = DownloadProgressStore()


class DownloadProgressService:
    """Read download progress for the progress API."""

    def __init__(self, papervisor: Any) -> None:
        """Keep the Papervisor instance for interface compatibility."""
        self.papervisor = papervisor

    def get_progress(self, project_id: str) -> Dict[str, Any]:
        """Return the project's current progress, or an idle placeholder."""
        progress = DOWNLOAD_PROGRESS.snapshot(project_id)
        if progress is not None:
            return progress
        return asdict(DownloadProgress(project_id=project_id))
