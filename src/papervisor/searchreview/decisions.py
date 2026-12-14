"""Which suggestions the person adopted: the decisions file.

Next to each review report, ``search_review_{date}.decisions.yaml`` lists
every suggestion as ``pending``. The person marks each one ``accepted`` or
``rejected`` (with a note if they like), edits the protocol themselves and
raises its version. :func:`summarize` then counts the decisions and writes
the sentence for the methods section.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping

import yaml

from ..dedupe.corpus import atomic_write
from .schema import Suggestion

PENDING, ACCEPTED, REJECTED = "pending", "accepted", "rejected"
DECISIONS = (PENDING, ACCEPTED, REJECTED)
HEADER = """\
# Decide each suggestion of the search review: set decision to accepted or
# rejected (a note is optional). Edit protocol.yaml yourself for the ones you
# accept, and raise its version. Then:
#   papervisor protocol review-summary --decisions {name}
"""


class DecisionsError(ValueError):
    """The decisions file is not valid; the message says why."""


@dataclass
class DecisionSummary:
    """How many suggestions were adopted, and the methods sentence."""

    total: int
    accepted: List[str] = field(default_factory=list)
    rejected: List[str] = field(default_factory=list)
    pending: List[str] = field(default_factory=list)
    sentence: str = ""


def write_decisions(
    path: Path, info: Mapping[str, Any], suggestions: List[Suggestion]
) -> None:
    """Write a new decisions file, every suggestion pending."""
    data = {
        **info,
        "suggestions": {
            s.id: {"decision": PENDING, "note": "", "change": s.change}
            for s in suggestions
        },
    }
    with atomic_write(path) as handle:
        handle.write(HEADER.format(name=path.name))
        yaml.safe_dump(data, handle, sort_keys=False, allow_unicode=True, width=88)


def summarize(path: Path) -> DecisionSummary:
    """Check a decisions file and count its decisions.

    Raises:
        DecisionsError: if the file is unreadable, a decision is not one of
            pending, accepted or rejected, or its suggestions are not those
            of the review run it names.
    """
    data = _read(path)
    entries = data.get("suggestions")
    if not isinstance(entries, dict):
        raise DecisionsError(f"{path}: 'suggestions' must map each id to a decision")
    _check_ids(path, data, list(entries))
    summary = DecisionSummary(total=len(entries))
    for suggestion_id, entry in entries.items():
        decision = entry.get("decision") if isinstance(entry, dict) else None
        if decision not in DECISIONS:
            raise DecisionsError(
                f"{path}: {suggestion_id}: decision must be one of "
                f"{', '.join(DECISIONS)} (got {decision!r})"
            )
        getattr(summary, decision).append(str(suggestion_id))
    summary.sentence = methods_sentence(data, len(summary.accepted), summary.total)
    return summary


def methods_sentence(data: Mapping[str, Any], adopted: int, total: int) -> str:
    """The sentence for the methods section."""
    protocol = data.get("protocol") or {}
    return (
        f"The search strategy (protocol {protocol.get('id')} version "
        f"{protocol.get('version')}) was checked against the PRESS checklist "
        f"with the help of {data.get('model')} on {data.get('date')}; "
        f"{adopted} of {total} suggestions were adopted."
    )


def _read(path: Path) -> Dict[str, Any]:
    """The decisions file as a mapping."""
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise DecisionsError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise DecisionsError(f"{path}: not a decisions file")
    return data


def _check_ids(path: Path, data: Mapping[str, Any], ids: List[str]) -> None:
    """The ids must be the review run's, when its run.json is at hand."""
    run_json = (
        Path(path).resolve().parent.parent / "runs" / str(data.get("run")) / "run.json"
    )
    if not run_json.is_file():
        return
    run = json.loads(run_json.read_text(encoding="utf-8"))
    expected = [s["id"] for s in run.get("suggestions") or []]
    if sorted(map(str, ids)) != sorted(expected):
        missing = sorted(set(expected) - set(map(str, ids)))
        unknown = sorted(set(map(str, ids)) - set(expected))
        raise DecisionsError(
            f"{path}: suggestions differ from run {data.get('run')}: "
            f"missing {missing or 'none'}, unknown {unknown or 'none'}"
        )
