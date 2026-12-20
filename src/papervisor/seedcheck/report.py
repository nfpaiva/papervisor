"""The seed check's report: seed_check.json for tools, seed_check.md to read.

The JSON lists every paper with the ``query/source`` columns that found it
and, for a missed one, what is known about it and why it was perhaps
missed. It is the input a later review of the search strategy can read.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..dedupe.corpus import atomic_write
from .runner import SEEDS, PaperResult, SeedCheck

SEED_CHECK_JSON = "seed_check.json"
SEED_CHECK_MD = "seed_check.md"
FOUND, MISSED, NOT_RUN = "✓", "·", "not run"
WEAK_NOTE = (
    "The protocol has no 'validation' list, so its seeds were checked. This is "
    "weaker: a seed found by reading these search results tests nothing. List "
    "papers known before searching under 'validation'."
)


def methods_sentence(check: SeedCheck) -> str:
    """A sentence for the methods section, naming the papers missed."""
    protocol = check.protocol
    what = (
        "seed papers"
        if check.checked == SEEDS
        else "papers known in advance to be relevant"
    )
    sentence = (
        f"The search found {check.found} of {len(check.papers)} {what} "
        f"(protocol {protocol.id} version {protocol.version})."
    )
    if check.missed:
        sentence += " Not found: " + "; ".join(p.label for p in check.missed) + "."
    return sentence


def notes(check: SeedCheck) -> List[str]:
    """What the reader should know about how far the check goes."""
    found: List[str] = [WEAK_NOTE] if check.checked == SEEDS else []
    not_run = [c.label for c in check.columns if not c.was_run]
    if not_run:
        found.append("Not searched successfully yet: " + ", ".join(not_run) + ".")
    stale = [f"{c.label} (run {c.run_id})" for c in check.columns if c.stale]
    if stale:
        found.append(
            "Searched with an older version of the query; run the search again: "
            + ", ".join(stale)
            + "."
        )
    if check.skipped_runs:
        found.append("Runs skipped: " + ", ".join(check.skipped_runs) + ".")
    return found


def to_dict(check: SeedCheck, now: datetime) -> Dict[str, Any]:
    """The whole report as JSON-ready data."""
    protocol = check.protocol
    return {
        "generated_at": now.isoformat(),
        "protocol": {"id": protocol.id, "version": protocol.version},
        "checked": check.checked,
        "columns": [
            {
                "query_id": c.query_id,
                "source": c.source,
                "run": c.run_id,
                "stale": c.stale,
                "capped": c.capped,
            }
            for c in check.columns
        ],
        "papers": [_paper_dict(paper) for paper in check.papers],
        "summary": {"found": check.found, "total": len(check.papers)},
        "notes": notes(check),
        "methods_sentence": methods_sentence(check),
    }


def _paper_dict(paper: PaperResult) -> Dict[str, Any]:
    """One paper's entry."""
    meta = paper.meta
    return {
        "label": paper.label,
        "doi": paper.seed.doi,
        "title": paper.seed.title,
        "year": paper.seed.year,
        "found": paper.found,
        "found_by": paper.found_by,
        "marks": dict(paper.marks),
        "metadata": (
            None
            if meta is None
            else {
                "title": meta.title,
                "abstract": meta.abstract,
                "year": meta.year,
                "language": meta.language,
                "from": list(meta.origins),
            }
        ),
        "indexed": dict(paper.indexed),
        "reasons": [reason.to_dict() for reason in paper.reasons],
        "notes": list(paper.notes),
    }


def to_markdown(check: SeedCheck) -> str:
    """The report to read: table, summary, notes, misses, methods sentence."""
    lines = [
        f"# Seed check: {check.protocol.id} version {check.protocol.version}",
        "",
        *_table(check),
        "",
        f"**Found by at least one search: {check.found} of {len(check.papers)}**",
    ]
    general = notes(check)
    if general:
        lines += ["", *(f"- {note}" for note in general)]
    for paper in check.missed:
        lines += ["", f"## Not found: {paper.label}", ""]
        lines += [f"- {_reason_line(r.text, r.scope)}" for r in paper.reasons]
        lines += [f"- note: {note}" for note in paper.notes]
        if paper.meta and paper.meta.origins:
            lines.append(f"- details from: {', '.join(paper.meta.origins)}")
    lines += ["", "## For the methods section", "", methods_sentence(check), ""]
    return "\n".join(lines)


def _table(check: SeedCheck) -> List[str]:
    """One row per paper, one column per query and source."""
    labels = [c.label for c in check.columns]
    rows = [
        "| Paper | " + " | ".join(labels) + " |",
        "|---|" + "---|" * len(labels),
    ]
    for paper in check.papers:
        marks = [_mark(paper.marks[label]) for label in labels]
        rows.append(f"| {_cell(paper.label)} | " + " | ".join(marks) + " |")
    return rows


def _mark(value: Optional[bool]) -> str:
    """The table mark for found, missed or not run."""
    if value is None:
        return NOT_RUN
    return FOUND if value else MISSED


def _cell(text: str) -> str:
    """Text safe inside a markdown table cell."""
    return text.replace("|", "\\|")


def _reason_line(text: str, scope: List[str]) -> str:
    """A reason with the queries or sources it concerns."""
    return f"{text} ({', '.join(scope)})" if scope else text


def write_report(check: SeedCheck, out_dir: Path, now: datetime) -> List[Path]:
    """Write seed_check.json and seed_check.md into ``out_dir``."""
    json_path, md_path = out_dir / SEED_CHECK_JSON, out_dir / SEED_CHECK_MD
    with atomic_write(json_path) as handle:
        json.dump(to_dict(check, now), handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    with atomic_write(md_path) as handle:
        handle.write(to_markdown(check))
    return [json_path, md_path]
