"""Write a search review's accepted terms to the protocol (#61).

``papervisor protocol review-apply`` and the web UI's search review page
both go through here, in two steps:

1. :func:`plan_apply` reads the decisions and the protocol and works out
   the change: each block before and after, and the new version. Nothing is
   written. It refuses when the protocol's version or blocks changed since
   the review was made, and says what changed.
2. :func:`apply_plan`, once the person has seen the plan, keeps a copy of
   the protocol as it was in the review's run folder, writes the protocol
   (comments and key order kept) and marks the decisions as applied.

Nothing is searched: the queries then differ from their last run, until
``papervisor search`` runs again.
"""

import difflib
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..dedupe.corpus import atomic_write
from ..protocol.loader import _term_problem
from ..locking import file_lock
from ..protocol.changelog import append_change, new_change
from ..protocol.edit import EditError, check_log, next_version
from ..protocol.model import Protocol, term_key
from ..protocol.validation import ProtocolError
from ..protocol.writer import ProtocolFile, ProtocolFileError
from .decisions import (
    ACCEPTED,
    PENDING,
    DecisionsError,
    DecisionsFile,
    load_decisions,
    review_name,
)
from .schema import ADD_TERMS, OTHER, Suggestion

PROTOCOL_COPY = "protocol_before_apply.yaml"


class ApplyError(ValueError):
    """The decisions cannot be applied; the message says why."""


@dataclass
class BlockChange:
    """One block before and after, and the suggestions that changed it."""

    block: str
    before: List[str]
    after: List[str]
    added: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    suggestions: List[str] = field(default_factory=list)


@dataclass
class ApplyPlan:
    """What applying the decisions would change; nothing is written yet.

    ``notes`` say what was left out and why (a term already in its block),
    ``pending`` lists the suggestions not decided yet and ``by_hand`` the
    accepted ones papervisor cannot apply. ``token`` identifies this exact
    change to this exact file: a confirmation carries it, so that what is
    written is what was shown.
    """

    decisions: DecisionsFile
    document: ProtocolFile
    from_version: str
    to_version: str
    changes: List[BlockChange]
    text_before: str
    text_after: str
    notes: List[str] = field(default_factory=list)
    pending: List[str] = field(default_factory=list)
    by_hand: List[str] = field(default_factory=list)

    @property
    def protocol_path(self) -> Path:
        """The protocol file the plan changes."""
        return self.document.path

    @property
    def diff(self) -> str:
        """The change to the protocol file, as a unified diff."""
        name = self.protocol_path.name
        lines = difflib.unified_diff(
            self.text_before.splitlines(keepends=True),
            self.text_after.splitlines(keepends=True),
            f"{name} (version {self.from_version})",
            f"{name} (version {self.to_version})",
        )
        return "".join(lines)

    @property
    def token(self) -> str:
        """A hash of the file as it is and of each block as it would be.

        The new version is left out: the person may still set it when
        confirming.
        """
        blocks = {change.block: change.after for change in self.changes}
        both = json.dumps([self.text_before, blocks])
        return hashlib.sha256(both.encode("utf-8")).hexdigest()


@dataclass
class Applied:
    """What :func:`apply_plan` wrote."""

    protocol_path: Path
    version: str
    copy: Path
    decisions: Path


def plan_apply(
    decisions_path: Path, protocol_path: Path, version: Optional[str] = None
) -> ApplyPlan:
    """Work out the change the decisions make to the protocol.

    ``version`` is the protocol's new version (None: the next one).

    Raises:
        ApplyError: if the review run is not at hand, the decisions were
            applied already, the protocol changed since the review, a term
            cannot be used, or there is nothing to apply.
        DecisionsError: if the decisions file is not valid.
    """
    decisions = load_decisions(Path(decisions_path))
    if not decisions.run:
        raise ApplyError(
            f"the review run {decisions.info.get('run')!r} of {decisions.path.name} "
            f"is not in {decisions.run_dir.parent}: its run.json says which terms "
            "each suggestion adds or removes"
        )
    if decisions.applied is not None:
        raise ApplyError(_already(decisions.applied))
    try:
        document = ProtocolFile.read(Path(protocol_path))
        protocol = document.check()
    except (ProtocolFileError, ProtocolError) as exc:
        raise ApplyError(str(exc)) from exc
    _check_not_stale(decisions, protocol)
    changes, notes = _changes(decisions, protocol)
    if not changes:
        raise ApplyError(
            "nothing to apply: no accepted suggestion adds or removes a term"
            + ("".join(f"\n  - {note}" for note in notes))
        )
    to_version = (version or "").strip() or next_version(protocol.version)
    if to_version == protocol.version:
        raise ApplyError(
            f"the new version must differ from the current one ({protocol.version})"
        )
    for change in changes:
        document.set_block(change.block, change.after)
    document.set_version(to_version)
    try:
        document.check()
    except ProtocolError as exc:
        raise ApplyError(str(exc)) from exc
    return ApplyPlan(
        decisions=decisions,
        document=document,
        from_version=protocol.version,
        to_version=to_version,
        changes=changes,
        text_before=document.text,
        text_after=document.render(),
        notes=notes,
        pending=[e.id for e in decisions.entries.values() if e.decision == PENDING],
        by_hand=_by_hand(decisions),
    )


def apply_plan(plan: ApplyPlan, now: Optional[datetime] = None) -> Applied:
    """Write the plan: the protocol's copy, the protocol, then the decisions.

    The decisions file is locked throughout, and read again first: the plan
    stands only if the protocol and the decisions are still those it was
    made from. If the decisions cannot be marked as applied, the protocol is
    put back as it was.

    Raises:
        ApplyError: if the protocol or the decisions changed since the plan
            was made (nothing is written then), or a file cannot be written.
    """
    try:
        with file_lock(plan.decisions.path):
            return _apply_locked(plan, now or datetime.now(timezone.utc))
    except DecisionsError as exc:
        raise ApplyError(str(exc)) from exc


def _apply_locked(plan: ApplyPlan, now: datetime) -> Applied:
    """Apply ``plan`` while its decisions file is locked."""
    path = plan.protocol_path
    decisions = load_decisions(plan.decisions.path)
    if decisions.decided() != plan.decisions.decided():
        raise ApplyError(
            f"the decisions in {decisions.path.name} changed since the preview; "
            "nothing was written. Preview again."
        )
    try:
        on_disk = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ApplyError(f"cannot read {path}: {exc}") from exc
    if on_disk != plan.text_before:
        raise ApplyError(
            f"{path} changed since the preview; nothing was written. Preview again."
        )
    try:  # before anything is written: the new version must be loggable
        check_log(_out_dir(decisions))
    except EditError as exc:
        raise ApplyError(str(exc)) from exc
    copy = decisions.run_dir / PROTOCOL_COPY
    try:
        with atomic_write(copy) as handle:
            handle.write(plan.text_before)
        plan.document.write()
    except (OSError, ProtocolFileError, ProtocolError) as exc:
        raise ApplyError(f"{exc}; the protocol was not changed") from exc
    decisions.applied = {
        "at": now.isoformat(timespec="seconds"),
        "from_version": plan.from_version,
        "version": plan.to_version,
        "protocol_copy": f"runs/{decisions.run_dir.name}/{PROTOCOL_COPY}",
        "blocks": {
            change.block: {"added": change.added, "removed": change.removed}
            for change in plan.changes
        },
    }
    try:
        decisions.save()
    except OSError as exc:
        _put_back(path, plan.text_before)
        raise ApplyError(
            f"the decisions could not be marked as applied ({exc}); the protocol "
            "was put back as it was"
        ) from exc
    try:
        _log(plan, decisions, now)
    except (OSError, ValueError) as exc:
        _put_back(path, plan.text_before)
        decisions.applied = None
        decisions.save()
        raise ApplyError(
            f"the change log could not be written ({exc}); the protocol and "
            "the decisions were put back as they were"
        ) from exc
    return Applied(
        protocol_path=path,
        version=plan.to_version,
        copy=copy,
        decisions=decisions.path,
    )


def _log(plan: ApplyPlan, decisions: DecisionsFile, now: datetime) -> None:
    """Add the new version to the protocol's change log in the review folder."""
    lines = []
    for change in plan.changes:
        parts = [f"added {', '.join(change.added)}"] if change.added else []
        parts += [f"removed {', '.join(change.removed)}"] if change.removed else []
        lines.append(f"block '{change.block}': {'; '.join(parts)}")
    reason = f"accepted suggestions of {review_name(decisions.path)}"
    entry = new_change(
        plan.to_version, plan.from_version, reason, lines, "protocol review-apply", now
    )
    append_change(_out_dir(decisions), entry)


def _out_dir(decisions: DecisionsFile) -> Path:
    """The review folder a decisions file belongs to: that of its run."""
    return decisions.run_dir.parent.parent


def _put_back(path: Path, text: str) -> None:
    """Restore the protocol file after a failed apply."""
    with atomic_write(path) as handle:
        handle.write(text)


def stale_reasons(decisions: DecisionsFile, protocol: Protocol) -> List[str]:
    """What changed in the protocol since the review was made: version, blocks."""
    reasons = []
    reviewed = decisions.info.get("protocol") or {}
    if str(reviewed.get("id")) != protocol.id:
        reasons.append(
            f"the review is of protocol {reviewed.get('id')!r}, not {protocol.id!r}"
        )
    if str(reviewed.get("version")) != protocol.version:
        reasons.append(
            f"version {reviewed.get('version')} at the review, {protocol.version} now"
        )
    then = reviewed_blocks(decisions.run)
    if then is None:
        return reasons
    for name in sorted(set(then) | set(protocol.blocks)):
        reasons += _block_difference(name, then.get(name), protocol.blocks.get(name))
    return reasons


def reviewed_blocks(run: Mapping[str, Any]) -> Optional[Dict[str, List[str]]]:
    """The blocks the review saw, from the request kept in its run.json."""
    try:
        sent = json.loads((run.get("request") or {}).get("user") or "")
        blocks = sent["protocol"]["blocks"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(blocks, dict):
        return None
    return {str(name): [str(t) for t in terms] for name, terms in blocks.items()}


def _block_difference(
    name: str, then: Optional[List[str]], now: Optional[Tuple[str, ...]]
) -> List[str]:
    """How one block differs from what the review saw, if it does."""
    if then is None:
        return [f"block {name!r} was added"]
    if now is None:
        return [f"block {name!r} was removed"]
    added = [term for term in now if term not in then]
    removed = [term for term in then if term not in now]
    parts = [f"added {added}"] if added else []
    parts += [f"removed {removed}"] if removed else []
    return [f"block {name!r}: {', '.join(parts)}"] if parts else []


def _check_not_stale(decisions: DecisionsFile, protocol: Protocol) -> None:
    """Refuse a protocol that is not the one reviewed."""
    reasons = stale_reasons(decisions, protocol)
    if reasons:
        raise ApplyError(
            "the protocol changed since this review was made, so its suggestions "
            "may no longer fit:\n"
            + "".join(f"  - {reason}\n" for reason in reasons)
            + "Run 'papervisor protocol review' again, or make the changes by hand."
        )


def _already(applied: Mapping[str, Any]) -> str:
    """Say when the decisions were applied."""
    return (
        f"these decisions were already applied on {applied.get('at')}: the "
        f"protocol went from version {applied.get('from_version')} to "
        f"{applied.get('version')}"
    )


def _by_hand(decisions: DecisionsFile) -> List[str]:
    """Accepted suggestions papervisor cannot apply: the person changes them."""
    return [
        entry.id
        for entry in decisions.entries.values()
        if entry.decision == ACCEPTED and not decisions.can_apply(entry.id)
    ]


def _changes(
    decisions: DecisionsFile, protocol: Protocol
) -> Tuple[List[BlockChange], List[str]]:
    """Each block the accepted terms change, and what was left out."""
    blocks: Dict[str, BlockChange] = {}
    notes: List[str] = []
    problems: List[str] = []
    for entry in decisions.entries.values():
        suggestion = decisions.suggestions[entry.id]
        if not entry.accepted_terms or suggestion.action == OTHER:
            continue
        if suggestion.block not in protocol.blocks:
            problems.append(
                f"{entry.id}: the protocol has no block {suggestion.block!r}; "
                "reject it, or make the change by hand"
            )
            continue
        change = blocks.setdefault(
            suggestion.block, _unchanged(suggestion.block, protocol)
        )
        for term in entry.accepted_terms:
            _change_term(change, suggestion, term, notes, problems)
    if problems:
        raise ApplyError(
            "some accepted terms cannot be applied:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )
    changed = [c for c in blocks.values() if c.added or c.removed]
    empty = [c.block for c in changed if not c.after]
    if empty:
        raise ApplyError(f"block(s) {empty} would be left without terms")
    return changed, notes


def _unchanged(block: str, protocol: Protocol) -> BlockChange:
    """A block as it is, before any change."""
    terms = list(protocol.blocks[block])
    return BlockChange(block=block, before=terms, after=list(terms))


def _change_term(
    change: BlockChange,
    suggestion: Suggestion,
    term: str,
    notes: List[str],
    problems: List[str],
) -> None:
    """Add or remove one accepted term, or note why it is left out."""
    where = f"{suggestion.id}: {term!r}"
    same = [t for t in change.after if term_key(t) == term_key(term)]
    if suggestion.action == ADD_TERMS:
        problem = _term_problem(term)
        if problem:
            problems.append(f"{where} cannot be a term: {problem}; reject it")
        elif same:
            notes.append(f"{where} is already in block {change.block!r}: left out")
        else:
            change.after.append(term)
            change.added.append(term)
    elif not same:
        notes.append(f"{where} is not in block {change.block!r}: nothing to remove")
    else:
        for found in same:
            change.after.remove(found)
            change.removed.append(found)
    if suggestion.id not in change.suggestions:
        change.suggestions.append(suggestion.id)
