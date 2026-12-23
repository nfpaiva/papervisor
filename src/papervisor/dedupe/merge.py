"""Turn a group of matching records into one corpus record.

Metadata comes from the most complete record (ties: OpenAlex, Semantic
Scholar, arXiv, Publish or Perish, then the latest run), each empty field
filled from the next one. A record already in the corpus keeps its
``record_id``, its screening and full-text fields, and any field another
tool added; its other ids are kept in ``aliases``.
"""

import json
from typing import Any, Dict, List, Optional, Tuple

from ..identifiers import make_record_id
from ..search.records import FULLTEXT_FIELDS, SCREENING_FIELDS
from .corpus import RUN_FIELD
from .matching import Item

METADATA_FIELDS = (
    "doi",
    "title",
    "authors",
    "year",
    "venue",
    "venue_type",
    "abstract",
    "url",
    "oa_pdf_url",
    "cited_by_count",
    "is_preprint",
)
SOURCE_PRIORITY = (
    "openalex",
    "semantic_scholar",
    "arxiv",
    "gscholar_pop",
    "gscholar_serpapi",
)
FIELD_ORDER = (
    "record_id",
    "aliases",
    *METADATA_FIELDS,
    "source_ids",
    "found_by",
    "snowball",
    "related",
    *SCREENING_FIELDS,
    *FULLTEXT_FIELDS,
)


def merge_group(members: List[Item]) -> Dict[str, Any]:
    """Return the corpus record for one group (``related`` is set later)."""
    existing = next((item.data for item in members if item.existing), None)
    ranked = sorted((m for m in members if not m.existing), key=_run, reverse=True)
    ranked.sort(key=_rank)  # stable: equal ranks stay latest-run first
    sources = [item.data for item in ranked] + ([existing] if existing else [])
    record: Dict[str, Any] = {
        name: _first_filled(sources, name) for name in METADATA_FIELDS
    }
    record["is_preprint"] = bool(record["is_preprint"])
    record["record_id"] = (existing or {}).get("record_id") or make_record_id(
        record["doi"], record["title"], record["year"]
    )
    record["aliases"] = _aliases(members, record["record_id"])
    record["source_ids"] = _merged_source_ids(sources)
    record["found_by"] = _union(sources, "found_by", _found_by_key)
    record["snowball"] = _union(sources, "snowball", _json_key)
    record["related"] = _union(sources, "related", _json_key)
    for name in SCREENING_FIELDS + FULLTEXT_FIELDS:
        record[name] = (existing or {}).get(name)
    return _ordered(record, existing)


def _found(item: Item) -> Dict[str, Any]:
    """Where a record was found: its first found_by entry, else snowball entry."""
    entries = item.data.get("found_by") or item.data.get("snowball") or [{}]
    found: Dict[str, Any] = entries[0]
    return found


def _run(item: Item) -> str:
    """The run a record comes from."""
    return str(_found(item).get("run") or item.data.get(RUN_FIELD) or "")


def _rank(item: Item) -> Tuple[int, int]:
    """Sort key: most complete record first, then by source priority."""
    filled = sum(1 for name in METADATA_FIELDS[:-1] if _filled(item.data.get(name)))
    source = _found(item).get("source", "")
    priority = (
        SOURCE_PRIORITY.index(source)
        if source in SOURCE_PRIORITY
        else len(SOURCE_PRIORITY)
    )
    return (-filled, priority)


def _filled(value: Any) -> bool:
    """Whether a field has a value (not None, '' or an empty list)."""
    return value not in (None, "", [], {})


def _first_filled(sources: List[Dict[str, Any]], name: str) -> Any:
    """The first non-empty value of a field, in rank order."""
    return next((source[name] for source in sources if _filled(source.get(name))), None)


def _aliases(members: List[Item], record_id: Optional[str]) -> List[str]:
    """Every other id the group's records go by."""
    ids = set()
    for item in members:
        ids.update(item.id_keys())
    ids.discard(record_id or "")
    return sorted(ids)


def _merged_source_ids(sources: List[Dict[str, Any]]) -> Dict[str, str]:
    """Each source's identifier; the best-ranked record wins a conflict."""
    merged: Dict[str, str] = {}
    for source in sources:
        for name, value in (source.get("source_ids") or {}).items():
            merged.setdefault(name, value)
    return dict(sorted(merged.items()))


def _union(sources: List[Dict[str, Any]], name: str, key: Any) -> List[Any]:
    """The distinct entries of a list field across records, sorted."""
    entries: Dict[Any, Any] = {}
    for source in sources:
        for entry in source.get(name) or []:
            entries.setdefault(key(entry), entry)
    return [entries[k] for k in sorted(entries)]


def _found_by_key(entry: Dict[str, Any]) -> Tuple[str, str, str]:
    """Sort found_by entries by run, then source, then query."""
    return (
        str(entry.get("run", "")),
        str(entry.get("source", "")),
        str(entry.get("query_id", "")),
    )


def _json_key(entry: Any) -> str:
    """A stable key for any JSON value."""
    return json.dumps(entry, sort_keys=True)


def _ordered(
    record: Dict[str, Any], existing: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """Contract fields in order, then fields other tools added, unchanged."""
    ordered = {name: record.get(name) for name in FIELD_ORDER}
    for name, value in (existing or {}).items():
        if name not in ordered:
            ordered[name] = value
    return ordered
