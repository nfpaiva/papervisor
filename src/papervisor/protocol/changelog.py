"""The protocol's change log: one entry per new version, in the review folder (#63).

``protocol_changes.yaml`` sits next to ``runs/`` and ``corpus.jsonl``. Each
entry says which version followed which, when, why (a line the person
wrote) and what changed. The protocol file itself holds no history: it
stays the definition of the search.
"""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import yaml

from ..dedupe.corpus import atomic_write
from ..locking import file_lock

CHANGES_FILE = "protocol_changes.yaml"


@dataclass
class Change:
    """One new version of the protocol: why, and what changed."""

    version: str
    from_version: str
    at: str
    reason: str
    by: str = ""
    changes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """The entry as written to the file."""
        return {
            "version": self.version,
            "from_version": self.from_version,
            "at": self.at,
            "by": self.by,
            "reason": self.reason,
            "changes": list(self.changes),
        }


def new_change(
    version: str,
    from_version: str,
    reason: str,
    changes: List[str],
    by: str,
    now: datetime,
) -> Change:
    """An entry made at ``now``; ``by`` names the command or page."""
    return Change(
        version=version,
        from_version=from_version,
        at=now.isoformat(timespec="seconds"),
        reason=" ".join(reason.split()),
        by=by,
        changes=list(changes),
    )


def read_changes(out_dir: Path) -> List[Change]:
    """The log's entries, oldest first; none if there is no log yet.

    Raises:
        ValueError: if the file is not a list of entries.
    """
    path = Path(out_dir) / CHANGES_FILE
    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if data is None:  # an empty file
        return []
    if not isinstance(data, list) or not all(isinstance(e, dict) for e in data):
        raise ValueError(f"{path}: must be a list of changes")
    return [_change(entry, path) for entry in data]


def _change(entry: Dict[str, Any], path: Path) -> Change:
    """One entry of the file, checked."""
    lines = entry.get("changes")
    if lines is None:
        lines = []
    if not isinstance(lines, list):
        raise ValueError(f"{path}: the 'changes' of an entry must be a list")
    return Change(
        version=str(entry.get("version", "")),
        from_version=str(entry.get("from_version", "")),
        at=str(entry.get("at", "")),
        reason=str(entry.get("reason", "")),
        by=str(entry.get("by", "")),
        changes=[str(line) for line in lines],
    )


def append_change(out_dir: Path, change: Change) -> Path:
    """Add ``change`` at the end of the log; return the log's path.

    Raises:
        ValueError: if the log there is cannot be read.
        OSError: if it cannot be written.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / CHANGES_FILE
    path.touch(exist_ok=True)
    with file_lock(path):
        entries = [entry.to_dict() for entry in read_changes(out_dir)]
        entries.append(change.to_dict())
        with atomic_write(path) as handle:
            yaml.safe_dump(
                entries, handle, sort_keys=False, allow_unicode=True, width=4096
            )
    return path
