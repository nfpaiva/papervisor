"""Which suggestions the person adopted: the decisions file.

Next to each review report, ``search_review_{date}.decisions.yaml`` lists
every suggestion as ``pending``. The person decides each one, in the
browser or by editing the file:

- ``accepted`` or ``rejected``: the whole suggestion;
- ``partial``: some of its terms. The suggestion's ``terms`` map then says
  ``accepted`` or ``rejected`` for each term (#61).

``papervisor protocol review-apply`` writes the accepted terms to the
protocol and records it under ``applied``. A suggestion papervisor cannot
apply (action ``other``) is changed by hand, and ``applied_change`` can say
what was changed. :func:`summarize` counts the decisions and writes the
sentence for the methods section.

A file written before #61 has no ``terms`` and no ``partial``; it loads as
it always did.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

import yaml

from ..dedupe.corpus import atomic_write
from ..locking import file_lock
from .schema import ADD_TERMS, REMOVE_TERMS, Suggestion

PENDING, ACCEPTED, REJECTED, PARTIAL = "pending", "accepted", "rejected", "partial"
DECISIONS = (PENDING, ACCEPTED, PARTIAL, REJECTED)
REVIEWS_DIR = "reviews"
DECISIONS_SUFFIX = ".decisions.yaml"
HEADER = """\
# Decide each suggestion of the search review, here or in the browser
# ('papervisor web', Search review). Set decision to accepted or rejected (a
# note is optional). To take only some terms of a suggestion, set decision to
# partial and each of its terms to accepted or rejected. Then:
#   papervisor protocol review-apply --decisions {name} --protocol protocol.yaml
# previews the change to the protocol's blocks; with --yes it writes it. A
# suggestion without terms is changed by hand: say what you changed in
# applied_change. For the counts and a sentence for the methods section:
#   papervisor protocol review-summary --decisions {name}
"""


class DecisionsError(ValueError):
    """The decisions file is not valid; the message says why."""


@dataclass
class Entry:
    """The decision on one suggestion.

    ``decision`` is what the file's decision and terms amount to: a
    ``partial`` with every term accepted is ``accepted``. ``terms`` maps
    each of the suggestion's terms to its decision.
    """

    id: str
    decision: str = PENDING
    note: str = ""
    change: str = ""
    terms: Dict[str, str] = field(default_factory=dict)
    applied_change: str = ""

    @property
    def accepted_terms(self) -> List[str]:
        """The terms taken, in the suggestion's order."""
        return [term for term, decision in self.terms.items() if decision == ACCEPTED]


@dataclass
class DecisionsFile:
    """A decisions file as read: its entries and the review run it belongs to.

    ``suggestions`` are the review run's, by id, when its run.json is at
    hand (else empty); ``applied`` says when and how the decisions were
    written to the protocol, once they were.
    """

    path: Path
    info: Dict[str, Any]
    entries: Dict[str, Entry]
    suggestions: Dict[str, Suggestion] = field(default_factory=dict)
    run: Dict[str, Any] = field(default_factory=dict)
    applied: Optional[Dict[str, Any]] = None

    @property
    def run_dir(self) -> Path:
        """The folder of the review run the file names."""
        return _run_dir(self.path, self.info)

    def can_apply(self, suggestion_id: str) -> bool:
        """Whether papervisor can apply the suggestion: it adds or removes terms."""
        suggestion = self.suggestions.get(suggestion_id)
        return bool(
            suggestion
            and suggestion.action in (ADD_TERMS, REMOVE_TERMS)
            and suggestion.terms
        )

    def decide(
        self,
        suggestion_id: str,
        decision: str,
        accepted_terms: Optional[List[str]] = None,
        note: str = "",
        applied_change: str = "",
    ) -> None:
        """Set one suggestion's decision.

        For a suggestion with terms, ``accepted`` with ``accepted_terms``
        takes only those: all of them is ``accepted``, some ``partial``,
        none ``rejected``. Once the decisions were applied to the protocol,
        the decision on such a suggestion is kept as applied; its note can
        still change.
        """
        entry = self.entries.get(suggestion_id)
        if entry is None:
            raise DecisionsError(f"{self.path}: no suggestion {suggestion_id!r}")
        if decision not in (PENDING, ACCEPTED, REJECTED):
            raise DecisionsError(
                f"{suggestion_id}: decision must be pending, accepted or rejected "
                f"(got {decision!r})"
            )
        entry.note = note.strip()
        if self.can_apply(suggestion_id):
            if self.applied is None:
                _decide_terms(entry, decision, accepted_terms)
            return
        entry.decision = decision
        entry.applied_change = applied_change.strip() if decision == ACCEPTED else ""

    def decided(self) -> Dict[str, Any]:
        """What the file decides: each decision and its terms, and ``applied``.

        Notes are left out. Two reads of the file that decide the same
        would change the protocol the same way.
        """
        return {
            "applied": self.applied,
            "entries": {
                entry.id: [entry.decision, dict(entry.terms)]
                for entry in self.entries.values()
            },
        }

    def save(self) -> None:
        """Write the file back, atomically."""
        data: Dict[str, Any] = {**self.info}
        data["suggestions"] = {
            entry.id: _entry_data(entry, self.can_apply(entry.id) or bool(entry.terms))
            for entry in self.entries.values()
        }
        if self.applied is not None:
            data["applied"] = self.applied
        _write(self.path, data)


@dataclass
class DecisionSummary:
    """How many suggestions were adopted, and the methods sentence."""

    total: int
    accepted: List[str] = field(default_factory=list)
    partial: List[str] = field(default_factory=list)
    rejected: List[str] = field(default_factory=list)
    pending: List[str] = field(default_factory=list)
    by_hand: Dict[str, str] = field(default_factory=dict)
    applied: Optional[Dict[str, Any]] = None
    sentence: str = ""


def write_decisions(
    path: Path, info: Mapping[str, Any], suggestions: List[Suggestion]
) -> None:
    """Write a new decisions file, every suggestion pending."""
    entries = {}
    for suggestion in suggestions:
        entry: Dict[str, Any] = {
            "decision": PENDING,
            "note": "",
            "change": suggestion.change,
        }
        if suggestion.action in (ADD_TERMS, REMOVE_TERMS) and suggestion.terms:
            entry["terms"] = {term: PENDING for term in suggestion.terms}
        entries[suggestion.id] = entry
    _write(path, {**info, "suggestions": entries})


def load_decisions(path: Path) -> DecisionsFile:
    """Read and check a decisions file.

    Raises:
        DecisionsError: if the file is unreadable, a decision is not one of
            pending, accepted, partial or rejected, a partial decision does
            not decide each term, or its suggestions are not those of the
            review run it names.
    """
    path = Path(path)
    data = _read(path)
    raw = data.get("suggestions")
    if not isinstance(raw, dict):
        raise DecisionsError(f"{path}: 'suggestions' must map each id to a decision")
    run = _run(path, data)
    suggestions = {
        str(s["id"]): _suggestion(s) for s in run.get("suggestions") or [] if "id" in s
    }
    if run:
        _check_ids(path, data, list(raw), list(suggestions))
    entries = {
        str(key): _entry(path, str(key), value, suggestions.get(str(key)))
        for key, value in raw.items()
    }
    applied = data.get("applied")
    info = {k: v for k, v in data.items() if k not in ("suggestions", "applied")}
    return DecisionsFile(
        path=path,
        info=info,
        entries=entries,
        suggestions=suggestions,
        run=run,
        applied=dict(applied) if isinstance(applied, dict) else None,
    )


def update_decisions(
    path: Path, change: Callable[[DecisionsFile], None]
) -> DecisionsFile:
    """Read a decisions file, change it and write it back, as one step.

    The file is locked meanwhile, so two saves (or a save and an apply)
    cannot lose each other's changes. Nothing is written if ``change``
    raises.

    Raises:
        DecisionsError: as :func:`load_decisions`, or from ``change``.
    """
    with file_lock(Path(path)):
        decisions = load_decisions(path)
        change(decisions)
        decisions.save()
    return decisions


def summarize(path: Path) -> DecisionSummary:
    """Check a decisions file and count its decisions.

    Raises:
        DecisionsError: as :func:`load_decisions`.
    """
    return summary_of(load_decisions(path))


def summary_of(decisions: DecisionsFile) -> DecisionSummary:
    """Count the decisions of a file already read."""
    summary = DecisionSummary(total=len(decisions.entries), applied=decisions.applied)
    for entry in decisions.entries.values():
        getattr(summary, entry.decision).append(entry.id)
        if entry.applied_change:
            summary.by_hand[entry.id] = entry.applied_change
    summary.sentence = methods_sentence(
        decisions.info, len(summary.accepted), summary.total, len(summary.partial)
    )
    return summary


def methods_sentence(
    data: Mapping[str, Any], adopted: int, total: int, partly: int = 0
) -> str:
    """The sentence for the methods section."""
    protocol = data.get("protocol") or {}
    in_part = f" in full and {partly} in part" if partly else ""
    return (
        f"The search strategy (protocol {protocol.get('id')} version "
        f"{protocol.get('version')}) was checked against the PRESS checklist "
        f"with the help of {data.get('model')} on {data.get('date')}; "
        f"{adopted} of {total} suggestions were adopted{in_part}."
    )


def find_decisions(out_dir: Path) -> List[Path]:
    """The decisions files in a review folder's ``reviews/``, newest first."""
    reviews = Path(out_dir) / REVIEWS_DIR
    found = [p for p in reviews.glob(f"*{DECISIONS_SUFFIX}") if p.is_file()]
    return sorted(found, key=_newest_first, reverse=True)


def review_name(path: Path) -> str:
    """A decisions file's review: ``search_review_2026-12-14-2``."""
    return Path(path).name[: -len(DECISIONS_SUFFIX)]


def _newest_first(path: Path) -> "tuple[str, int]":
    """Sort key: the date, then the number of the day's review (-2, -3...)."""
    parts = review_name(path).removeprefix("search_review_").split("-")
    if len(parts) == 4 and parts[3].isdigit():
        return "-".join(parts[:3]), int(parts[3])
    return "-".join(parts), 1


def _decide_terms(
    entry: Entry, decision: str, accepted_terms: Optional[List[str]]
) -> None:
    """Set a suggestion's term decisions, and the decision they amount to."""
    if decision == ACCEPTED:
        taken = set(entry.terms if accepted_terms is None else accepted_terms)
        unknown = sorted(taken - set(entry.terms))
        if unknown:
            raise DecisionsError(f"{entry.id}: not terms of the suggestion: {unknown}")
        entry.terms = {t: ACCEPTED if t in taken else REJECTED for t in entry.terms}
    else:
        entry.terms = {term: decision for term in entry.terms}
    entry.decision = _amounts_to(entry.terms, decision)


def _amounts_to(terms: Mapping[str, str], decision: str) -> str:
    """The decision a set of term decisions amounts to."""
    values = set(terms.values())
    if decision in (PENDING, REJECTED) or not terms:
        return decision
    if values == {ACCEPTED}:
        return ACCEPTED
    return PARTIAL if ACCEPTED in values else REJECTED


def _entry_data(entry: Entry, with_terms: bool) -> Dict[str, Any]:
    """One entry as the file holds it."""
    data: Dict[str, Any] = {
        "decision": entry.decision,
        "note": entry.note,
        "change": entry.change,
    }
    if with_terms:
        data["terms"] = dict(entry.terms)
    if entry.applied_change:
        data["applied_change"] = entry.applied_change
    return data


def _entry(
    path: Path, suggestion_id: str, raw: Any, suggestion: Optional[Suggestion]
) -> Entry:
    """Check one entry of the file and work out its term decisions."""
    where = f"{path}: {suggestion_id}"
    decision = raw.get("decision") if isinstance(raw, dict) else None
    if decision not in DECISIONS:
        raise DecisionsError(
            f"{where}: decision must be one of {', '.join(DECISIONS)} "
            f"(got {decision!r})"
        )
    given = raw.get("terms")
    if given is not None and not isinstance(given, dict):
        raise DecisionsError(f"{where}: 'terms' must map each term to a decision")
    given = {str(term): value for term, value in (given or {}).items()}
    known = _known_terms(suggestion, given)
    terms = _term_decisions(where, decision, given, known)
    return Entry(
        id=suggestion_id,
        decision=_amounts_to(terms, decision),
        note=str(raw.get("note") or ""),
        change=str(raw.get("change") or ""),
        terms=terms,
        applied_change=str(raw.get("applied_change") or ""),
    )


def _known_terms(
    suggestion: Optional[Suggestion], given: Mapping[str, Any]
) -> List[str]:
    """The suggestion's terms: the review run's, else those the file lists."""
    if suggestion is None:
        return list(given)
    if suggestion.action in (ADD_TERMS, REMOVE_TERMS):
        return list(suggestion.terms)
    return []


def _term_decisions(
    where: str, decision: str, given: Mapping[str, Any], known: List[str]
) -> Dict[str, str]:
    """Each known term's decision: the file's for ``partial``, else the whole's."""
    if decision != PARTIAL:
        return {term: decision for term in known}
    if not known:
        raise DecisionsError(
            f"{where}: 'partial' needs a suggestion with terms; use accepted or "
            "rejected"
        )
    unknown = sorted(set(given) - set(known))
    if unknown:
        raise DecisionsError(f"{where}: not terms of the suggestion: {unknown}")
    undecided = [t for t in known if given.get(t) not in (ACCEPTED, REJECTED)]
    if undecided:
        raise DecisionsError(
            f"{where}: 'partial' needs accepted or rejected for each term; "
            f"undecided: {undecided}"
        )
    return {term: str(given[term]) for term in known}


def _suggestion(data: Mapping[str, Any]) -> Suggestion:
    """A suggestion as run.json keeps it."""
    return Suggestion(
        id=str(data["id"]),
        heading=str(data.get("heading") or ""),
        priority=str(data.get("priority") or ""),
        target=str(data.get("target") or ""),
        change=str(data.get("change") or ""),
        reason=str(data.get("reason") or ""),
        yaml_edit=str(data.get("yaml_edit") or ""),
        action=str(data.get("action") or ""),
        block=str(data.get("block") or ""),
        terms=[str(term) for term in data.get("terms") or []],
        query_blocks=[str(block) for block in data.get("query_blocks") or []],
    )


def _write(path: Path, data: Mapping[str, Any]) -> None:
    """Write a decisions file with its header, atomically."""
    with atomic_write(path) as handle:
        handle.write(HEADER.format(name=path.name))
        yaml.safe_dump(
            dict(data), handle, sort_keys=False, allow_unicode=True, width=88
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


def _run_dir(path: Path, data: Mapping[str, Any]) -> Path:
    """The run folder a decisions file names, beside its ``reviews`` folder."""
    return Path(path).resolve().parent.parent / "runs" / str(data.get("run"))


def _run(path: Path, data: Mapping[str, Any]) -> Dict[str, Any]:
    """The review run's run.json, or {} when it is not at hand."""
    run_json = _run_dir(path, data) / "run.json"
    if not run_json.is_file():
        return {}
    try:
        run = json.loads(run_json.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise DecisionsError(f"cannot read {run_json}: {exc}") from exc
    return run if isinstance(run, dict) else {}


def _check_ids(
    path: Path, data: Mapping[str, Any], ids: List[str], expected: List[str]
) -> None:
    """The ids must be the review run's."""
    if sorted(map(str, ids)) != sorted(expected):
        missing = sorted(set(expected) - set(map(str, ids)))
        unknown = sorted(set(map(str, ids)) - set(expected))
        raise DecisionsError(
            f"{path}: suggestions differ from run {data.get('run')}: "
            f"missing {missing or 'none'}, unknown {unknown or 'none'}"
        )
