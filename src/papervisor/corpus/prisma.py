"""PRISMA 2020 flow counts, computed from corpus.jsonl.

Identification counts the records each search source returned: a record
counts once for every query of every source that found it (found again by
a later run of the same query, once), then the duplicates merged away.
Records added by snowballing (#34) are counted as found by other methods.
Screening follows each record's current decision per stage (see
:mod:`.screening`): title/abstract, then full text for those included or
borderline at title/abstract.
"""

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..dedupe.corpus import atomic_write
from .screening import (
    BORDERLINE,
    EXCLUDE,
    FULL_TEXT,
    INCLUDE,
    TITLE_ABSTRACT,
    effective_decisions,
)

PRISMA_JSON = "prisma.json"
UNSPECIFIED = "(no criterion)"
NOT_RETRIEVED = frozenset({"not_found", "not_retrieved", "failed"})


def compute_prisma(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Return the PRISMA counts for a corpus."""
    searched = [r for r in records if r.get("found_by")]
    snowballed = [r for r in records if not r.get("found_by") and r.get("snowball")]
    per_source: Counter = Counter()
    for record in searched:
        # One per search (source and query) that returned the record; the
        # same search run again does not count twice.
        searches = {(f.get("source"), f.get("query_id")) for f in record["found_by"]}
        per_source.update(source for source, _ in searches)
    identified = sum(per_source.values())
    screened = searched + snowballed
    # A full-text decision implies the record passed title/abstract screening.
    decisions = [effective_decisions(record) for record in screened]
    title_abstract = _stage(decisions, TITLE_ABSTRACT)
    sought = [
        (record, d)
        for record, d in zip(screened, decisions)
        if d.get(TITLE_ABSTRACT, {}).get("decision") in (INCLUDE, BORDERLINE)
    ]
    # A report that could not be retrieved leaves the flow (PRISMA's "not
    # retrieved" box), unless it was assessed after all.
    retrieved = [
        d
        for record, d in sought
        if FULL_TEXT in d or record.get("fulltext_status") not in NOT_RETRIEVED
    ]
    full_text = _stage(retrieved, FULL_TEXT)
    return {
        "identification": {
            "databases": dict(sorted(per_source.items())),
            "records_identified": identified,
            "duplicates_removed": identified - len(searched),
            "other_methods": {"snowballing": len(snowballed)},
        },
        "screening": {"records_screened": len(screened), **title_abstract},
        "eligibility": {
            "reports_sought": len(sought),
            "reports_not_retrieved": len(sought) - len(retrieved),
            "reports_assessed": full_text["decided"],
            **full_text,
        },
        "included": {"studies": full_text["included"]},
    }


def _stage(decisions: List[Dict[str, Dict[str, Any]]], stage: str) -> Dict[str, Any]:
    """Counts of the current decisions at one stage."""
    at_stage = [d[stage] for d in decisions if stage in d]
    by_decision = Counter(entry.get("decision") for entry in at_stage)
    criteria = Counter(
        entry.get("criterion") or UNSPECIFIED
        for entry in at_stage
        if entry.get("decision") == EXCLUDE
    )
    return {
        "decided": len(at_stage),
        "awaiting": len(decisions) - len(at_stage),
        "included": by_decision[INCLUDE],
        "borderline": by_decision[BORDERLINE],
        "excluded": by_decision[EXCLUDE],
        "excluded_by_criterion": dict(sorted(criteria.items())),
    }


def write_prisma(
    out_dir: Path,
    records: List[Dict[str, Any]],
    protocol_id: str,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compute the counts and write prisma.json; return what was written."""
    prisma = {
        "protocol": protocol_id,
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        **compute_prisma(records),
    }
    with atomic_write(Path(out_dir) / PRISMA_JSON) as handle:
        handle.write(json.dumps(prisma, indent=2, ensure_ascii=False) + "\n")
    return prisma


def render_prisma(prisma: Dict[str, Any]) -> str:
    """The counts as indented text, in the order of the PRISMA flow diagram."""
    ident, screen = prisma["identification"], prisma["screening"]
    elig = prisma["eligibility"]
    lines = ["Identification"]
    lines += [f"  {source:<28}{n:>7}" for source, n in ident["databases"].items()]
    lines += [
        f"  {'records identified':<28}{ident['records_identified']:>7}",
        f"  {'duplicates removed':<28}{ident['duplicates_removed']:>7}",
        f"  {'added by snowballing':<28}{ident['other_methods']['snowballing']:>7}",
        "Screening (title/abstract)",
        f"  {'records screened':<28}{screen['records_screened']:>7}",
    ]
    lines += _render_stage(screen)
    lines += [
        "Eligibility (full text)",
        f"  {'reports sought':<28}{elig['reports_sought']:>7}",
        f"  {'reports not retrieved':<28}{elig['reports_not_retrieved']:>7}",
        f"  {'reports assessed':<28}{elig['reports_assessed']:>7}",
    ]
    lines += _render_stage(elig)
    lines += ["Included", f"  {'studies':<28}{prisma['included']['studies']:>7}"]
    return "\n".join(lines)


def _render_stage(stage: Dict[str, Any]) -> List[str]:
    """Lines for one stage's decisions."""
    lines = [
        f"  {'excluded':<28}{stage['excluded']:>7}",
    ]
    lines += [
        f"    {criterion:<26}{n:>7}"
        for criterion, n in stage["excluded_by_criterion"].items()
    ]
    lines += [
        f"  {'borderline':<28}{stage['borderline']:>7}",
        f"  {'awaiting a decision':<28}{stage['awaiting']:>7}",
    ]
    return lines
