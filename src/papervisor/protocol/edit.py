"""Change a protocol file: research questions, criteria, filters, blocks, queries, seeds (#63).

``papervisor protocol edit`` and the web UI's protocol page both go through
here, in two steps, as a search review is applied:

1. :func:`plan_edit` reads the file, makes the changes in memory and
   validates the result. Nothing is written. The plan says what changes,
   line by line and in words, and whether the *search* changes: whether any
   source would receive another query, filter or result cap.
2. :func:`apply_edit`, once the person has seen the plan, writes the file
   (comments and key order kept). A change to the search needs a new
   version and a one-line reason, which go to the change log in the review
   folder (:mod:`.changelog`).

The changes are a mapping of top-level protocol keys to their new values
(None removes a key), as they would be written in the file. ``id`` and
``version`` are not among them: the id ties the runs to the protocol, and
the version is set by step 2.
"""

import difflib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from ..dedupe.corpus import atomic_write
from .changelog import append_change, new_change, read_changes
from .loader import TOP_LEVEL_KEYS
from .model import Protocol
from .queries import build_source_queries
from .validation import ProtocolError
from .writer import ProtocolFile, ProtocolFileError, sha256_text

EDITABLE_KEYS = frozenset(TOP_LEVEL_KEYS - {"id", "version"})
_LAST_NUMBER = re.compile(r"(\d+)(?!.*\d)")
_FILTERS = (
    "sources",
    "year_from",
    "year_to",
    "language",
    "max_results_per_query",
    "max_results_per_source",
)


class EditError(ValueError):
    """The protocol cannot be changed as asked.

    ``problems`` lists the validator's problems, each prefixed with where
    it is (``queries.q1.blocks[0]: ...``), when the result is not a valid
    protocol.
    """

    def __init__(self, message: str, problems: Optional[List[str]] = None) -> None:
        """Keep the message and the validator's problems."""
        super().__init__(message)
        self.problems = list(problems or [])


class FileChanged(EditError):
    """The file is not the one the changes were made on.

    ``text`` is the file as it is now.
    """

    def __init__(self, path: Path, text: str) -> None:
        """Say that ``path`` changed; keep its text."""
        super().__init__(
            f"{path} changed on disk since it was read; nothing was written"
        )
        self.text = text


@dataclass
class EditPlan:
    """What an edit would change; nothing is written yet."""

    document: ProtocolFile
    before: Protocol
    after: Protocol
    text_before: str
    text_after: str
    summary: List[str] = field(default_factory=list)
    search_changed: bool = False
    criteria_changed: bool = False

    @property
    def path(self) -> Path:
        """The protocol file the plan changes."""
        return self.document.path

    @property
    def from_version(self) -> str:
        """The protocol's version before the edit."""
        return self.before.version

    @property
    def suggested_version(self) -> str:
        """The version to propose for a change to the search."""
        return next_version(self.before.version)

    @property
    def diff(self) -> str:
        """The change to the file, as a unified diff."""
        name = self.path.name
        lines = difflib.unified_diff(
            self.text_before.splitlines(keepends=True),
            self.text_after.splitlines(keepends=True),
            f"{name} (as it is)",
            f"{name} (as it would be)",
        )
        return "".join(lines)


@dataclass
class Edited:
    """What :func:`apply_edit` wrote."""

    path: Path
    version: str
    logged: Optional[Path] = None


def next_version(version: str) -> str:
    """The version after ``version``: its last number plus one.

    ``1.0`` gives ``1.1``, ``0.9`` gives ``0.10``, ``v2`` gives ``v3``; a
    version without a number gets ``.1``.
    """
    found = _LAST_NUMBER.search(version)
    if found is None:
        return f"{version}.1"
    return (
        version[: found.start()] + str(int(found.group(1)) + 1) + version[found.end() :]
    )


def plan_edit(
    protocol_path: Path,
    changes: Mapping[str, Any],
    renames: Optional[Mapping[str, str]] = None,
    expected_sha256: Optional[str] = None,
) -> EditPlan:
    """Work out what ``changes`` do to the protocol file.

    ``renames`` maps a block's name to its new one; ``changes`` then use
    the new names. With ``expected_sha256``, the file must still be the one
    with that hash.

    Raises:
        FileChanged: if the file is not the one expected.
        EditError: if a key cannot be edited, the result is not a valid
            protocol (``problems`` lists why), or nothing changes.
    """
    unknown = sorted(set(changes) - EDITABLE_KEYS)
    if unknown:
        raise EditError(
            f"cannot edit {', '.join(unknown)}: the keys that can be changed are "
            f"{', '.join(sorted(EDITABLE_KEYS))}"
        )
    try:
        document = ProtocolFile.read(Path(protocol_path))
        if expected_sha256 and document.sha256 != expected_sha256:
            raise FileChanged(document.path, document.text)
        before = document.check()
        for old, new in (renames or {}).items():
            document.rename_block(old, new)
        document.apply(dict(changes))
        after = document.check()
    except ProtocolError as exc:
        raise EditError(str(exc), exc.errors) from exc
    except ProtocolFileError as exc:
        raise EditError(str(exc)) from exc
    text_after = document.render()
    if text_after == document.text:
        raise EditError("nothing to change: the protocol already reads this way")
    return EditPlan(
        document=document,
        before=before,
        after=after,
        text_before=document.text,
        text_after=text_after,
        summary=describe(before, after, renames or {}),
        search_changed=_searches(before) != _searches(after),
        criteria_changed=before.criteria.version != after.criteria.version,
    )


def apply_edit(
    plan: EditPlan,
    out_dir: Optional[Path] = None,
    version: Optional[str] = None,
    reason: str = "",
    by: str = "protocol edit",
    now: Optional[datetime] = None,
) -> Edited:
    """Write the plan to the protocol file, and the change log if versioned.

    A change to the search needs a new ``version`` (None: the next one) and
    a ``reason``; any other change may be given a new version too. A new
    version is written to the change log in ``out_dir``.

    Raises:
        FileChanged: if the file changed since the plan was made.
        EditError: if the version or the reason is missing or not usable,
            or a file cannot be written. Nothing is written then.
    """
    current = plan.before.version
    version = (version or "").strip()
    if plan.search_changed and not version:
        version = plan.suggested_version
    reason = " ".join(reason.split())
    if version and version != current:
        _check_versioned(reason, out_dir)
        plan.document.set_version(version)
    elif plan.search_changed:
        raise EditError(
            f"the search changes, so the version must differ from the current "
            f"one ({current})"
        )
    try:
        plan.document.write()
    except ProtocolError as exc:
        raise EditError(str(exc), exc.errors) from exc
    except ProtocolFileError as exc:
        raise _changed_or(plan, exc) from exc
    edited = Edited(path=plan.path, version=plan.document.version)
    if out_dir is not None and edited.version != current:
        change = new_change(
            edited.version,
            current,
            reason,
            plan.summary,
            by,
            now or datetime.now(timezone.utc),
        )
        try:
            edited.logged = append_change(Path(out_dir), change)
        except (OSError, ValueError) as exc:
            put_back(plan.path, plan.text_before)
            raise EditError(
                f"the change log could not be written ({exc}); the protocol was "
                "put back as it was"
            ) from exc
    return edited


def put_back(path: Path, text: str) -> None:
    """Restore a protocol file after a write that could not be completed."""
    with atomic_write(path) as handle:
        handle.write(text)


def check_log(out_dir: Path) -> None:
    """Refuse, before anything is written, a change log that cannot be read.

    Raises:
        EditError: saying what is wrong with the log.
    """
    try:
        read_changes(out_dir)
    except ValueError as exc:
        raise EditError(
            f"the change log cannot be read, so the new version could not be "
            f"logged: {exc}. Nothing was written."
        ) from exc


def _check_versioned(reason: str, out_dir: Optional[Path]) -> None:
    """A new version needs a reason, and a review folder with a readable log."""
    if not reason:
        raise EditError("a new version needs a one-line reason for the change log")
    if out_dir is None:
        raise EditError("a new version needs the review folder, for its change log")
    check_log(out_dir)


def _changed_or(plan: EditPlan, error: ProtocolFileError) -> EditError:
    """The error for a failed write: the file changed, or something else."""
    try:
        text = plan.path.read_text(encoding="utf-8")
    except OSError:
        return EditError(str(error))
    if sha256_text(text) != plan.document.sha256:
        return FileChanged(plan.path, text)
    return EditError(str(error))


def _searches(protocol: Protocol) -> List[Dict[str, Any]]:
    """What every source receives: the queries, their filters and caps.

    A query's title and research question tags are not part of it.
    """
    return [
        {
            "source": query.source,
            "query_id": query.query_id,
            "query": query.query,
            "filters": dict(query.filters),
            "max_results": query.max_results,
        }
        for query in build_source_queries(protocol)
    ]


# --- the change in words ------------------------------------------------------


def describe(
    before: Protocol, after: Protocol, renames: Mapping[str, str]
) -> List[str]:
    """What differs between two protocols, a line per thing."""
    lines = [f"block '{old}' renamed to '{new}'" for old, new in renames.items()]
    lines += _filter_lines(before, after)
    lines += _block_lines(before, after, renames)
    lines += _query_lines(before, after, renames)
    lines += _mapping_lines(
        "research question", before.research_questions, after.research_questions
    )
    for kind in ("include", "exclude"):
        was, now = getattr(before.criteria, kind), getattr(after.criteria, kind)
        lines += _mapping_lines(f"{kind} criterion", was, now)
    for kind in ("seeds", "validation"):
        was, now = getattr(before, kind), getattr(after, kind)
        if was != now:
            lines.append(f"{kind}: {len(was)} before, {len(now)} now")
    if before.title != after.title:
        lines.append(f"title: {after.title!r}")
    return lines


def _filter_lines(before: Protocol, after: Protocol) -> List[str]:
    """The filters that changed."""
    lines = []
    for name in _FILTERS:
        was, now = getattr(before, name), getattr(after, name)
        if was != now:
            lines.append(f"{name}: {_shown(was)} → {_shown(now)}")
    return lines


def _shown(value: Any) -> str:
    """A filter's value for a summary line."""
    if isinstance(value, tuple):
        return ", ".join(value)
    if isinstance(value, Mapping):
        return ", ".join(f"{k} {v}" for k, v in value.items()) or "not set"
    return "not set" if value is None else str(value)


def _block_lines(
    before: Protocol, after: Protocol, renames: Mapping[str, str]
) -> List[str]:
    """Blocks added and removed, and the terms added to and removed from each."""
    was = {renames.get(name, name): terms for name, terms in before.blocks.items()}
    lines = [f"block '{name}' removed" for name in was if name not in after.blocks]
    for name, terms in after.blocks.items():
        if name not in was:
            lines.append(f"block '{name}' added: {', '.join(terms)}")
            continue
        added = [term for term in terms if term not in was[name]]
        removed = [term for term in was[name] if term not in terms]
        parts = [f"added {', '.join(added)}"] if added else []
        parts += [f"removed {', '.join(removed)}"] if removed else []
        if parts:
            lines.append(f"block '{name}': {'; '.join(parts)}")
    return lines


def _query_lines(
    before: Protocol, after: Protocol, renames: Mapping[str, str]
) -> List[str]:
    """Queries added, removed and changed."""
    lines = [
        f"query '{name}' removed"
        for name in before.queries
        if name not in after.queries
    ]
    for name, query in after.queries.items():
        old = before.queries.get(name)
        if old is None:
            what = " AND ".join(query.blocks) if query.blocks else "raw strings"
            lines.append(f"query '{name}' added: {what}")
            continue
        renamed = tuple(renames.get(block, block) for block in old.blocks)
        changed = [
            key
            for key in ("raw", "rq", "title", "max_results", "pop_csv")
            if getattr(old, key) != getattr(query, key)
        ]
        if renamed != query.blocks:
            changed.insert(0, f"blocks {' AND '.join(query.blocks) or 'none'}")
        if changed:
            lines.append(f"query '{name}': changed {', '.join(changed)}")
    return lines


def _mapping_lines(
    what: str, before: Mapping[str, str], after: Mapping[str, str]
) -> List[str]:
    """Entries of a code-to-sentence mapping added, removed and reworded."""
    lines = [f"{what} {code} removed" for code in before if code not in after]
    for code, text in after.items():
        if code not in before:
            lines.append(f"{what} {code} added")
        elif before[code] != text:
            lines.append(f"{what} {code} reworded")
    return lines
