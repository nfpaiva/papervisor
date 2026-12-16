"""Where full texts live, and how a record's full-text fields are set.

A record's PDF is ``{out}/fulltext/{stem}.pdf`` and its extracted text
``{out}/fulltext/{stem}.txt``, where the stem is readable from the
``record_id`` and made unique by a short hash of it. The corpus keeps paths
relative to ``--out``, so the review folder can move.

Fields on a record (the contract's two, then additions kept by dedupe like
any field another tool adds):

- ``fulltext_status``: ``extracted`` (PDF and text), ``retrieved`` (PDF
  without usable text), ``not_found`` (no link to a PDF anywhere) or
  ``not_retrieved`` (links found, none gave a PDF). The last two are PRISMA's
  "reports not retrieved".
- ``fulltext_path``: the PDF; ``fulltext_text_path``: the text, with a
  form feed (``\\f``) between two pages.
- ``fulltext_pages``: the PDF's page count. A text without it was
  extracted before pages were marked: ``papervisor fulltext --reextract``
  extracts it again.
- ``fulltext_source``: the URL the PDF came from, or ``upload``.
- ``fulltext_error``: why the last attempt failed, if it did.
- ``fulltext_at``: when the fields were last set.
"""

import hashlib
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ..corpus.decisions import record_index
from ..corpus.prisma import write_prisma
from ..dedupe.corpus import (
    CORPUS_CSV,
    CORPUS_JSONL,
    corpus_lock,
    read_jsonl,
    write_csv,
    write_jsonl,
)

FULLTEXT_DIR = "fulltext"
EXTRACTED = "extracted"
RETRIEVED = "retrieved"
NOT_FOUND = "not_found"
NOT_RETRIEVED = "not_retrieved"
STATUSES = (EXTRACTED, RETRIEVED, NOT_FOUND, NOT_RETRIEVED)
UPLOAD = "upload"
FIELDS = (
    "fulltext_status",
    "fulltext_path",
    "fulltext_text_path",
    "fulltext_pages",
    "fulltext_source",
    "fulltext_error",
    "fulltext_at",
)
_UNSAFE = re.compile(r"[^a-z0-9._-]+")


class FulltextError(ValueError):
    """A full-text operation could not be done; the message says why."""


def file_stem(record_id: str) -> str:
    """A file name for a record: readable, safe on any system, unique."""
    readable = _UNSAFE.sub("_", record_id.lower()).strip("._-")[:60] or "record"
    digest = hashlib.sha256(record_id.encode("utf-8")).hexdigest()[:10]
    return f"{readable}-{digest}"


def pdf_relpath(record_id: str) -> str:
    """Where a record's PDF goes, relative to ``--out``."""
    return f"{FULLTEXT_DIR}/{file_stem(record_id)}.pdf"


def text_relpath(record_id: str) -> str:
    """Where a record's extracted text goes, relative to ``--out``."""
    return f"{FULLTEXT_DIR}/{file_stem(record_id)}.txt"


def resolve_inside(out_dir: Path, relpath: Optional[str]) -> Optional[Path]:
    """``out_dir / relpath`` if it stays inside ``{out}/fulltext``, else None.

    Paths come from the corpus, which other tools edit: never follow one
    out of the review's full-text folder.
    """
    if not relpath:
        return None
    root = (Path(out_dir) / FULLTEXT_DIR).resolve()
    path = (Path(out_dir) / relpath).resolve()
    return path if path.is_relative_to(root) and path.is_file() else None


Change = Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]


def update_record(
    out_dir: Path,
    protocol_id: str,
    record_id: str,
    change: Change,
    now: Optional[datetime] = None,
    undo: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Change one record's full-text fields (by id or alias); return the record.

    Under the corpus lock, ``change`` gets the record as it is now and
    returns the fields to set, or None to leave it. It may also move files
    into place: they and the fields then change together, so two attempts
    on one record cannot interleave. If ``change`` or writing corpus.jsonl
    fails, ``undo`` runs, still under the lock, to put the files back.
    PRISMA is recomputed after a change.
    """
    out_dir = Path(out_dir)
    with corpus_lock(out_dir):
        if not (out_dir / CORPUS_JSONL).is_file():
            raise FulltextError(f"no corpus in {out_dir}: run 'papervisor dedupe'")
        records = read_jsonl(out_dir / CORPUS_JSONL)
        position = record_index(records).get(record_id)
        if position is None:
            raise FulltextError(f"record_id {record_id!r} is not in the corpus")
        record = records[position]
        try:
            fields = change(record)
            if fields is None:
                return record
            record.update(_stamped(fields, now))
            write_jsonl(out_dir / CORPUS_JSONL, records)  # atomic: all or nothing
        except BaseException:
            if undo is not None:
                undo()
            raise
        write_csv(out_dir / CORPUS_CSV, records)  # views of corpus.jsonl
        write_prisma(out_dir, records, protocol_id)
    return record


def _stamped(fields: Dict[str, Any], now: Optional[datetime]) -> Dict[str, Any]:
    """The fields with ``fulltext_at``; FulltextError if one is not ours."""
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    stamped = {**fields, "fulltext_at": stamp}
    unknown = sorted(set(stamped) - set(FIELDS))
    if unknown:
        raise FulltextError(f"not full-text fields: {', '.join(unknown)}")
    return stamped


def set_fields(
    out_dir: Path,
    protocol_id: str,
    record_id: str,
    fields: Dict[str, Any],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Set full-text fields on one record (by id or alias); return the record."""
    return update_record(out_dir, protocol_id, record_id, lambda _: fields, now)


def staging_file(out_dir: Path, suffix: str) -> Path:
    """A new private file in the full-text folder, for one attempt's work."""
    folder = Path(out_dir) / FULLTEXT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=folder, prefix=".staged-", suffix=suffix)
    os.close(descriptor)
    return Path(name)
