"""``papervisor screen-report``: the person against the LLM, and methods text.

Writes ``reviews/screening_report_{date}.md`` (then ``-2``, ``-3``...) in the
review folder: what the LLM was and what it was given, agreement, kappa,
the 3x3 table, recall, what is not compared yet, and a draft methods
paragraph for the review's write-up. At full text (#50) it also says how
many answers were flagged for their quotes, how many texts were cut, and
which records could not be screened.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..corpus.decisions import load_corpus
from ..corpus.screening import (
    BORDERLINE,
    EXCLUDE,
    FULL_TEXT,
    INCLUDE,
    TITLE_ABSTRACT,
)
from ..dedupe.corpus import atomic_write
from ..protocol.model import Protocol
from .agreement import Agreement, compare, llm_answer
from .fulltext import MAX_TEXT_CHARS, REASONS
from .runner import ScreenSettings, select_records

REVIEWS_DIR = "reviews"
# The table's order: the two that let a record through, then exclude.
ORDER = (INCLUDE, BORDERLINE, EXCLUDE)
STAGE_NAMES = {TITLE_ABSTRACT: "title/abstract", FULL_TEXT: "full text"}
STAGE_SUBJECTS = {
    TITLE_ABSTRACT: "Titles and abstracts were",
    FULL_TEXT: "Full texts were",
}
NO_ANSWERS = (
    "no LLM answers at {stage}: run 'papervisor screen' first "
    "(see 'papervisor screen --help')"
)
ALL_STALE = (
    "all {count} LLM answers at {stage} were given against earlier criteria: "
    "rerun 'papervisor screen' to answer against the protocol's current ones"
)


class ReportError(ValueError):
    """No report can be written; the message says why."""


@dataclass
class Report:
    """A written report and the figures in it."""

    path: Path
    agreement: Agreement
    text: str
    not_screened: Dict[str, str]


def write_report(
    protocol: Protocol, out_dir: Path, stage: str, now: datetime
) -> Report:
    """Compare the screeners at ``stage`` and write the report file."""
    records = load_corpus(Path(out_dir))
    agreement = compare(records, stage, protocol.criteria.version)
    name = STAGE_NAMES.get(stage, stage)
    if not agreement.answers:
        if agreement.stale:
            raise ReportError(ALL_STALE.format(count=agreement.stale, stage=name))
        raise ReportError(NO_ANSWERS.format(stage=name))
    not_screened: Dict[str, str] = {}
    if stage == FULL_TEXT:
        # As a run would find them now, less those answered while they
        # still had a text.
        found = select_records(
            records, protocol, ScreenSettings(stage=stage), Path(out_dir)
        ).not_screened
        answered = {r["record_id"] for r in records if llm_answer(r, stage)}
        not_screened = {i: why for i, why in found.items() if i not in answered}
    text = to_markdown(protocol, agreement, now, not_screened)
    path = free_path(Path(out_dir) / REVIEWS_DIR, f"screening_report_{now:%Y-%m-%d}")
    with atomic_write(path) as handle:
        handle.write(text)
    return Report(path, agreement, text, not_screened)


def free_path(folder: Path, base: str) -> Path:
    """``{base}.md``, or ``{base}-2.md``... : the first name not taken.

    The file is created empty here, exclusively, so two reports written at
    once cannot take the same name.
    """
    folder.mkdir(parents=True, exist_ok=True)
    number = 0
    while True:
        number += 1
        path = folder / (f"{base}.md" if number == 1 else f"{base}-{number}.md")
        try:
            path.open("x").close()
        except FileExistsError:
            continue
        return path


def to_markdown(
    protocol: Protocol,
    agreement: Agreement,
    now: datetime,
    not_screened: Optional[Dict[str, str]] = None,
) -> str:
    """The whole report; ``not_screened`` maps the records whose full text
    could not be sent to the reason."""
    stage = STAGE_NAMES.get(agreement.stage, agreement.stage)
    about = _about(agreement.answers)
    about["not_screened"] = Counter((not_screened or {}).values())
    lines = [
        f"# LLM second screening: {protocol.id} version {protocol.version}",
        "",
        f"- Stage: {stage}",
        f"- Date: {now:%Y-%m-%d}",
        f"- LLM answers: {len(agreement.answers)}",
        f"- Model: {about['models']} (effort {about['efforts']})",
        f"- Prompt version: {about['prompts']}; criteria version: "
        f"{protocol.criteria.version} (the protocol's current criteria)",
        f"- Answered: {about['when']}; runs {about['runs']}",
    ]
    if agreement.stale:
        lines.append(
            f"- Answers given against earlier criteria, left out of every "
            f"figure: {agreement.stale} (`papervisor screen` asks again for them)"
        )
    if about["title_only"]:
        lines.append(f"- Answered from the title alone: {about['title_only']}")
    if agreement.stage == FULL_TEXT:
        lines += _full_text_facts(about, not_screened or {})
    lines += ["", "## Agreement", ""] + _agreement(agreement)
    lines += ["", "## Recall", ""] + _recall(agreement)
    lines += ["", "## Not compared yet", ""] + _not_compared(agreement)
    lines += [
        "",
        "## Methods paragraph",
        "",
        "A draft: check it against what you did. It assumes blind screening, "
        "the web UI's default; if you used `papervisor web --show-llm`, change "
        "that sentence.",
        "",
        methods_paragraph(agreement, about),
    ]
    return "\n".join(lines) + "\n"


def _full_text_facts(about: Dict[str, Any], not_screened: Dict[str, str]) -> List[str]:
    """Flagged answers, cut texts and the records not screened."""
    lines = [
        f"- Answers flagged (a quote not found in the text, on another page, "
        f"or missing): {about['flagged']}",
        f"- Texts sent without their references and appendices (over "
        f"{MAX_TEXT_CHARS:,} characters): {about['cut']}",
        f"- Records not screened by the LLM: {len(not_screened)}",
    ]
    for reason, text in REASONS.items():
        ids = [i for i, why in not_screened.items() if why == reason]
        if ids:
            lines.append(f"  - {text}: {', '.join(ids)}")
    return lines


def _agreement(agreement: Agreement) -> List[str]:
    """Percent agreement, kappa and the 3x3 table."""
    if not agreement.compared:
        return ["No record has been screened by both yet."]
    lines = [
        f"Both screened {_records(agreement.compared)}; you decided as "
        f"{_counts(agreement.reviewers)}. Include and borderline count as one "
        "side, exclude as the other. Your first decision at this stage is "
        "compared: made before the LLM's answer was shown, it is your "
        "independent judgement.",
        "",
        f"- Agreement: {agreement.agreed} of {agreement.compared} "
        f"({_percent(agreement.agreed, agreement.compared)})",
        f"- Cohen's kappa: {_kappa(agreement.kappa)}",
        f"- Disagreements: {agreement.disagreed}",
        f"- First decisions you later moved to the other side: {agreement.changed}",
        f"- Still disagreeing now: {agreement.still_disagree} (listed in the "
        'browser under "Person and LLM disagree")',
        "",
        "| Your first decision \\ LLM | " + " | ".join(ORDER) + " | total |",
        "|---|" + "---:|" * (len(ORDER) + 1),
    ]
    for person in ORDER:
        row = [agreement.table[person, llm] for llm in ORDER]
        lines.append(f"| {person} | " + " | ".join(map(str, row)) + f" | {sum(row)} |")
    totals = [sum(agreement.table[p, llm] for p in ORDER) for llm in ORDER]
    lines.append(
        "| total | " + " | ".join(map(str, totals)) + f" | {agreement.compared} |"
    )
    return lines


def _recall(agreement: Agreement) -> List[str]:
    """Of the records you included, how many the LLM let through."""
    lines = []
    if agreement.person_includes:
        lines.append(
            f"Of the {_records(agreement.person_includes)} you include now at "
            f"this stage, the LLM let {agreement.recalled} through (include or "
            f"borderline): recall {_percent(agreement.recalled, agreement.person_includes)}."
        )
    else:
        lines.append("You have included no record the LLM screened yet.")
    if agreement.final_includes:
        lines += [
            "",
            f"Of the {_records(agreement.final_includes)} you included at full "
            f"text, the LLM let {agreement.final_recalled} through at "
            f"title/abstract: recall "
            f"{_percent(agreement.final_recalled, agreement.final_includes)}.",
        ]
    return lines


def _not_compared(agreement: Agreement) -> List[str]:
    """Records only one screener has answered."""
    return [
        f"- Answered by the LLM, not yet decided by you: {agreement.llm_only}",
        f"- Decided by you, not answered by the LLM: {agreement.person_only}",
    ]


def methods_paragraph(agreement: Agreement, about: Dict[str, Any]) -> str:
    """A draft of the paragraph for the review's methods section."""
    subject = STAGE_SUBJECTS.get(agreement.stage, "Records were")
    text = [
        f"{subject} screened by the reviewer and, as a second screener, by a "
        f"large language model, {about['models']} (effort {about['efforts']}), "
        f"through papervisor's screen command (prompt version {about['prompts']}, "
        f"criteria version {agreement.criteria_version}), {about['when']}.",
    ]
    if agreement.stage == FULL_TEXT:
        text += _full_text_methods(agreement, about)
    else:
        text.append(
            f"For each of {_records(len(agreement.answers))} the "
            "model was given the title, year, venue and abstract with the "
            "protocol's eligibility criteria, and answered include, exclude "
            "(naming the criterion) or borderline, with a reason; it was told to "
            "answer borderline when unsure."
        )
    if about["title_only"]:
        text.append(
            f"Records with no abstract ({about['title_only']}) were screened on "
            "the title alone."
        )
    text.append(
        "Its answers were kept apart from the reviewer's decisions and shown "
        "to the reviewer only after they had decided a record."
    )
    if agreement.compared:
        text.append(
            f"On the {_records(agreement.compared)} both screened, the "
            "reviewer's first decisions and the model's answers agreed on "
            f"{agreement.agreed} "
            f"({_percent(agreement.agreed, agreement.compared)}; Cohen's kappa "
            f"{_kappa(agreement.kappa)}), counting include and borderline "
            "together against exclude."
        )
    if agreement.person_includes:
        text.append(
            f"Of the {_records(agreement.person_includes)} the reviewer finally "
            "included, "
            f"the model let {agreement.recalled} through "
            f"({_percent(agreement.recalled, agreement.person_includes)})."
        )
    if agreement.disagreed:
        text.append(
            f"The {_records(agreement.disagreed)} on which they disagreed "
            f"{_were(agreement.disagreed)} listed for the reviewer to "
            f"re-examine; the reviewer changed {agreement.changed} of their "
            "first decisions."
        )
    text.append("Every decision was the reviewer's; the model decided no record.")
    return " ".join(text)


def _full_text_methods(agreement: Agreement, about: Dict[str, Any]) -> List[str]:
    """What the model was given and asked at full text, and the limits."""
    text = [
        f"For each of {_records(len(agreement.answers))} the model was given "
        "the text extracted from the PDF, with the page of each passage "
        "marked, and the protocol's eligibility criteria. It answered "
        "include, exclude (naming the criterion) or borderline, with a "
        "reason, and had to quote the passages supporting its answer, each "
        "with its page; it was told to answer borderline when unsure.",
        "Every quote was checked against the text sent: "
        + (
            f"{_records(about['flagged'])} had an answer with a quote that was "
            "not found, was on another page, or was missing, and "
            f"{_were(about['flagged'])} flagged to the reviewer."
            if about["flagged"]
            else "all were found."
        ),
    ]
    if about["cut"]:
        text.append(
            f"For {_records(about['cut'])}, longer than {MAX_TEXT_CHARS:,} "
            "characters, the references and appendices were not sent."
        )
    missing = about.get("not_screened") or Counter()
    if missing:
        reasons = "; ".join(
            f"{count}: {REASONS[reason].split(':')[0].split(' (')[0]}"
            for reason, count in missing.items()
        )
        text.append(
            f"The model did not screen {_records(sum(missing.values()))} "
            f"({reasons}); the reviewer screened them alone."
        )
    text.append(
        "Tables and figures are often lost when text is extracted from a PDF, "
        "so the model may have missed evidence given only there."
    )
    return text


def _about(answers: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What the answers say about the model, versions, runs and dates."""
    dates = sorted(str(a.get("at") or "")[:10] for a in answers if a.get("at"))
    return {
        "models": _counts(
            Counter(str(a.get("answered_by") or a.get("model")) for a in answers)
        ),
        "efforts": _counts(Counter(str(a.get("effort")) for a in answers)),
        "prompts": _counts(Counter(str(a.get("prompt_version")) for a in answers)),
        "runs": _counts(Counter(str(a.get("run")) for a in answers)),
        "when": _when(dates),
        "title_only": sum(bool(a.get("title_only")) for a in answers),
        "flagged": sum(bool(a.get("flags")) for a in answers),
        "cut": sum(bool((a.get("text") or {}).get("cut")) for a in answers),
    }


def _when(dates: List[str]) -> str:
    """``on 2026-12-16``, ``between 2026-12-15 and 2026-12-16``, or unknown."""
    if not dates:
        return "on dates not recorded"
    if dates[0] == dates[-1]:
        return f"on {dates[0]}"
    return f"between {dates[0]} and {dates[-1]}"


def _counts(counter: "Counter[str]") -> str:
    """``a`` when there is one value, else ``a (3), b (1)``."""
    if len(counter) == 1:
        return next(iter(counter))
    return ", ".join(f"{value} ({count})" for value, count in counter.most_common())


def _records(count: int) -> str:
    """``1 record``, ``2 records``."""
    return f"{count} record{'' if count == 1 else 's'}"


def _were(count: int) -> str:
    """``was`` for one, ``were`` for others."""
    return "was" if count == 1 else "were"


def _percent(part: int, whole: int) -> str:
    """``90%``, rounded to a whole number."""
    return f"{round(100 * part / whole)}%"


def _kappa(kappa: Optional[float]) -> str:
    """Kappa to two decimals, or why it is not defined."""
    if kappa is None:
        return "not defined (both screeners gave one answer to every record)"
    return f"{kappa:.2f}"


__all__ = ["Report", "ReportError", "free_path", "methods_paragraph", "write_report"]
