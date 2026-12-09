"""The deduplication report: what was merged, linked, or left for a person.

``dedupe_report.json`` is for tools (PRISMA counts in #35 read it);
``dedupe_report.md`` is for spot checks. Only merges between records with
different ids are listed: the same record found again (by another query or
a later run) is counted but not shown.
"""

import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

from .corpus import atomic_write
from .matching import Clustering, Item, Match

REPORT_JSON = "dedupe_report.json"
REPORT_MD = "dedupe_report.md"


def build_report(
    items: List[Item],
    clustering: Clustering,
    records: List[Dict[str, Any]],
    record_of: Dict[int, int],
    context: Dict[str, Any],
) -> Dict[str, Any]:
    """Return the report as a JSON-ready dict."""
    incoming = [i for i, item in enumerate(items) if not item.existing]
    with_incoming = {record_of[i] for i in incoming}
    existing_records = {record_of[i] for i, item in enumerate(items) if item.existing}
    links = _distinct_pairs(clustering.links, record_of)
    refused = _distinct_pairs(clustering.refused, record_of)
    counts = {
        "runs": len(context["runs"]),
        "records_in": len(incoming),
        "duplicates_merged": len(incoming) - len(with_incoming),
        "corpus_before": context["corpus_before"],
        "corpus_after": len(records),
        "new_records": len(set(range(len(records))) - existing_records),
        "merged_by_rule": _merges_by_rule(items, clustering.merges),
        "preprint_links": len(links),
        "possible_duplicates": len(refused),
    }
    return {
        **context,
        "counts": counts,
        "merged_groups": _merged_groups(items, clustering, records, record_of),
        "preprint_links": [
            _pair_entry(records, pair, match) for pair, match in links.items()
        ],
        "possible_duplicates": [
            {**_pair_entry(records, pair, match), "reason": match.reason}
            for pair, match in refused.items()
        ],
    }


def _merges_by_rule(items: List[Item], merges: List[Match]) -> Dict[str, int]:
    """Merges between records with different ids, counted per rule."""
    counts = Counter(
        m.rule
        for m in merges
        if items[m.first].computed_id != items[m.second].computed_id
    )
    return dict(sorted(counts.items()))


def _distinct_pairs(
    matches: List[Match], record_of: Dict[int, int]
) -> Dict[Tuple[int, int], Match]:
    """Each pair of different records once, with the first match that joined them."""
    pairs: Dict[Tuple[int, int], Match] = {}
    for match in matches:
        first, second = sorted((record_of[match.first], record_of[match.second]))
        if first != second:
            pairs.setdefault((first, second), match)
    return pairs


def _pair_entry(
    records: List[Dict[str, Any]], pair: Tuple[int, int], match: Match
) -> Dict[str, Any]:
    """Two records side by side, for a link or a possible duplicate."""
    return {
        "rule": match.rule,
        "records": [_summary(records[index]) for index in pair],
    }


def _summary(record: Dict[str, Any]) -> Dict[str, Any]:
    """The fields a person needs to tell two records apart."""
    return {
        "record_id": record.get("record_id"),
        "title": record.get("title"),
        "year": record.get("year"),
        "doi": record.get("doi"),
        "is_preprint": record.get("is_preprint"),
        "first_author": (record.get("authors") or [None])[0],
    }


def _merged_groups(
    items: List[Item],
    clustering: Clustering,
    records: List[Dict[str, Any]],
    record_of: Dict[int, int],
) -> List[Dict[str, Any]]:
    """Groups that joined records with different ids, with the rules used."""
    rules: Dict[int, Set[str]] = {}
    for match in clustering.merges:
        rules.setdefault(record_of[match.first], set()).add(match.rule)
    members_of: Dict[int, List[int]] = {}
    for item_index, record_index in record_of.items():
        if record_index in rules:
            members_of.setdefault(record_index, []).append(item_index)
    groups = []
    for index in sorted(rules):
        variants = _variants([items[i] for i in members_of[index]])
        if len(variants) > 1:
            groups.append(
                {
                    "record_id": records[index]["record_id"],
                    "title": records[index].get("title"),
                    "rules": sorted(rules[index]),
                    "variants": variants,
                }
            )
    return groups


def _variants(members: List[Item]) -> List[Dict[str, Any]]:
    """One entry per distinct id among a group's records, with where found."""
    by_id: Dict[str, Dict[str, Any]] = {}
    for item in members:
        key = item.computed_id or ""
        entry = by_id.setdefault(
            key,
            {
                "id": key or None,
                "title": item.data.get("title"),
                "year": item.data.get("year"),
                "doi": item.doi,
                "found_by": [],
                "in_corpus": False,
            },
        )
        entry["in_corpus"] = entry["in_corpus"] or item.existing
        if not item.existing:
            entry["found_by"].extend(
                f"{f.get('source')}/{f.get('query_id')}"
                for f in item.data.get("found_by") or []
            )
            entry["found_by"].extend(
                f"{s.get('source')}/snowball" for s in item.data.get("snowball") or []
            )
    for entry in by_id.values():
        entry["found_by"] = sorted(set(entry["found_by"]))
    return [by_id[key] for key in sorted(by_id)]


def write_report(out_dir: Path, report: Dict[str, Any]) -> List[Path]:
    """Write dedupe_report.json and dedupe_report.md; return their paths."""
    json_path, md_path = out_dir / REPORT_JSON, out_dir / REPORT_MD
    with atomic_write(json_path) as handle:
        handle.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    with atomic_write(md_path) as handle:
        handle.write(render_markdown(report))
    return [json_path, md_path]


def render_markdown(report: Dict[str, Any]) -> str:
    """The report as Markdown, for reading and spot checks."""
    counts = report["counts"]
    lines = [
        "# Deduplication report",
        "",
        f"Generated {report['generated_at']} from {counts['runs']} run(s): "
        + (", ".join(report["runs"]) or "none")
        + ".",
    ]
    if report["skipped_runs"]:
        lines.append(
            "Skipped (no run.json, probably interrupted): "
            + ", ".join(report["skipped_runs"])
            + "."
        )
    rules = ", ".join(f"{k} {v}" for k, v in counts["merged_by_rule"].items())
    lines += [
        "",
        "| | |",
        "|---|---|",
        f"| Records from runs | {counts['records_in']} |",
        f"| Duplicates merged | {counts['duplicates_merged']} |",
        f"| Corpus before / after | {counts['corpus_before']} / {counts['corpus_after']} |",
        f"| New records | {counts['new_records']} |",
        f"| Merges by rule (different ids) | {rules or 'none'} |",
        f"| Preprint links | {counts['preprint_links']} |",
        f"| Possible duplicates, not merged | {counts['possible_duplicates']} |",
    ]
    lines += _md_possible_duplicates(report["possible_duplicates"])
    lines += _md_merged_groups(report["merged_groups"])
    lines += _md_links(report["preprint_links"])
    return "\n".join(lines) + "\n"


def _md_possible_duplicates(pairs: List[Dict[str, Any]]) -> List[str]:
    """Pairs that matched but were kept apart: these need a person."""
    if not pairs:
        return []
    lines = [
        "",
        f"## Possible duplicates, not merged ({len(pairs)})",
        "",
        "These matched a rule but were kept apart: merging them would join two "
        "corpus records (each may carry screening decisions) or two different "
        "DOIs (often a conference paper and its journal version). Check each "
        "pair and screen them accordingly.",
        "",
        "| Rule | Reason | Record | Record |",
        "|---|---|---|---|",
    ]
    for pair in pairs:
        a, b = pair["records"]
        lines.append(f"| {pair['rule']} | {pair['reason']} | {_cell(a)} | {_cell(b)} |")
    return lines


def _md_merged_groups(groups: List[Dict[str, Any]]) -> List[str]:
    """Merges between records with different ids, for spot checks."""
    if not groups:
        return []
    lines = ["", f"## Merged groups ({len(groups)})", ""]
    for group in groups:
        lines += [
            f"### {_escape(group['title'] or '(no title)')}",
            "",
            f"`{group['record_id']}`, merged by: {', '.join(group['rules'])}",
            "",
            "| Id | Year | DOI | Found by | Title |",
            "|---|---|---|---|---|",
        ]
        for variant in group["variants"]:
            found = ", ".join(variant["found_by"])
            if variant["in_corpus"]:
                found = "corpus" + (f", {found}" if found else "")
            lines.append(
                f"| `{variant['id']}` | {variant['year'] or ''} | "
                f"{variant['doi'] or ''} | {found} | {_escape(variant['title'] or '')} |"
            )
        lines.append("")
    return lines


def _md_links(links: List[Dict[str, Any]]) -> List[str]:
    """Preprints linked to their published versions."""
    if not links:
        return []
    lines = [
        "",
        f"## Preprint links ({len(links)})",
        "",
        "Kept as separate records, each pointing to the other in `related`.",
        "",
        "| Rule | Record | Record |",
        "|---|---|---|",
    ]
    for link in links:
        a, b = link["records"]
        lines.append(f"| {link['rule']} | {_cell(a)} | {_cell(b)} |")
    return lines


def _cell(summary: Dict[str, Any]) -> str:
    """A record summary in one table cell."""
    kind = "preprint" if summary.get("is_preprint") else "published"
    return (
        f"`{summary['record_id']}` {_escape(summary.get('title') or '')} "
        f"({summary.get('year') or '?'}, {kind})"
    )


def _escape(text: str) -> str:
    """Make text safe inside a Markdown table cell."""
    return " ".join(str(text).split()).replace("|", "\\|")
