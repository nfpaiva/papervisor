"""The search review report: the suggestions, grouped by PRESS heading."""

from typing import Any, Dict, List, Mapping

from .counts import SuggestionCounts
from .schema import HEADINGS, Review, Suggestion


def to_markdown(
    review: Review, info: Mapping[str, Any], counts: Dict[str, SuggestionCounts]
) -> str:
    """The report: who reviewed what, the overall view, then each heading."""
    protocol = info["protocol"]
    lines = [
        f"# Search review: {protocol['id']} version {protocol['version']}",
        "",
        f"- Model: {info['model']} (effort {info['effort']})",
        f"- Date: {info['date']}; run {info['run']}",
        f"- Suggestions: {len(review.suggestions)}",
        "",
        "Suggestions only: nothing in the protocol changed. Decide each one in "
        f"the browser (`papervisor web`, Search review) or in `{info['decisions']}`, "
        "then apply the accepted terms with `papervisor protocol review-apply`.",
        "",
        "## Overall",
        "",
        review.overall or "(no overall view given)",
    ]
    for heading, title in HEADINGS.items():
        lines += ["", f"## {title}", ""]
        found = [s for s in review.suggestions if s.heading == heading]
        if not found:
            lines.append("No suggestions.")
        for suggestion in found:
            lines += _suggestion(suggestion, counts.get(suggestion.id))
    return "\n".join(lines) + "\n"


def _suggestion(suggestion: Suggestion, counts: Any) -> List[str]:
    """One suggestion, with its counts when there are any."""
    lines = [
        f"### {suggestion.id} [{suggestion.priority}] {suggestion.target}",
        "",
        suggestion.change,
        "",
        f"*Why:* {suggestion.reason}",
    ]
    if suggestion.yaml_edit:
        lines += ["", f"*YAML:* `{suggestion.yaml_edit}`"]
    if counts is not None:
        lines += _counts(counts)
    lines.append("")
    return lines


def _counts(counts: SuggestionCounts) -> List[str]:
    """The extra OpenAlex results per term and query, or a new query's count."""
    lines = []
    if counts.new_query is not None:
        lines += ["", f"As a new query, on OpenAlex: {counts.new_query:,} results."]
    if counts.rows:
        lines += [
            "",
            "| Term | Query | OpenAlex now | With the term | Extra |",
            "|---|---|---|---|---|",
        ]
        lines += [
            f"| {row.term} | {row.query_id} | {_n(row.base)} | {_n(row.with_term)} "
            f"| {_n(row.extra)} |"
            for row in counts.rows
        ]
    if counts.notes:
        lines += ["", *(f"- {note}" for note in counts.notes)]
    return lines


def _n(value: Any) -> str:
    """A count, or ? when unknown."""
    return "?" if value is None else str(value)
