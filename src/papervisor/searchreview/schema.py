"""The shape of the model's answer, and its validation.

The answer is constrained to :data:`REVIEW_SCHEMA` by the API, and checked
again here: a suggestion that does not fit is an error, not a guess. Each
suggestion gets an id (``S1``, ``S2``...) in the order given, which the
decisions file and the report use.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

from ..llm import LLMError

# The PRESS (Peer Review of Electronic Search Strategies) elements that apply
# to a protocol, in the order the report shows them.
HEADINGS: Dict[str, str] = {
    "research_question": "Translation of the research question",
    "boolean_structure": "Boolean structure",
    "text_words": "Text words",
    "limits_filters": "Limits and filters",
    "source_syntax": "Source-specific syntax",
}
PRIORITIES = ("high", "medium", "low")
ADD_TERMS, REMOVE_TERMS, ADD_QUERY, OTHER = (
    "add_terms",
    "remove_terms",
    "add_query",
    "other",
)
ACTIONS = (ADD_TERMS, REMOVE_TERMS, ADD_QUERY, OTHER)

_TEXT = {"type": "string"}
SUGGESTION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "heading": {"type": "string", "enum": list(HEADINGS)},
        "priority": {"type": "string", "enum": list(PRIORITIES)},
        "target": _TEXT,
        "change": _TEXT,
        "reason": _TEXT,
        "yaml_edit": _TEXT,
        "action": {"type": "string", "enum": list(ACTIONS)},
        "block": _TEXT,
        "terms": {"type": "array", "items": _TEXT},
        "query_blocks": {"type": "array", "items": _TEXT},
    },
    "required": [
        "heading",
        "priority",
        "target",
        "change",
        "reason",
        "yaml_edit",
        "action",
        "block",
        "terms",
        "query_blocks",
    ],
    "additionalProperties": False,
}
REVIEW_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "overall": _TEXT,
        "suggestions": {"type": "array", "items": SUGGESTION_SCHEMA},
    },
    "required": ["overall", "suggestions"],
    "additionalProperties": False,
}


@dataclass
class Suggestion:
    """One suggested change; ``block`` and ``terms`` say which terms to add or
    remove, for ``add_terms`` and ``remove_terms``, and ``query_blocks`` the
    existing blocks a new query ANDs, for ``add_query``."""

    id: str
    heading: str
    priority: str
    target: str
    change: str
    reason: str
    yaml_edit: str = ""
    action: str = OTHER
    block: str = ""
    terms: List[str] = field(default_factory=list)
    query_blocks: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """A JSON-ready dict."""
        return {
            "id": self.id,
            "heading": self.heading,
            "priority": self.priority,
            "target": self.target,
            "change": self.change,
            "reason": self.reason,
            "yaml_edit": self.yaml_edit,
            "action": self.action,
            "block": self.block,
            "terms": list(self.terms),
            "query_blocks": list(self.query_blocks),
        }


@dataclass
class Review:
    """The model's overall view and its suggestions."""

    overall: str
    suggestions: List[Suggestion]


def parse_review(text: str) -> Review:
    """Validate the answer and number its suggestions.

    Raises:
        LLMError: if the answer is not JSON or does not fit the schema.
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise LLMError(f"the answer is not JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("overall"), str):
        raise LLMError("the answer needs an 'overall' text and a 'suggestions' list")
    items = data.get("suggestions")
    if not isinstance(items, list):
        raise LLMError("the answer needs a 'suggestions' list")
    suggestions = [_suggestion(item, n) for n, item in enumerate(items, start=1)]
    return Review(overall=data["overall"].strip(), suggestions=suggestions)


def _suggestion(item: Any, number: int) -> Suggestion:
    """Check one suggestion against the schema."""
    where = f"suggestion {number}"
    if not isinstance(item, dict):
        raise LLMError(f"{where} is not an object")
    missing = [name for name in SUGGESTION_SCHEMA["required"] if name not in item]
    if missing:
        raise LLMError(f"{where} lacks {', '.join(missing)}")
    for name, allowed in _ENUMS:
        if item[name] not in allowed:
            raise LLMError(f"{where}: {name} {item[name]!r} is not one of {allowed}")
    texts = ("target", "change", "reason", "yaml_edit", "block")
    if not all(isinstance(item[name], str) for name in texts):
        raise LLMError(f"{where}: {', '.join(texts)} must be text")
    terms, blocks = item["terms"], item["query_blocks"]
    for name, values in (("terms", terms), ("query_blocks", blocks)):
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            raise LLMError(f"{where}: {name} must be a list of text")
    return Suggestion(
        id=f"S{number}",
        heading=item["heading"],
        priority=item["priority"],
        target=item["target"].strip(),
        change=item["change"].strip(),
        reason=item["reason"].strip(),
        yaml_edit=item["yaml_edit"].strip(),
        action=item["action"],
        block=item["block"].strip(),
        terms=[t.strip() for t in terms if t.strip()],
        query_blocks=[b.strip() for b in blocks if b.strip()],
    )


_ENUMS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("heading", tuple(HEADINGS)),
    ("priority", PRIORITIES),
    ("action", ACTIONS),
)
