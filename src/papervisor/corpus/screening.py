"""Screening decisions on corpus records: values, stages and history.

A record's ``screen_*`` fields hold its current decision: the latest one
at the furthest stage reached (full text over title/abstract). Every
decision, including those later replaced, is kept in ``screening_history``
as an entry::

    {"stage", "decision", "criterion", "reason", "criteria_version",
     "screened_by", "human_override", "at", "source"}

A tool may also write the ``screen_*`` fields directly, without history;
such a decision counts as the latest at its stage (``screen_stage``, by
default title/abstract).
"""

from typing import Any, Dict, List, Optional, Tuple

TITLE_ABSTRACT, FULL_TEXT = "title_abstract", "full_text"
STAGES = (TITLE_ABSTRACT, FULL_TEXT)
INCLUDE, EXCLUDE, BORDERLINE = "include", "exclude", "borderline"
DECISIONS = (INCLUDE, EXCLUDE, BORDERLINE)

# Corpus field -> history entry key.
FIELD_KEYS = {
    "screen_stage": "stage",
    "screen_decision": "decision",
    "screen_criterion": "criterion",
    "screen_reason": "reason",
    "criteria_version": "criteria_version",
    "screened_by": "screened_by",
    "human_override": "human_override",
}
# What makes two decisions the same (time and file do not).
SAME_KEYS = (
    "decision",
    "criterion",
    "reason",
    "criteria_version",
    "screened_by",
    "human_override",
)


def entry_from_fields(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The decision written in a record's ``screen_*`` fields, if any."""
    if not record.get("screen_decision"):
        return None
    entry = {key: record.get(name) for name, key in FIELD_KEYS.items()}
    entry["stage"] = str(entry["stage"] or TITLE_ABSTRACT)
    entry["human_override"] = bool(entry["human_override"])
    return entry


def current_decisions(record: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The current decision at each stage that has one.

    The latest history entry per stage, unless the ``screen_*`` fields
    hold a different decision for their stage (written directly by a
    tool): then those fields are the current one.
    """
    current: Dict[str, Dict[str, Any]] = {}
    for entry in record.get("screening_history") or []:
        if isinstance(entry, dict):  # invalid entries: see invalid_values
            current[str(entry.get("stage") or TITLE_ABSTRACT)] = entry
    fields = entry_from_fields(record)
    if fields is not None:
        known = current.get(fields["stage"])
        if known is None or not same_decision(known, fields):
            current[fields["stage"]] = fields
    return current


def same_decision(first: Dict[str, Any], second: Dict[str, Any]) -> bool:
    """Whether two entries record the same decision (ignoring when and where)."""
    return all(
        _comparable(first.get(key)) == _comparable(second.get(key)) for key in SAME_KEYS
    )


def _comparable(value: Any) -> Any:
    """Treat None, '' and False alike for comparison."""
    return value or None


def furthest(decisions: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The decision at the furthest stage reached."""
    for stage in reversed(STAGES):
        if stage in decisions:
            return decisions[stage]
    return None


def set_fields(record: Dict[str, Any], entry: Optional[Dict[str, Any]]) -> None:
    """Write ``entry`` (or nothing) into the record's ``screen_*`` fields."""
    for name, key in FIELD_KEYS.items():
        record[name] = entry.get(key) if entry else None


def invalid_values(record: Dict[str, Any]) -> List[str]:
    """Problems with a record's screening fields, as readable messages.

    Only None and '' count as empty: 0, false, [] or {} are invalid values.
    """
    problems = _check("screen_decision", record.get("screen_decision"), DECISIONS)
    problems += _check("screen_stage", record.get("screen_stage"), STAGES)
    override = record.get("human_override")
    if not _empty(override) and not isinstance(override, bool):
        problems.append(f"human_override {override!r} is not true or false")
    history = record.get("screening_history")
    if _empty(history):
        return problems
    if not isinstance(history, list):
        return problems + [f"screening_history {history!r} is not a list"]
    for number, entry in enumerate(history, start=1):
        name = f"screening_history[{number}]"
        if not isinstance(entry, dict):
            problems.append(f"{name} {entry!r} is not an object")
            continue
        decision = entry.get("decision")
        if _empty(decision):
            problems.append(f"{name}.decision is missing")
        problems += _check(f"{name}.decision", decision, DECISIONS)
        problems += _check(f"{name}.stage", entry.get("stage"), STAGES)
    return problems


def stage_conflict(decisions: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """Why a record's decisions contradict each other, if they do.

    A full-text decision means the record passed title/abstract screening,
    so it cannot sit beside a title/abstract exclusion.
    """
    if FULL_TEXT in decisions and (
        decisions.get(TITLE_ABSTRACT, {}).get("decision") == EXCLUDE
    ):
        return (
            "excluded at title_abstract but has a full_text decision: "
            "change the title_abstract decision first"
        )
    return None


def effective_decisions(record: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Current decisions, with a title/abstract pass implied by a full-text one."""
    decisions = current_decisions(record)
    if FULL_TEXT in decisions and TITLE_ABSTRACT not in decisions:
        implied = {"stage": TITLE_ABSTRACT, "decision": INCLUDE, "implied": True}
        decisions = {**decisions, TITLE_ABSTRACT: implied}
    return decisions


def corpus_problems(records: List[Dict[str, Any]], conflicts: bool = True) -> List[str]:
    """Every invalid screening value in a corpus, prefixed by its record id.

    With ``conflicts``, records whose valid decisions contradict each other
    (see :func:`stage_conflict`) are listed too.
    """
    problems = []
    for record in records:
        found = invalid_values(record)
        if not found and conflicts:
            conflict = stage_conflict(current_decisions(record))
            found = [conflict] if conflict else []
        problems += [f"{record.get('record_id')}: {problem}" for problem in found]
    return problems


def _empty(value: Any) -> bool:
    """Missing: None or the empty string, nothing else."""
    return value is None or (isinstance(value, str) and value == "")


def _check(name: str, value: Any, allowed: Tuple[str, ...]) -> List[str]:
    """A problem when a non-empty value is not one of ``allowed``."""
    if _empty(value) or (isinstance(value, str) and value in allowed):
        return []
    return [f"{name} {value!r} is not one of {', '.join(allowed)}"]
