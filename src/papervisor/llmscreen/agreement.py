"""How the person's decisions and the LLM's answers compare (#49).

Only a decision marked ``human_override`` is the person's: one a tool
imported is not, so it is not compared. The two screeners agree when they
fall on the same side of the exclusion line: include and borderline both
let a record go on, exclude stops it. On that split the report gives
percent agreement and Cohen's kappa; the 3x3 table keeps the detail.

Agreement is measured on the person's *first* decision at the stage: in
blind screening the LLM's answer shows only after it, so it is the person's
independent judgement. Decisions changed after looking at the disagreements
would otherwise make the two screeners look more alike than they were.

Recall is the figure that matters most for a second screener: of the
records the person includes (their current, final judgement), how many the
LLM let through (include or borderline). A record the LLM would have
excluded is one it would have lost.

Answers given against other criteria than the protocol's current ones are
left out of every figure and counted apart: they judged other rules.
"""

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ..corpus.screening import (
    DECISIONS,
    EXCLUDE,
    FULL_TEXT,
    INCLUDE,
    STAGES,
    TITLE_ABSTRACT,
    current_decisions,
)
from .runner import LLM_SCREEN


def person_decision(record: Dict[str, Any], stage: str) -> Optional[Dict[str, Any]]:
    """The record's current decision at ``stage``, if a person made it."""
    current = current_decisions(record).get(stage)
    return current if current is not None and current.get("human_override") else None


def first_person_decision(
    record: Dict[str, Any], stage: str
) -> Optional[Dict[str, Any]]:
    """The person's first decision at ``stage``: made before any second look.

    The earliest ``human_override`` entry in the history; a decision written
    only in the ``screen_*`` fields is its own first decision.
    """
    for entry in record.get("screening_history") or []:
        if (
            isinstance(entry, dict)
            and str(entry.get("stage") or TITLE_ABSTRACT) == stage
            and entry.get("human_override")
        ):
            return entry
    return person_decision(record, stage)


def llm_answer(record: Dict[str, Any], stage: str) -> Optional[Dict[str, Any]]:
    """The LLM's answer at ``stage`` (from ``papervisor screen``), if any."""
    answers = record.get(LLM_SCREEN)
    answer = answers.get(stage) if isinstance(answers, dict) else None
    return answer if isinstance(answer, dict) and answer.get("decision") else None


def has_llm_answer(record: Dict[str, Any]) -> bool:
    """Whether the LLM has answered for this record at any stage."""
    return any(llm_answer(record, stage) for stage in STAGES)


def passes(decision: Any) -> bool:
    """Whether a decision lets the record go on (include or borderline)."""
    return bool(decision != EXCLUDE)


def disagrees(record: Dict[str, Any], stage: str) -> bool:
    """Whether the person and the LLM fall on different sides at ``stage``."""
    person = person_decision(record, stage)
    answer = llm_answer(record, stage)
    if person is None or answer is None:
        return False
    return passes(person.get("decision")) != passes(answer["decision"])


def disagreeing_stages(record: Dict[str, Any]) -> List[str]:
    """The stages at which the person and the LLM disagree."""
    return [stage for stage in STAGES if disagrees(record, stage)]


@dataclass
class Agreement:
    """The person against the LLM at one stage."""

    stage: str
    # (person's first decision, LLM's decision) -> records
    table: Counter[Tuple[str, str]] = field(default_factory=Counter)
    changed: int = 0  # first decisions the person later moved across the line
    still_disagree: int = 0  # on current decisions: what the browser lists
    stale: int = 0  # answers against other criteria: not compared
    criteria_version: Optional[str] = None  # the criteria compared against
    llm_only: int = 0  # the LLM answered, the person has not decided
    person_only: int = 0  # the person decided, the LLM has not answered
    person_includes: int = 0  # current includes
    recalled: int = 0  # of those, the LLM passed
    # At title/abstract: the person's full-text includes, and how many of
    # them the LLM passed at title/abstract.
    final_includes: int = 0
    final_recalled: int = 0
    answers: List[Dict[str, Any]] = field(default_factory=list)
    reviewers: Counter[str] = field(default_factory=Counter)

    @property
    def compared(self) -> int:
        """Records both screened."""
        return sum(self.table.values())

    @property
    def agreed(self) -> int:
        """Records both put on the same side of the exclusion line."""
        return sum(
            count
            for (person, llm), count in self.table.items()
            if passes(person) == passes(llm)
        )

    @property
    def disagreed(self) -> int:
        """Records put on different sides by the person's first decision."""
        return self.compared - self.agreed

    @property
    def kappa(self) -> Optional[float]:
        """Cohen's kappa on pass/exclude; None when it is not defined.

        It is not defined without records, or when both screeners gave a
        single answer to every record (chance agreement is then 1).
        """
        total = self.compared
        if not total:
            return None
        person_pass = sum(c for (p, _), c in self.table.items() if passes(p)) / total
        llm_pass = sum(c for (_, m), c in self.table.items() if passes(m)) / total
        chance = person_pass * llm_pass + (1 - person_pass) * (1 - llm_pass)
        if chance >= 1:
            return None
        return (self.agreed / total - chance) / (1 - chance)


def compare(
    records: List[Dict[str, Any]],
    stage: str = TITLE_ABSTRACT,
    criteria_version: Optional[str] = None,
) -> Agreement:
    """Compare the person's decisions and the LLM's answers at ``stage``.

    With ``criteria_version``, answers given against other criteria are
    only counted (``stale``), not compared.
    """
    result = Agreement(stage, criteria_version=criteria_version)
    for record in records:
        answer = llm_answer(record, stage)
        if answer is not None and criteria_version is not None:
            if answer.get("criteria_version") != criteria_version:
                result.stale += 1
                continue
        _compare_record(result, record, answer)
    return result


def _compare_record(
    result: Agreement, record: Dict[str, Any], answer: Optional[Dict[str, Any]]
) -> None:
    """Add one record to the comparison."""
    first = first_person_decision(record, result.stage)
    current = person_decision(record, result.stage)
    if answer is not None:
        result.answers.append(answer)
    _count_final(result, record, answer)
    if first is None or answer is None:
        result.llm_only += first is None and answer is not None
        result.person_only += answer is None and first is not None
        return
    decision = str(first.get("decision"))
    if decision not in DECISIONS or answer["decision"] not in DECISIONS:
        return  # invalid values: `papervisor export` reports them
    result.table[decision, answer["decision"]] += 1
    result.reviewers[str(first.get("screened_by") or "unknown")] += 1
    now = str((current or first).get("decision"))
    result.changed += passes(now) != passes(decision)
    result.still_disagree += passes(now) != passes(answer["decision"])
    if now == INCLUDE:
        result.person_includes += 1
        result.recalled += passes(answer["decision"])


def _count_final(
    result: Agreement, record: Dict[str, Any], answer: Optional[Dict[str, Any]]
) -> None:
    """At title/abstract, count the person's full-text includes the LLM saw."""
    if result.stage != TITLE_ABSTRACT or answer is None:
        return
    final = person_decision(record, FULL_TEXT)
    if final is not None and final.get("decision") == INCLUDE:
        result.final_includes += 1
        result.final_recalled += passes(answer["decision"])


__all__ = [
    "Agreement",
    "compare",
    "disagreeing_stages",
    "disagrees",
    "first_person_decision",
    "has_llm_answer",
    "llm_answer",
    "passes",
    "person_decision",
]
