"""Getting a record's full text: find it, download or take an upload, extract.

The network work and the extraction happen without the corpus lock; only
putting the files in place and setting the record's fields takes it (see
:func:`.files.update_record`), so a long bulk run never blocks the web UI
or other commands for more than a write.
"""

import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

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
    text: Optional[Path]  # None when the PDF has no text (a scan)
    pages: int
    source: Optional[str]
    error: Optional[str] = None

    def discard(self) -> None:
        """Remove the staged files that were not put in place."""
        _remove(self.pdf, self.text)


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

    def from_upload(
        self, record: Mapping[str, Any], content: bytes, source: str = UPLOAD
    ) -> Outcome:
        """Keep an uploaded PDF; raise FulltextError if it is not a usable one.

        ``source`` is recorded as ``fulltext_source``: a person's upload, or
        e.g. the file a migration took the PDF from.
        """
        limit = self.fetcher.max_bytes
        if len(content) > limit:
            raise FulltextError(f"the file is larger than {limit // 2**20} MB")
        if not looks_like_pdf(content):
            raise FulltextError("the file is not a PDF")
        try:
            staged = self._stage(content, source)
        except NotAPDF as exc:
            raise FulltextError(str(exc)) from exc
        return self._publish(record, staged)

    def reextract(self, record: Mapping[str, Any]) -> Outcome:
        """Extract the text of the record's PDF again; nothing is downloaded.

        Texts extracted before pages were marked get their page breaks this
        way. The PDF stays as it is; if another attempt replaced it after it
        was read here, nothing changes and FulltextError says so.

        The record and its PDF are read together under the corpus lock, so
        the PDF of an attempt still putting its files in place (and maybe
        about to put the old ones back) is never read; only the extraction
        runs outside it.
        """
        record_id = str(record["record_id"])
        read: Dict[str, Any] = {}

        def read_pdf(now: Dict[str, Any]) -> None:
            """Under the lock: the PDF and the fields it goes with."""
            pdf = resolve_inside(self.out_dir, now.get("fulltext_path"))
            if pdf is None:
                raise FulltextError(f"{record_id} has no PDF to extract")
            read["content"] = pdf.read_bytes()
            read["fields"] = {
                name: now.get(name)
                for name in ("fulltext_path", "fulltext_at", "fulltext_source")
            }

        self._update(record, read_pdf)  # changes nothing
        try:
            staged = self._stage(read["content"], read["fields"]["fulltext_source"])
        except NotAPDF as exc:
            raise FulltextError(str(exc)) from exc
        return self._publish(record, staged, unless_changed_from=read["fields"])

    def _stage(self, content: bytes, source: Optional[str]) -> Staged:
        """Write a PDF and its text to private files; NotAPDF if unreadable.

        A PDF that cannot be opened is refused, so it never replaces a good
        one and the search goes on; one that opens without text (a scan) is
        kept. Both files are written here, outside the lock, so nothing
        is left to write once the published pair starts to change.
        """
        staged = Staged(staging_file(self.out_dir, ".pdf"), None, 0, source)
        try:
            staged.pdf.write_bytes(content)
            try:
                text, staged.pages = extract_text(staged.pdf)
            except ValueError as exc:
                raise NotAPDF(f"unreadable PDF ({exc})") from exc
            if text.strip():
                staged.text = staging_file(self.out_dir, ".txt")
                staged.text.write_text(text, encoding="utf-8")
            else:
                staged.error = "no text in the PDF (a scan?)"
        except BaseException:
            staged.discard()
            raise
        return staged

    def _publish(
        self,
        record: Mapping[str, Any],
        staged: Staged,
        unless_changed_from: Optional[Mapping[str, Any]] = None,
    ) -> Outcome:
        """Put a staged PDF and its text in place and set the fields, together.

        Under the lock the published PDF and text are moved aside, the
        staged ones moved in, and the fields set; if any of it fails, the
        earlier pair is moved back, so the files always match the corpus.
        With ``unless_changed_from``, fields as they were when the PDF was
        read, nothing is put in place if the record no longer has them.
        """
        record_id = str(record["record_id"])
        pdf_rel, text_rel = pdf_relpath(record_id), text_relpath(record_id)
        status = EXTRACTED if staged.text else RETRIEVED
        swap = _Swap(self.out_dir)

        def put_in_place(now: Dict[str, Any]) -> Dict[str, Any]:
            """Move the files in, under the lock, and return the fields."""
            if unless_changed_from is not None and any(
                now.get(name) != value for name, value in unless_changed_from.items()
            ):
                raise FulltextError(f"{record_id}: its PDF changed meanwhile")
            swap.put(staged.pdf, pdf_rel)
            swap.put(staged.text, text_rel)  # None: an older text goes
            return {
                "fulltext_status": status,
                "fulltext_path": pdf_rel,
                "fulltext_text_path": text_rel if staged.text else None,
                "fulltext_pages": staged.pages,
                "fulltext_source": staged.source,
                "fulltext_error": staged.error,
            }

        try:
            self._update(record, put_in_place, swap.undo)
        finally:
            staged.discard()  # still there if it failed
            swap.forget()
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
        undo: Optional[Callable[[], None]] = None,
    ) -> None:
        """Change the record's full-text fields in the corpus, under its lock."""
        update_record(
            self.out_dir,
            self.protocol_id,
            str(record["record_id"]),
            change,
            self.now() if self.now else None,
            undo,
        )


class _Swap:
    """Replaces published files, keeping the old ones until it is safe.

    A published file is never missing while it is replaced: the old one is
    kept by a second name (a hard link, or a copy) and the new one renamed
    over it in one step, so the web UI can serve it at any moment.
    """

    def __init__(self, out_dir: Path) -> None:
        """Work in ``out_dir``'s full-text folder."""
        self.out_dir = out_dir
        self.placed: List[Path] = []
        self.kept: List[Tuple[Path, Path]] = []  # (old file moved aside, its place)

    def put(self, new: Optional[Path], relpath: str) -> None:
        """Keep what is at ``relpath``, then put ``new`` there (or remove it)."""
        target = self.out_dir / relpath
        if target.exists():
            self.kept.append((_keep(target, self.out_dir), target))
        if new is not None:
            os.replace(new, target)
            self.placed.append(target)
        else:
            target.unlink(missing_ok=True)  # e.g. a scan's PDF has no text

    def undo(self) -> None:
        """Put the old files back (over the new ones) and remove the rest."""
        restored = {target for _, target in self.kept}
        _remove(*(path for path in self.placed if path not in restored))
        for aside, target in self.kept:
            os.replace(aside, target)
        self.placed, self.kept = [], []

    def forget(self) -> None:
        """Drop the old files once the new ones are in the corpus."""
        _remove(*(aside for aside, _ in self.kept))


def _keep(path: Path, out_dir: Path) -> Path:
    """A second name for ``path``'s current file: a hard link, or a copy."""
    kept = staging_file(out_dir, path.suffix)
    kept.unlink()
    try:
        os.link(path, kept)
    except OSError:  # a file system without hard links
        shutil.copy2(path, kept)
    return kept


def _remove(*paths: Optional[Path]) -> None:
    """Delete files that may not exist."""
    for path in paths:
        if path is not None:
            path.unlink(missing_ok=True)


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
        positions = dict.fromkeys(index[rid] for rid in ids)  # an alias and its id
        return [records[position] for position in positions]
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


def with_pdf(
    records: List[Dict[str, Any]], out_dir: Path, record_ids: Iterable[str] = ()
) -> List[Dict[str, Any]]:
    """The records whose PDF is there: named ones, or all of them.

    These are the records ``--reextract`` extracts again; a named record
    without a PDF is an error.
    """
    ids = list(record_ids)
    chosen = select(records, record_ids=ids) if ids else records
    without = {
        str(record["record_id"])
        for record in chosen
        if not resolve_inside(out_dir, record.get("fulltext_path"))
    }
    if ids and without:
        missing = [
            str(r["record_id"]) for r in chosen if str(r["record_id"]) in without
        ]
        raise FulltextError(f"no PDF to extract: {', '.join(missing)}")
    return [r for r in chosen if str(r["record_id"]) not in without]


def _sought(record: Dict[str, Any]) -> bool:
    """Included or borderline at title/abstract (PRISMA's reports sought)."""
    decision = effective_decisions(record).get(TITLE_ABSTRACT, {}).get("decision")
    return decision in (INCLUDE, BORDERLINE)


def _reason(exc: Exception) -> str:
    """A short reason for a failed download, without the exception's URL."""
    if isinstance(exc, NotAPDF):
        return str(exc)
    return type(exc).__name__  # request errors repeat the URL, maybe a key
