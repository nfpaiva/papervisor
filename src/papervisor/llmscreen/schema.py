"""The shape of the screener's answer, and its validation.

The API constrains the answer to :data:`ANSWER_SCHEMA`; it is checked again
here against the protocol's criteria. An answer that does not fit (an
exclusion without a known exclusion code, a code not in the protocol) is an
error, kept in the run, never a guess.
"""

import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

from ..corpus.screening import DECISIONS, EXCLUDE
from ..protocol.model import Criteria

ANSWER_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": list(DECISIONS)},
        "criterion": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["decision", "criterion", "reason"],
    "additionalProperties": False,
}


class AnswerError(ValueError):
    """The answer arrived but cannot be used as a screening answer."""


@dataclass(frozen=True)
class Answer:
    """One record's screening answer."""

    decision: str
    criterion: Optional[str]
    reason: str


def parse_answer(text: str, criteria: Criteria) -> Answer:
    """Read and check the model's answer; raise AnswerError if it is unusable."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AnswerError(f"the answer is not JSON ({exc.msg})") from None
    if not isinstance(data, dict):
        raise AnswerError("the answer is not a JSON object")
    decision = str(data.get("decision") or "").strip().lower()
    if decision not in DECISIONS:
        raise AnswerError(f"decision {decision!r} is not one of {', '.join(DECISIONS)}")
    criterion = code_of(str(data.get("criterion") or ""), criteria)
    if decision == EXCLUDE and criterion not in criteria.exclude:
        given = data.get("criterion") or "none"
        raise AnswerError(
            f"an exclusion must name an exclusion criterion "
            f"({', '.join(criteria.exclude)}); got {given!r}"
        )
    return Answer(decision, criterion, " ".join(str(data.get("reason") or "").split()))


def code_of(given: str, criteria: Criteria) -> Optional[str]:
    """The protocol's code for ``given`` (case ignored), None when empty."""
    given = given.strip()
    if not given:
        return None
    for code in criteria.codes:
        if code.lower() == given.lower():
            return code
    raise AnswerError(
        f"criterion {given!r} is not in the protocol ({', '.join(criteria.codes)})"
    )
