"""Load and validate review protocol files."""

import re
from pathlib import Path
from typing import Any, Mapping, Optional, Union

import yaml

from ..identifiers import normalize_doi
from .legacy import protocol_from_search_queries
from .model import (
    DEFAULT_MAX_RESULTS,
    OPENALEX,
    SUPPORTED_SOURCES,
    Composition,
    Criteria,
    Protocol,
    Seed,
)
from .validation import SLUG_HINT, SLUG_PATTERN, ErrorCollector, ProtocolError

LANGUAGE_PATTERN = re.compile(r"\A[a-z]{2}\Z")
# Quotes and parentheses are generated per source; a comma would split
# OpenAlex's filter parameter, which carries the search expression.
FORBIDDEN_TERM_CHARS = frozenset('"(),')
YEAR_MIN, YEAR_MAX = 1800, 2100

TOP_LEVEL_KEYS = frozenset(
    {
        "id",
        "version",
        "title",
        "sources",
        "year_from",
        "year_to",
        "language",
        "max_results_per_query",
        "max_results_per_source",
        "blocks",
        "queries",
        "seeds",
        "validation",
        "research_questions",
        "criteria",
    }
)
CRITERIA_KEYS = frozenset({"include", "exclude"})
QUERY_KEYS = frozenset({"blocks", "raw", "rq", "title", "max_results", "pop_csv"})
SEED_KEYS = frozenset({"doi", "title", "year"})


def load_protocol(path: Union[str, Path]) -> Protocol:
    """Read a protocol file and return it validated.

    A legacy ``search_queries.yaml`` (recognised by its ``search_queries``
    key) is accepted too and converted by the legacy adapter.

    Raises:
        ProtocolError: listing every problem found in the file.
    """
    path = Path(path)
    data = _read_yaml(path)
    if "search_queries" in data:
        return protocol_from_search_queries(
            data, origin=str(path), default_id=path.resolve().parent.name
        )
    return parse_protocol(data, origin=str(path))


def parse_protocol(data: Mapping[str, Any], origin: str = "<protocol>") -> Protocol:
    """Validate an already-parsed protocol mapping and build a Protocol."""
    errors = ErrorCollector()
    _check_keys(data, TOP_LEVEL_KEYS, "protocol", errors)
    sources = _parse_sources(data.get("sources"), errors)
    blocks = _parse_blocks(data.get("blocks"), errors)
    max_results = _parse_positive_int(
        data.get("max_results_per_query"), "max_results_per_query", errors
    )
    protocol = Protocol(
        id=_parse_slug(data.get("id"), "id", errors),
        version=_parse_version(data.get("version"), errors),
        title=_parse_optional_text(data.get("title"), "title", errors),
        sources=sources,
        blocks=blocks,
        queries=_parse_queries(data.get("queries"), blocks, sources, errors),
        year_from=_parse_year(data.get("year_from"), "year_from", errors),
        year_to=_parse_year(data.get("year_to"), "year_to", errors),
        language=_parse_language(data.get("language"), errors),
        max_results_per_query=max_results or DEFAULT_MAX_RESULTS,
        max_results_per_source=_parse_source_caps(
            data.get("max_results_per_source"), errors
        ),
        seeds=_parse_seeds(data.get("seeds"), "seeds", errors),
        validation=_parse_seeds(data.get("validation"), "validation", errors),
        research_questions=_parse_research_questions(
            data.get("research_questions"), errors
        ),
        criteria=_parse_criteria(data.get("criteria"), errors),
    )
    _check_year_range(protocol, errors)
    _check_rq_tags(protocol, errors)
    errors.raise_if_any(origin)
    return protocol


def _read_yaml(path: Path) -> Mapping[str, Any]:
    """Read ``path`` as YAML and check that its top level is a mapping."""
    origin = str(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProtocolError(origin, [f"cannot read file: {exc}"]) from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ProtocolError(origin, [f"not valid YAML: {exc}"]) from exc
    if not isinstance(data, dict):
        raise ProtocolError(origin, ["the file must be a mapping of keys to values"])
    return data


def _check_keys(
    data: Mapping[Any, Any],
    allowed: frozenset[str],
    where: str,
    errors: ErrorCollector,
) -> None:
    """Report keys that are not in ``allowed`` (usually typos)."""
    for key in sorted(str(k) for k in data if k not in allowed):
        errors.add(where, f"unknown key '{key}'; expected one of {sorted(allowed)}")


def _parse_slug(value: Any, where: str, errors: ErrorCollector) -> str:
    """Return ``value`` if it is a valid identifier, else record a problem."""
    if value is None:
        errors.add(where, "is required")
        return ""
    if not isinstance(value, str) or not SLUG_PATTERN.match(value):
        errors.add(where, f"{SLUG_HINT} (got {value!r})")
        return str(value)
    return value


def _parse_version(value: Any, errors: ErrorCollector) -> str:
    """Return the protocol version as text; numbers like 1.0 are accepted."""
    if value is None or isinstance(value, bool):
        errors.add("version", 'is required, e.g. version: "1.0"')
        return ""
    text = str(value).strip()
    if not isinstance(value, (str, int, float)) or not text:
        errors.add("version", f'must be text such as "1.0" (got {value!r})')
    return text


def _parse_optional_text(
    value: Any, where: str, errors: ErrorCollector
) -> Optional[str]:
    """Return stripped text, None when absent, or record a problem."""
    if value is None:
        return None
    if not isinstance(value, str):
        errors.add(where, f"must be text (got {value!r})")
        return None
    return value.strip() or None


def _parse_positive_int(
    value: Any, where: str, errors: ErrorCollector
) -> Optional[int]:
    """Return a positive integer, None when absent, or record a problem."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        errors.add(where, f"must be a whole number of at least 1 (got {value!r})")
        return None
    return int(value)


def _parse_source_caps(value: Any, errors: ErrorCollector) -> dict[str, int]:
    """Return the most results to take from each source named, per query."""
    where = "max_results_per_source"
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.add(where, "must map a source to a number, e.g. gscholar_serpapi: 200")
        return {}
    caps: dict[str, int] = {}
    for source, number in value.items():
        if source not in SUPPORTED_SOURCES:
            errors.add(
                f"{where}.{source}",
                f"unknown source {source!r}; supported: {list(SUPPORTED_SOURCES)}",
            )
            continue
        cap = _parse_positive_int(number, f"{where}.{source}", errors)
        if number is None:
            errors.add(f"{where}.{source}", "must be a whole number of at least 1")
        elif cap is not None:
            caps[source] = cap
    return caps


def _parse_year(value: Any, where: str, errors: ErrorCollector) -> Optional[int]:
    """Return a plausible publication year, None when absent."""
    if value is None:
        return None
    is_int = isinstance(value, int) and not isinstance(value, bool)
    if not is_int or not YEAR_MIN <= value <= YEAR_MAX:
        errors.add(where, f"must be a year such as 2015 (got {value!r})")
        return None
    return int(value)


def _parse_language(value: Any, errors: ErrorCollector) -> Optional[str]:
    """Return a lowercase ISO 639-1 code, None when absent."""
    if value is None:
        return None
    code = value.strip().lower() if isinstance(value, str) else ""
    if not LANGUAGE_PATTERN.match(code):
        errors.add(
            "language",
            f"must be a two-letter ISO 639-1 code such as 'en' (got {value!r})",
        )
        return None
    return code


def _check_year_range(protocol: Protocol, errors: ErrorCollector) -> None:
    """Report a year range whose start is after its end."""
    start, end = protocol.year_from, protocol.year_to
    if start is not None and end is not None and start > end:
        errors.add("year_from", f"{start} is after year_to {end}")


def _parse_sources(value: Any, errors: ErrorCollector) -> tuple[str, ...]:
    """Return the list of sources to search, without duplicates."""
    if not isinstance(value, list) or not value:
        errors.add(
            "sources",
            f"must be a non-empty list drawn from {list(SUPPORTED_SOURCES)}",
        )
        return ()
    sources: list[str] = []
    for index, source in enumerate(value):
        where = f"sources[{index}]"
        if source not in SUPPORTED_SOURCES:
            errors.add(
                where,
                f"unknown source {source!r}; supported: {list(SUPPORTED_SOURCES)}",
            )
        elif source in sources:
            errors.add(where, f"{source!r} is listed twice")
        else:
            sources.append(source)
    return tuple(sources)


def _parse_blocks(value: Any, errors: ErrorCollector) -> dict[str, tuple[str, ...]]:
    """Return the query blocks: block name to its OR-ed list of terms."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.add("blocks", "must map each block name to a list of terms")
        return {}
    blocks: dict[str, tuple[str, ...]] = {}
    for name, terms in value.items():
        where = f"blocks.{name}"
        _parse_slug(name, where, errors)
        blocks[str(name)] = _parse_terms(terms, where, errors)
    return blocks


def _parse_terms(value: Any, where: str, errors: ErrorCollector) -> tuple[str, ...]:
    """Return the search terms of one block."""
    if not isinstance(value, list) or not value:
        errors.add(where, "must be a non-empty list of search terms")
        return ()
    terms: list[str] = []
    for index, term in enumerate(value):
        problem = _term_problem(term)
        if problem:
            errors.add(f"{where}[{index}]", problem)
        else:
            terms.append(term.strip())
    return tuple(terms)


def _term_problem(term: Any) -> Optional[str]:
    """Describe what is wrong with a search term, or None if it is fine."""
    if not isinstance(term, str):
        return f"must be text (got {term!r}); put it in quotes"
    if not term.strip():
        return "must not be empty"
    if FORBIDDEN_TERM_CHARS & set(term):
        return (
            f"{term!r} must not contain quotes, parentheses or commas; write the "
            "phrase plainly, quoting and grouping are generated for each source"
        )
    return None


def _parse_queries(
    value: Any,
    blocks: Mapping[str, tuple[str, ...]],
    sources: tuple[str, ...],
    errors: ErrorCollector,
) -> dict[str, Composition]:
    """Return the query compositions, keyed by query id."""
    if not isinstance(value, dict) or not value:
        errors.add("queries", "must map each query id to its blocks or raw strings")
        return {}
    return {
        str(query_id): _parse_composition(query_id, spec, blocks, sources, errors)
        for query_id, spec in value.items()
    }


def _parse_composition(
    query_id: Any,
    spec: Any,
    blocks: Mapping[str, tuple[str, ...]],
    sources: tuple[str, ...],
    errors: ErrorCollector,
) -> Composition:
    """Validate one query composition."""
    where = f"queries.{query_id}"
    _parse_slug(query_id, where, errors)
    if not isinstance(spec, dict):
        errors.add(where, "must be a mapping with 'blocks' or 'raw'")
        return Composition(id=str(query_id))
    _check_keys(spec, QUERY_KEYS, where, errors)
    if (spec.get("blocks") is not None) == (spec.get("raw") is not None):
        errors.add(where, "needs exactly one of 'blocks' or 'raw'")
    return Composition(
        id=str(query_id),
        blocks=_parse_block_refs(spec.get("blocks"), blocks, where, errors),
        raw=_parse_raw(spec.get("raw"), sources, where, errors),
        rq=_parse_text_list(spec.get("rq"), f"{where}.rq", errors),
        title=_parse_optional_text(spec.get("title"), f"{where}.title", errors),
        max_results=_parse_positive_int(
            spec.get("max_results"), f"{where}.max_results", errors
        ),
        pop_csv=_parse_optional_text(spec.get("pop_csv"), f"{where}.pop_csv", errors),
    )


def _parse_block_refs(
    value: Any,
    blocks: Mapping[str, tuple[str, ...]],
    where: str,
    errors: ErrorCollector,
) -> tuple[str, ...]:
    """Return the block names a query ANDs together."""
    if value is None:
        return ()
    where = f"{where}.blocks"
    if not isinstance(value, list) or not value:
        errors.add(where, "must be a non-empty list of block names")
        return ()
    refs: list[str] = []
    for index, name in enumerate(value):
        if isinstance(name, str) and name in blocks:
            refs.append(name)
        else:
            known = ", ".join(blocks) or "none"
            errors.add(
                f"{where}[{index}]", f"unknown block {name!r}; defined blocks: {known}"
            )
    return tuple(refs)


def _parse_raw(
    value: Any, sources: tuple[str, ...], where: str, errors: ErrorCollector
) -> dict[str, str]:
    """Return the exact query string per source for a raw query."""
    if value is None:
        return {}
    where = f"{where}.raw"
    if not isinstance(value, dict):
        errors.add(where, "must map each source to its exact query string")
        return {}
    raw: dict[str, str] = {}
    for source, text in value.items():
        if source not in sources:
            errors.add(f"{where}.{source}", f"{source!r} is not listed in 'sources'")
        elif not isinstance(text, str) or not text.strip():
            errors.add(f"{where}.{source}", "must be a non-empty query string")
        elif source == OPENALEX and "," in text:
            errors.add(
                f"{where}.{source}",
                "must not contain commas: OpenAlex receives the query inside its "
                "comma-separated filter parameter",
            )
        else:
            raw[source] = text.strip()
    missing = [source for source in sources if source not in value]
    if missing:
        errors.add(where, f"no query string for {', '.join(missing)}")
    return raw


def _parse_research_questions(value: Any, errors: ErrorCollector) -> dict[str, str]:
    """Return the research questions: tag (as in a query's ``rq``) to its text."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.add(
            "research_questions", 'must map each tag to its text, e.g. RQ1: "..."'
        )
        return {}
    questions: dict[str, str] = {}
    for tag, text in value.items():
        if isinstance(text, str) and text.strip():
            questions[str(tag).strip()] = " ".join(text.split())
        else:
            errors.add(f"research_questions.{tag}", "must be the question's text")
    return questions


def _parse_criteria(value: Any, errors: ErrorCollector) -> Criteria:
    """Return the eligibility criteria: ``include`` and ``exclude``, code to text.

    Exclusions must be listed, since every exclusion names the criterion it
    meets; a code may appear only once across both lists, case ignored, since
    an answer's code is matched without case.
    """
    if value is None:
        return Criteria()
    if not isinstance(value, dict):
        errors.add("criteria", "must have 'include' and 'exclude', each code: text")
        return Criteria()
    _check_keys(value, CRITERIA_KEYS, "criteria", errors)
    include = _parse_coded_texts(value.get("include"), "criteria.include", errors)
    exclude = _parse_coded_texts(value.get("exclude"), "criteria.exclude", errors)
    if not exclude:
        errors.add("criteria.exclude", "must list at least one exclusion criterion")
    _check_unique_codes(include, exclude, errors)
    return Criteria(include=include, exclude=exclude)


def _check_unique_codes(
    include: dict[str, str], exclude: dict[str, str], errors: ErrorCollector
) -> None:
    """Report a code used twice, case ignored (``EC1`` and ``ec1`` are one)."""
    first: dict[str, str] = {}
    for where, codes in (("criteria.include", include), ("criteria.exclude", exclude)):
        for code in codes:
            path = f"{where}.{code}"
            seen = first.setdefault(code.lower(), path)
            if seen != path:
                errors.add(path, f"repeats {seen} (codes ignore case)")


def _parse_coded_texts(
    value: Any, where: str, errors: ErrorCollector
) -> dict[str, str]:
    """Return one list of criteria: code (such as EC1) to its sentence."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.add(where, 'must map each code to its text, e.g. EC1: "..."')
        return {}
    texts: dict[str, str] = {}
    for code, text in value.items():
        if not isinstance(code, str) or not SLUG_PATTERN.match(code):
            errors.add(f"{where}.{code}", f"code {SLUG_HINT}")
        elif isinstance(text, str) and text.strip():
            texts[code] = " ".join(text.split())
        else:
            errors.add(f"{where}.{code}", "must be the criterion's text")
    return texts


def _check_rq_tags(protocol: Protocol, errors: ErrorCollector) -> None:
    """Report query rq tags missing from ``research_questions``, when it is given."""
    if not protocol.research_questions:
        return
    for query in protocol.queries.values():
        for tag in query.rq:
            if tag not in protocol.research_questions:
                errors.add(
                    f"queries.{query.id}.rq", f"{tag!r} is not in research_questions"
                )


def _parse_text_list(value: Any, where: str, errors: ErrorCollector) -> tuple[str, ...]:
    """Return a list of non-empty labels, such as research question tags."""
    if value is None:
        return ()
    if not isinstance(value, list):
        errors.add(where, "must be a list, e.g. [RQ1, RQ2]")
        return ()
    labels = [str(item).strip() for item in value if str(item).strip()]
    if len(labels) != len(value):
        errors.add(where, "must not contain empty entries")
    return tuple(labels)


def _parse_seeds(value: Any, key: str, errors: ErrorCollector) -> tuple[Seed, ...]:
    """Return the known papers listed under ``key`` (seeds or validation)."""
    if value is None:
        return ()
    if not isinstance(value, list):
        errors.add(key, "must be a list of DOIs or titles")
        return ()
    seeds = (_parse_seed(item, f"{key}[{i}]", errors) for i, item in enumerate(value))
    return tuple(seed for seed in seeds if seed is not None)


def _parse_seed(item: Any, where: str, errors: ErrorCollector) -> Optional[Seed]:
    """Return a seed from a DOI or title string, or from a mapping."""
    if isinstance(item, str) and item.strip():
        doi = normalize_doi(item)
        return Seed(doi=doi) if doi else Seed(title=item.strip())
    if isinstance(item, dict):
        return _seed_from_mapping(item, where, errors)
    errors.add(where, "must be a DOI, a title, or a mapping with 'doi' or 'title'")
    return None


def _seed_from_mapping(
    item: Mapping[Any, Any], where: str, errors: ErrorCollector
) -> Optional[Seed]:
    """Return a seed from a mapping with ``doi``, ``title`` and ``year``."""
    _check_keys(item, SEED_KEYS, where, errors)
    raw_doi = item.get("doi")
    doi = normalize_doi(raw_doi) if isinstance(raw_doi, str) else None
    if raw_doi is not None and doi is None:
        errors.add(f"{where}.doi", f"{raw_doi!r} is not a DOI")
    title = _parse_optional_text(item.get("title"), f"{where}.title", errors)
    if raw_doi is None and title is None:
        errors.add(where, "needs a 'doi' or a 'title'")
        return None
    year = _parse_year(item.get("year"), f"{where}.year", errors)
    return Seed(doi=doi, title=title, year=year)
