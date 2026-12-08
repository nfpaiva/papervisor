"""Read a legacy ``search_queries.yaml`` as a Protocol.

Legacy files describe searches already run by hand in Publish or Perish
against Google Scholar. Each query becomes a raw ``gscholar_pop`` query whose
string is kept exactly as written.
"""

from typing import Any, Mapping, Optional

from .model import FORMAT_LEGACY, GSCHOLAR_POP, Composition, Protocol
from .validation import SLUG_HINT, SLUG_PATTERN, ErrorCollector, ProtocolError

LEGACY_VERSION = "legacy"
LANGUAGE_CODES = {
    "english": "en",
    "portuguese": "pt",
    "spanish": "es",
    "french": "fr",
    "german": "de",
    "italian": "it",
}


def protocol_from_search_queries(
    data: Mapping[str, Any], origin: str, default_id: str
) -> Protocol:
    """Convert a parsed legacy ``search_queries.yaml`` into a Protocol.

    ``default_id`` is used when the file has no ``project_info.project_id``.
    """
    entries = data.get("search_queries")
    if not isinstance(entries, list) or not entries:
        raise ProtocolError(origin, ["search_queries: must be a non-empty list"])
    errors = ErrorCollector()
    queries: dict[str, Composition] = {}
    for index, entry in enumerate(entries):
        where = f"search_queries[{index}]"
        composition = _composition_from_entry(entry, where, errors)
        if composition is None:
            continue
        if composition.id in queries:
            errors.add(f"{where}.id", f"duplicate query id {composition.id!r}")
        queries[composition.id] = composition
    info = data.get("project_info")
    info = info if isinstance(info, dict) else {}
    protocol_id = _project_id(info, default_id)
    if not SLUG_PATTERN.match(protocol_id):
        errors.add(
            "project_info.project_id",
            f"is missing and the folder name {protocol_id!r} is not a valid id "
            f"({SLUG_HINT}); add project_info.project_id to the file",
        )
    errors.raise_if_any(origin)
    return Protocol(
        id=protocol_id,
        version=LEGACY_VERSION,
        title=_text(info.get("title")),
        sources=(GSCHOLAR_POP,),
        blocks={},
        queries=queries,
        language=_common_language(entries),
        format=FORMAT_LEGACY,
    )


def _composition_from_entry(
    entry: Any, where: str, errors: ErrorCollector
) -> Optional[Composition]:
    """Convert one legacy query entry into a raw composition."""
    if not isinstance(entry, dict):
        errors.add(where, "must be a mapping")
        return None
    query_id, query = entry.get("id"), entry.get("query")
    if not isinstance(query_id, str) or not SLUG_PATTERN.match(query_id):
        errors.add(f"{where}.id", f"{SLUG_HINT} (got {query_id!r})")
        return None
    if not isinstance(query, str) or not query.strip():
        errors.add(f"{where}.query", "must be a non-empty query string")
        return None
    return Composition(
        id=query_id,
        raw={GSCHOLAR_POP: query.strip()},
        title=_text(entry.get("topic")),
        max_results=_max_results(entry),
        pop_csv=_results_path(entry),
    )


def _results_path(entry: Mapping[str, Any]) -> Optional[str]:
    """Return the query's Publish or Perish export, under ``results/``."""
    results_file = _text(entry.get("results_file"))
    return f"results/{results_file}" if results_file else None


def _filters(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return an entry's ``filters`` mapping, or an empty one."""
    filters = entry.get("filters")
    return filters if isinstance(filters, dict) else {}


def _max_results(entry: Mapping[str, Any]) -> Optional[int]:
    """Return the entry's ``filters.maximum_results`` if it is usable."""
    value = _filters(entry).get("maximum_results")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _common_language(entries: list[Any]) -> Optional[str]:
    """Return the ISO code of the language all entries share, if any."""
    names = {
        str(_filters(entry).get("language", "")).strip().lower()
        for entry in entries
        if isinstance(entry, dict)
    }
    codes = {LANGUAGE_CODES.get(name) for name in names}
    return codes.pop() if len(codes) == 1 else None


def _project_id(info: Mapping[str, Any], default_id: str) -> str:
    """Return ``project_info.project_id`` if valid, else ``default_id``."""
    project_id = info.get("project_id")
    if isinstance(project_id, str) and SLUG_PATTERN.match(project_id):
        return project_id
    return default_id


def _text(value: Any) -> Optional[str]:
    """Return stripped text, or None for anything else."""
    if not isinstance(value, str):
        return None
    return value.strip() or None
