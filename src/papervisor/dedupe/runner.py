"""``papervisor dedupe``: merge every run's records into corpus.jsonl.

The corpus is rebuilt from the existing corpus.jsonl plus the records of
every run, so running it again gives the same corpus, and a new run only
adds or enriches records. Records already in the corpus are never dropped
and keep their ids and screening decisions.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..identifiers import normalize_doi
from ..corpus.prisma import PRISMA_JSON, write_prisma
from ..corpus.screening import corpus_problems
from ..progress import STEP, ProgressFn, emit
from .corpus import (
    CORPUS_JSONL,
    DedupeError,
    RunRecords,
    load_runs,
    read_jsonl,
    write_corpus,
)
from .matching import PREPRINT_OF, PUBLISHED_AS, Clustering, Item, Match, cluster
from .merge import merge_group
from .report import build_report, write_report


@dataclass
class DedupeResult:
    """The new corpus and the report describing how it was formed."""

    records: List[Dict[str, Any]]
    report: Dict[str, Any]
    written: List[Path] = field(default_factory=list)

    @property
    def counts(self) -> Dict[str, Any]:
        """The report's counts."""
        counts: Dict[str, Any] = self.report["counts"]
        return counts


def run_dedupe(
    protocol_id: str,
    out_dir: Path,
    dry_run: bool = False,
    now: Optional[datetime] = None,
    progress: Optional[ProgressFn] = None,
) -> DedupeResult:
    """Deduplicate ``out_dir``'s runs into its corpus; write unless ``dry_run``.

    Raises :class:`DedupeError`, before writing anything, if the screening
    data kept from the corpus is invalid: the PRISMA counts need it sound.
    ``progress`` is told of each run read and when the merge starts.
    """
    out_dir = Path(out_dir)
    existing = read_jsonl(out_dir / CORPUS_JSONL)
    runs = load_runs(out_dir, protocol_id, progress)
    items = [Item(record, existing=True) for record in existing]
    items += [Item(record) for record in runs.records]
    emit(
        progress,
        STEP,
        f"Merging {len(runs.records)} records from {len(runs.runs)} run(s) with "
        f"{len(existing)} already in the corpus ...",
        records=len(runs.records),
        runs=len(runs.runs),
        corpus=len(existing),
    )
    clustering = cluster(items)
    records, record_of = _merge_groups(items, clustering)
    _link_versions(records, record_of, items, clustering.links)
    _resolve_snowball(records)
    report = build_report(
        items,
        clustering,
        records,
        record_of,
        _context(runs, existing, now or datetime.now(timezone.utc)),
    )
    problems = corpus_problems(records)
    if problems:
        raise DedupeError(
            f"invalid screening data in {CORPUS_JSONL}; fix it (or re-import the "
            "decisions with 'papervisor import-decisions') and run again:\n  "
            + "\n  ".join(problems)
        )
    result = DedupeResult(records=records, report=report)
    if not dry_run:
        write_corpus(out_dir, records)
        write_prisma(out_dir, records, protocol_id, now)
        result.written = [
            out_dir / CORPUS_JSONL,
            out_dir / "corpus.csv",
            *write_report(out_dir, report),
            out_dir / PRISMA_JSON,
        ]
    return result


def _merge_groups(
    items: List[Item], clustering: Clustering
) -> Tuple[List[Dict[str, Any]], Dict[int, int]]:
    """Merge each group; return the records and each item's record index.

    Groups come in order of their first item, so corpus records keep their
    order and new records follow in the order they were found.
    """
    records: List[Dict[str, Any]] = []
    record_of: Dict[int, int] = {}
    in_corpus: List[bool] = []
    for group in sorted(clustering.groups, key=min):
        for index in group:
            record_of[index] = len(records)
        members = [items[index] for index in group]
        records.append(merge_group(members))
        in_corpus.append(any(item.existing for item in members))
    _make_ids_unique(records, in_corpus, items)
    return records, record_of


def _make_ids_unique(
    records: List[Dict[str, Any]], in_corpus: List[bool], items: List[Item]
) -> None:
    """Give a new record whose id is taken the id plus ``#2``, ``#3``...

    Two different records can compute the same id: a ``t:`` id hashes only
    the title and year, so two papers called "Introduction" from one year
    share it. Corpus records keep their ids; their aliases are reserved too.
    """
    taken: Set[str] = set()
    for item in items:
        if item.existing:
            taken.update(item.id_keys())
    for record, fixed in zip(records, in_corpus):
        if record["record_id"] in taken and not fixed:
            base, number = record["record_id"], 2
            while f"{base}#{number}" in taken:
                number += 1
            record["record_id"] = f"{base}#{number}"
        taken.add(record["record_id"])
    ids = {record["record_id"] for record in records}
    for record in records:  # an alias must not name another record
        record["aliases"] = [a for a in record["aliases"] if a not in ids]


def _link_versions(
    records: List[Dict[str, Any]],
    record_of: Dict[int, int],
    items: List[Item],
    links: List[Match],
) -> None:
    """Add preprint_of / published_as links, and resolve DOI-only links."""
    for link in links:
        first, second = record_of[link.first], record_of[link.second]
        if first == second:
            continue
        if not items[link.first].is_preprint:
            first, second = second, first
        _add_related(records[first], PREPRINT_OF, records[second])
        _add_related(records[second], PUBLISHED_AS, records[first])
    by_doi = {r["doi"]: r for r in records if r.get("doi")}
    for record in records:
        record["related"] = _resolved(record, by_doi)


def _add_related(record: Dict[str, Any], relation: str, other: Dict[str, Any]) -> None:
    """Append one link to ``record['related']``."""
    entry = {"relation": relation, "record_id": other["record_id"]}
    if other.get("doi"):
        entry["doi"] = other["doi"]
    record["related"].append(entry)


def _resolved(
    record: Dict[str, Any], by_doi: Dict[str, Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """The record's links, DOI-only ones given a record id, without repeats."""
    seen: Set[Tuple[str, str]] = set()
    resolved = []
    for entry in record.get("related") or []:
        entry = dict(entry)
        doi = normalize_doi(str(entry.get("doi") or ""))
        if doi:
            entry["doi"] = doi
        target = by_doi.get(doi or "")
        if not entry.get("record_id") and target is not None:
            entry["record_id"] = target["record_id"]
        if entry.get("record_id") == record["record_id"]:
            continue
        key = (str(entry.get("relation")), str(entry.get("record_id") or doi))
        if key not in seen:
            seen.add(key)
            resolved.append(entry)
    return sorted(
        resolved,
        key=lambda e: (str(e.get("relation")), str(e.get("record_id") or e.get("doi"))),
    )


def _resolve_snowball(records: List[Dict[str, Any]]) -> None:
    """Point each snowball entry at the record its seed was merged into.

    A snowball run names each seed by the id its metadata gave and by its
    source id (``from_source_id``). Two seeds can share a ``t:`` id, and
    after merging an id may be another record's alias, so the source id
    decides when exactly one record holds it; the aliases otherwise. The
    source id is then dropped: the corpus keeps ``{from_record_id,
    direction, source}``.
    """
    canonical: Dict[str, str] = {}
    by_source: Dict[str, Optional[str]] = {}
    for record in records:
        for alias in record.get("aliases") or []:
            canonical.setdefault(alias, record["record_id"])
        for key in Item(record).source_keys():
            seen = by_source.setdefault(key, record["record_id"])
            if seen != record["record_id"]:
                by_source[key] = None  # held by two records: ambiguous
    for record in records:
        entries: Dict[str, Dict[str, Any]] = {}
        for entry in record.get("snowball") or []:
            entry = dict(entry)
            via = str(entry.pop("from_source_id", "") or "").lower()
            seed = entry.get("from_record_id")
            target = by_source.get(via) or canonical.get(str(seed))
            if target:
                entry["from_record_id"] = target
            entries.setdefault(json.dumps(entry, sort_keys=True), entry)
        record["snowball"] = [entries[key] for key in sorted(entries)]


def _context(
    runs: RunRecords, existing: List[Dict[str, Any]], now: datetime
) -> Dict[str, Any]:
    """What the report needs to know about the inputs."""
    return {
        "generated_at": now.isoformat(),
        "runs": runs.runs,
        "skipped_runs": runs.skipped,
        "corpus_before": len(existing),
    }
