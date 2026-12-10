"""Getting a record's full text: find it, download or take an upload, extract.

The network work happens without the corpus lock; only setting the
record's fields takes it (see :func:`.files.set_fields`), so a long bulk
run never blocks the web UI or other commands for more than a write.
"""

import os
import tempfile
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
    set_fields,
    text_relpath,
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


class Retriever:
    """Gets full texts for one review's records and records them."""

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
                content = self.fetcher.pdf(url)
            except (NotAPDF, requests.RequestException) as exc:
                errors.append(f"{url}: {_reason(exc)}")
                continue
            outcome = self._store(record, content, url)
            outcome.tried = tried
            return outcome
        status = NOT_RETRIEVED if tried else NOT_FOUND
        error = "; ".join(errors) if errors else "no link to a PDF was found"
        if not resolve_inside(self.out_dir, record.get("fulltext_path")):
            self._set(record, {"fulltext_status": status, "fulltext_error": error})
        return Outcome(record["record_id"], status, error=error, tried=tried)

    def from_url(self, record: Mapping[str, Any], url: str) -> Outcome:
        """Download a PDF from a URL a person gave; raise FulltextError if not."""
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            raise FulltextError("give an http:// or https:// link to a PDF")
        try:
            content = self.fetcher.pdf(url)
        except (NotAPDF, requests.RequestException) as exc:
            raise FulltextError(f"{url}: {_reason(exc)}") from exc
        return self._store(record, content, url)

    def from_upload(self, record: Mapping[str, Any], content: bytes) -> Outcome:
        """Keep an uploaded PDF; raise FulltextError if it is not one."""
        if not looks_like_pdf(content):
            raise FulltextError("the file is not a PDF")
        return self._store(record, content, UPLOAD)

    def _store(self, record: Mapping[str, Any], content: bytes, source: str) -> Outcome:
        """Save the PDF, extract its text and set the record's fields."""
        record_id = str(record["record_id"])
        pdf_rel, text_rel = pdf_relpath(record_id), text_relpath(record_id)
        _write_atomic(self.out_dir / pdf_rel, content)
        fields: Dict[str, Any] = {
            "fulltext_path": pdf_rel,
            "fulltext_source": source,
            "fulltext_text_path": None,
            "fulltext_error": None,
        }
        pages = None
        try:
            text, pages = extract_text(self.out_dir / pdf_rel)
        except ValueError as exc:
            text, fields["fulltext_error"] = "", str(exc)
        if text.strip():
            _write_atomic(self.out_dir / text_rel, text.encode("utf-8"))
            fields.update(fulltext_status=EXTRACTED, fulltext_text_path=text_rel)
        else:
            fields["fulltext_status"] = RETRIEVED
            fields["fulltext_error"] = fields["fulltext_error"] or (
                "no text in the PDF (a scan?)"
            )
        self._set(record, fields)
        return Outcome(
            record_id,
            fields["fulltext_status"],
            source=source,
            error=fields["fulltext_error"],
            pages=pages,
        )

    def _set(self, record: Mapping[str, Any], fields: Dict[str, Any]) -> None:
        """Set the record's full-text fields in the corpus."""
        set_fields(
            self.out_dir,
            self.protocol_id,
            str(record["record_id"]),
            fields,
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


def _write_atomic(path: Path, content: bytes) -> None:
    """Write bytes through a temporary file and a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
