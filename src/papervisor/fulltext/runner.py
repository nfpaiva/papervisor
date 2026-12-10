"""Getting a record's full text: find it, download or take an upload, extract.

The network work and the extraction happen without the corpus lock; only
putting the files in place and setting the record's fields takes it (see
:func:`.files.update_record`), so a long bulk run never blocks the web UI
or other commands for more than a write.
"""

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

import requests

from ..corpus.decisions import record_index
from ..corpus.screening import BORDERLINE, INCLUDE, TITLE_ABSTRACT, effective_decisions
from .fetch import Fetcher, NotAPDF, extract_text, looks_like_pdf
from .files import (
    EXTRACTED,
    NOT_FOUND,
    NOT_RETRIEVED,
    RETRIEVED,
    UPLOAD,
    FulltextError,
    pdf_relpath,
    resolve_inside,
    staging_file,
    text_relpath,
    update_record,
)
from .locate import Locator

SOUGHT = "sought"
ALL = "all"
SELECTIONS = (SOUGHT, ALL)
MISSING = (NOT_FOUND, NOT_RETRIEVED)


@dataclass
class Outcome:
    """What one record's attempt gave."""

    record_id: str
    status: str
    source: Optional[str] = None
    error: Optional[str] = None
    pages: Optional[int] = None
    tried: List[str] = field(default_factory=list)


@dataclass
class Staged:
    """One attempt's PDF, read and checked, not yet in place."""

    pdf: Path
    text: str
    pages: int
    source: str
    error: Optional[str] = None


class Retriever:
    """Gets full texts for one review's records and records them.

    Each attempt downloads and extracts into private staged files, outside
    any lock; only then, under the corpus lock, the PDF, its text and the
    record's fields are put in place together.
    """

    def __init__(
        self,
        out_dir: Path,
        protocol_id: str,
        env: Mapping[str, str],
        locator: Optional[Locator] = None,
        fetcher: Optional[Fetcher] = None,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        """Write under ``out_dir``; ``env`` holds API keys and the contact."""
        self.out_dir = Path(out_dir)
        self.protocol_id = protocol_id
        self.locator = locator or Locator(env)
        self.fetcher = fetcher or Fetcher()
        self.now = now

    def fetch(self, record: Mapping[str, Any]) -> Outcome:
        """Find and download a record's PDF, then extract its text.

        A record that already has a PDF keeps it if this attempt finds none.
        """
        tried: List[str] = []
        errors: List[str] = []
        for url in self.locator.candidates(record):
            tried.append(url)
            try:
                staged = self._stage(self.fetcher.pdf(url), url)
            except (NotAPDF, requests.RequestException) as exc:
                errors.append(f"{url}: {_reason(exc)}")
                continue
            outcome = self._publish(record, staged)
            outcome.tried = tried
            return outcome
        status = NOT_RETRIEVED if tried else NOT_FOUND
        error = "; ".join(errors) if errors else "no link to a PDF was found"
        failure = {"fulltext_status": status, "fulltext_error": error}
        out_dir = self.out_dir

        def unless_found_meanwhile(now: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            """Record the failure, unless the record has a PDF by now."""
            has_pdf = resolve_inside(out_dir, now.get("fulltext_path"))
            return None if has_pdf else failure

        self._update(record, unless_found_meanwhile)
        return Outcome(record["record_id"], status, error=error, tried=tried)

    def from_url(self, record: Mapping[str, Any], url: str) -> Outcome:
        """Download a PDF from a URL a person gave; raise FulltextError if not."""
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            raise FulltextError("give an http:// or https:// link to a PDF")
        try:
            staged = self._stage(self.fetcher.pdf(url), url)
        except (NotAPDF, requests.RequestException) as exc:
            raise FulltextError(f"{url}: {_reason(exc)}") from exc
        return self._publish(record, staged)

    def from_upload(self, record: Mapping[str, Any], content: bytes) -> Outcome:
        """Keep an uploaded PDF; raise FulltextError if it is not a usable one."""
        limit = self.fetcher.max_bytes
        if len(content) > limit:
            raise FulltextError(f"the file is larger than {limit // 2**20} MB")
        if not looks_like_pdf(content):
            raise FulltextError("the file is not a PDF")
        try:
            staged = self._stage(content, UPLOAD)
        except NotAPDF as exc:
            raise FulltextError(str(exc)) from exc
        return self._publish(record, staged)

    def _stage(self, content: bytes, source: str) -> Staged:
        """Write a PDF to a private file and read it; NotAPDF if unreadable.

        A PDF that cannot be opened is refused, so it never replaces a good
        one and the search goes on; one that opens without text (a scan) is
        kept.
        """
        pdf = staging_file(self.out_dir, ".pdf")
        pdf.write_bytes(content)
        try:
            text, pages = extract_text(pdf)
        except ValueError as exc:
            pdf.unlink(missing_ok=True)
            raise NotAPDF(f"unreadable PDF ({exc})") from exc
        error = None if text.strip() else "no text in the PDF (a scan?)"
        return Staged(pdf, text if text.strip() else "", pages, source, error)

    def _publish(self, record: Mapping[str, Any], staged: Staged) -> Outcome:
        """Put a staged PDF and its text in place and set the fields, together."""
        record_id = str(record["record_id"])
        pdf_rel, text_rel = pdf_relpath(record_id), text_relpath(record_id)
        status = EXTRACTED if staged.text else RETRIEVED
        out_dir = self.out_dir

        def put_in_place(_: Dict[str, Any]) -> Dict[str, Any]:
            """Move the files in, under the lock, and return the fields."""
            os.replace(staged.pdf, out_dir / pdf_rel)
            if staged.text:
                text_file = staging_file(out_dir, ".txt")
                text_file.write_text(staged.text, encoding="utf-8")
                os.replace(text_file, out_dir / text_rel)
            else:
                (out_dir / text_rel).unlink(missing_ok=True)  # an older text
            return {
                "fulltext_status": status,
                "fulltext_path": pdf_rel,
                "fulltext_text_path": text_rel if staged.text else None,
                "fulltext_source": staged.source,
                "fulltext_error": staged.error,
            }

        try:
            self._update(record, put_in_place)
        finally:
            staged.pdf.unlink(missing_ok=True)  # still there if it failed
        return Outcome(
            record_id,
            status,
            source=staged.source,
            error=staged.error,
            pages=staged.pages,
        )

    def _update(
        self,
        record: Mapping[str, Any],
        change: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
    ) -> None:
        """Change the record's full-text fields in the corpus, under its lock."""
        update_record(
            self.out_dir,
            self.protocol_id,
            str(record["record_id"]),
            change,
            self.now() if self.now else None,
        )


def select(
    records: List[Dict[str, Any]],
    which: str = SOUGHT,
    record_ids: Iterable[str] = (),
    retry: bool = False,
    out_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """The records to fetch: named ones, or those sought (or all) without a PDF.

    ``sought`` means included or borderline at title/abstract, as in PRISMA's
    "reports sought". Records whose PDF is already there are skipped, and
    so are records last found missing, unless ``retry``. Named records are
    always taken, whatever they hold.
    """
    ids = list(record_ids)
    if ids:
        index = record_index(records)
        missing = [rid for rid in ids if rid not in index]
        if missing:
            raise FulltextError(f"not in the corpus: {', '.join(missing)}")
        return [records[index[rid]] for rid in dict.fromkeys(ids)]
    chosen = []
    for record in records:
        if which == SOUGHT and not _sought(record):
            continue
        if out_dir is not None and resolve_inside(out_dir, record.get("fulltext_path")):
            continue
        if record.get("fulltext_status") in MISSING and not retry:
            continue
        chosen.append(record)
    return chosen


def _sought(record: Dict[str, Any]) -> bool:
    """Included or borderline at title/abstract (PRISMA's reports sought)."""
    decision = effective_decisions(record).get(TITLE_ABSTRACT, {}).get("decision")
    return decision in (INCLUDE, BORDERLINE)


def _reason(exc: Exception) -> str:
    """A short reason for a failed download, without the exception's URL."""
    if isinstance(exc, NotAPDF):
        return str(exc)
    return type(exc).__name__  # request errors repeat the URL, maybe a key
