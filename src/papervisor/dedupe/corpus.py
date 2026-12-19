"""Reading search runs and the corpus, and writing corpus.jsonl / corpus.csv.

The corpus holds screening decisions written by other tools, so it is
replaced atomically: a failed write leaves the previous file intact. Every
command that reads the corpus to write it back, and the web UI, does so
holding :func:`corpus_lock`, so two writers cannot lose each other's changes.
"""

import csv
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from ..progress import RUN_READ, ProgressFn, emit
from ..runkinds import WITHOUT_RECORDS
from ..search.arxiv import arxiv_doi

CORPUS_JSONL = "corpus.jsonl"
CORPUS_CSV = "corpus.csv"
LOCK_FILE = ".corpus.lock"
# The run a record was read from, kept on run records for merging only (a
# snowballed record has no found_by to tell); never written to the corpus.
RUN_FIELD = "_run"


class DedupeError(ValueError):
    """The output directory cannot be deduplicated; the message says why."""


@dataclass
class RunRecords:
    """The records of every complete run in an output directory."""

    records: List[Dict[str, Any]] = field(default_factory=list)
    runs: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)


def load_runs(
    out_dir: Path, protocol_id: str, progress: Optional[ProgressFn] = None
) -> RunRecords:
    """Read ``runs/*/**/records.jsonl``, oldest run first.

    A run without run.json (interrupted) is skipped and listed; a run made
    from another protocol is an error, since its records do not belong here.
    ``progress`` is told of each run read.
    """
    result = RunRecords()
    foreign = []
    for run_dir in sorted((out_dir / "runs").glob("*")):
        if not run_dir.is_dir():
            continue
        run_json = run_dir / "run.json"
        if not run_json.is_file():
            result.skipped.append(run_dir.name)
            continue
        meta = json.loads(run_json.read_text(encoding="utf-8"))
        if meta.get("kind") in WITHOUT_RECORDS:
            continue
        run_protocol = (meta.get("protocol") or {}).get("id")
        if run_protocol != protocol_id:
            foreign.append(f"{run_dir.name} (protocol {run_protocol!r})")
            continue
        result.runs.append(run_dir.name)
        before = len(result.records)
        for path in sorted(run_dir.glob("*/*/records.jsonl")):
            result.records.extend(
                {**upgrade_record(r), RUN_FIELD: run_dir.name} for r in read_jsonl(path)
            )
        read = len(result.records) - before
        emit(
            progress,
            RUN_READ,
            f"Read run {run_dir.name}: {read} records",
            run=run_dir.name,
            records=read,
        )
    if foreign:
        raise DedupeError(
            f"runs from another protocol than {protocol_id!r} in {out_dir}: "
            + ", ".join(foreign)
        )
    return result


def upgrade_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Bring a record from an older run in line with what connectors now write."""
    return _upgrade_semantic_scholar(_upgrade_arxiv(record))


def _found_by(record: Dict[str, Any], source: str) -> bool:
    """Whether ``source`` found the record."""
    return any(f.get("source") == source for f in record.get("found_by") or [])


def _upgrade_semantic_scholar(record: Dict[str, Any]) -> Dict[str, Any]:
    """Flag as a preprint a Semantic Scholar paper whose only DOI is arXiv's.

    Runs made before #33 flagged such papers as published, which kept them
    from being linked to their journal version.
    """
    arxiv_id = (record.get("source_ids") or {}).get("arxiv")
    doi = str(record.get("doi") or "").lower()
    venue = str(record.get("venue") or "").lower()
    if (
        _found_by(record, "semantic_scholar")
        and arxiv_id
        and not record.get("is_preprint")
        and (not doi or doi.startswith("10.48550/arxiv."))
        and (not venue or "arxiv" in venue)
    ):
        return {**record, "is_preprint": True}
    return record


def _upgrade_arxiv(record: Dict[str, Any]) -> Dict[str, Any]:
    """Give an arXiv record from an older run arXiv's DOI, as runs now do.

    Runs made before #33 stored the published version's DOI on arXiv
    records (or none), which would merge a preprint into its journal
    article. The journal DOI becomes a ``related`` link, as the connector
    now writes it.
    """
    arxiv_id = (record.get("source_ids") or {}).get("arxiv")
    doi = record.get("doi")
    if not (_found_by(record, "arxiv") and arxiv_id) or (
        doi or ""
    ).lower() == arxiv_doi(arxiv_id):
        return record
    related = list(record.get("related") or [])
    if doi:
        related.append({"relation": "preprint_of", "doi": doi})
    return {**record, "doi": arxiv_doi(arxiv_id), "related": related}


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    """Read a JSON-lines file; a missing file is empty."""
    if not path.is_file():
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def write_corpus(out_dir: Path, records: List[Dict[str, Any]]) -> None:
    """Write corpus.jsonl and its flat view corpus.csv."""
    write_jsonl(out_dir / CORPUS_JSONL, records)
    write_csv(out_dir / CORPUS_CSV, records)


def write_jsonl(path: Path, records: List[Dict[str, Any]]) -> None:
    """Write records as JSON lines, atomically."""
    with atomic_write(path) as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def write_csv(path: Path, records: List[Dict[str, Any]]) -> None:
    """Write records as a flat CSV (one column per field), atomically."""
    columns: List[str] = []
    for record in records:
        columns.extend(name for name in record if name not in columns)
    with atomic_write(path) as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for record in records:
            writer.writerow({name: flat(record.get(name)) for name in columns})


def flat(value: Any) -> str:
    """One CSV cell: lists of text joined by '; ', other structures as JSON."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return "; ".join(value)
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


class atomic_write:
    """Write a text file through a temporary file and an atomic rename."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> Any:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, self.temp = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        self.handle = os.fdopen(descriptor, "w", encoding="utf-8", newline="")
        return self.handle

    def __exit__(self, kind: Any, *_: Any) -> None:
        self.handle.close()
        if kind is None:
            os.replace(self.temp, self.path)
        else:
            os.unlink(self.temp)


@contextmanager
def corpus_lock(out_dir: Path) -> Iterator[None]:
    """Hold the corpus's write lock while reading it and writing it back.

    An exclusive ``flock`` on ``{out}/.corpus.lock``: other processes (a
    second command, the web UI) wait for it. Nothing to lock while ``out``
    does not exist. Windows has no ``flock``, so there the lock does nothing.
    """
    out_dir = Path(out_dir)
    if not out_dir.is_dir() or sys.platform == "win32":
        yield
        return
    import fcntl

    with open(out_dir / LOCK_FILE, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
