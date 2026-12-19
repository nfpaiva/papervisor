"""The protocol page's form: from the protocol file to fields and back (#63).

:func:`from_data` lays a protocol's content out as the rows the page shows;
:func:`from_form` reads the same rows back from a posted form, and
:func:`to_changes` turns them into the changes ``plan_edit`` takes. A form
posted as it was shown gives back the file's own values, so saving without
editing changes nothing.

Seeds and validation papers are a line each: a DOI or a title as written
in the file, ``title | year``, or ``DOI | title | year`` where a part may
be left empty (``10.1000/a.b | | 2020``).
"""

from collections import Counter

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..protocol.model import SUPPORTED_SOURCES

BLANK_ROWS = 2
SEPARATOR = " | "
Pairs = List[Tuple[str, str]]


@dataclass
class BlockRow:
    """One block on the page; ``orig`` is its name in the file ('' if new)."""

    orig: str = ""
    name: str = ""
    terms: str = ""
    remove: bool = False
    problems: List[str] = field(default_factory=list)


@dataclass
class QueryRow:
    """One query on the page; ``blocks`` are indexes of the block rows it ANDs."""

    orig: str = ""
    id: str = ""
    title: str = ""
    blocks: List[int] = field(default_factory=list)
    rq: str = ""
    max_results: str = ""
    pop_csv: str = ""
    raw: Dict[str, str] = field(default_factory=dict)
    remove: bool = False
    problems: List[str] = field(default_factory=list)


@dataclass
class FormState:
    """Everything the protocol page shows, as text fields and rows."""

    sha256: str = ""
    title: str = ""
    questions: Pairs = field(default_factory=list)
    include: Pairs = field(default_factory=list)
    exclude: Pairs = field(default_factory=list)
    sources: List[str] = field(default_factory=list)
    year_from: str = ""
    year_to: str = ""
    language: str = ""
    max_results: str = ""
    blocks: List[BlockRow] = field(default_factory=list)
    queries: List[QueryRow] = field(default_factory=list)
    seeds: str = ""
    validation: str = ""

    def used_by(self, index: int) -> List[str]:
        """The queries that use the block in row ``index``."""
        return [query.id for query in self.queries if index in query.blocks]


def from_data(data: Mapping[str, Any], sha256: str) -> FormState:
    """The page's rows for a protocol file's content, with blank rows to add."""
    criteria = _mapping(data.get("criteria"))
    names = list(_mapping(data.get("blocks")))
    state = FormState(
        sha256=sha256,
        title=_text(data.get("title")),
        questions=_pairs(data.get("research_questions")),
        include=_pairs(criteria.get("include")),
        exclude=_pairs(criteria.get("exclude")),
        sources=[str(source) for source in _list(data.get("sources"))],
        year_from=_text(data.get("year_from")),
        year_to=_text(data.get("year_to")),
        language=_text(data.get("language")),
        max_results=_text(data.get("max_results_per_query")),
        blocks=[
            BlockRow(orig=name, name=name, terms="\n".join(map(str, _list(terms))))
            for name, terms in _mapping(data.get("blocks")).items()
        ],
        queries=[
            _query_row(str(query_id), _mapping(spec), names)
            for query_id, spec in _mapping(data.get("queries")).items()
        ],
        seeds="\n".join(map(seed_line, _list(data.get("seeds")))),
        validation="\n".join(map(seed_line, _list(data.get("validation")))),
    )
    for pairs in (state.questions, state.include, state.exclude):
        pairs.extend([("", "")] * BLANK_ROWS)
    state.blocks.append(BlockRow())
    state.queries.append(QueryRow())
    return state


def from_form(form: Any) -> FormState:
    """The rows of a posted form (a werkzeug ``MultiDict``)."""

    def text(name: str) -> str:
        """One field, stripped."""
        return str(form.get(name, "")).strip()

    def pairs(prefix: str) -> Pairs:
        """The code and sentence rows of one list."""
        count = _count(form, f"{prefix}_rows")
        return [
            (text(f"{prefix}_code_{i}"), text(f"{prefix}_text_{i}"))
            for i in range(count)
        ]

    blocks = [
        BlockRow(
            orig=text(f"block_orig_{i}"),
            name=text(f"block_name_{i}"),
            terms=str(form.get(f"block_terms_{i}", "")).replace("\r", ""),
            remove=bool(form.get(f"block_remove_{i}")),
        )
        for i in range(_count(form, "block_rows"))
    ]
    queries = [
        QueryRow(
            orig=text(f"query_orig_{i}"),
            id=text(f"query_orig_{i}") or text(f"query_id_{i}"),
            title=text(f"query_title_{i}"),
            blocks=[int(v) for v in form.getlist(f"query_blocks_{i}") if v.isdigit()],
            rq=text(f"query_rq_{i}"),
            max_results=text(f"query_max_{i}"),
            pop_csv=text(f"query_pop_{i}"),
            raw={s: text(f"query_raw_{i}__{s}") for s in SUPPORTED_SOURCES},
            remove=bool(form.get(f"query_remove_{i}")),
        )
        for i in range(_count(form, "query_rows"))
    ]
    return FormState(
        sha256=text("sha256"),
        title=text("title"),
        questions=pairs("rq"),
        include=pairs("ic"),
        exclude=pairs("ec"),
        sources=[s for s in form.getlist("source") if s in SUPPORTED_SOURCES],
        year_from=text("year_from"),
        year_to=text("year_to"),
        language=text("language"),
        max_results=text("max_results_per_query"),
        blocks=blocks,
        queries=queries,
        seeds=str(form.get("seeds", "")).replace("\r", ""),
        validation=str(form.get("validation", "")).replace("\r", ""),
    )


def to_changes(
    state: FormState, data: Mapping[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """The changes a form asks for, and the blocks it renames.

    ``data`` is the file's content: what the form leaves as it was is given
    back as the file has it (the order of sources, a query's own keys).
    """
    renames = _renames(state, _mapping(data.get("blocks")))
    changes: Dict[str, Any] = {
        "title": state.title or None,
        "research_questions": dict(_filled(state.questions)) or None,
        "criteria": _criteria(state),
        "sources": _sources(state, _list(data.get("sources"))),
        "year_from": _number(state.year_from),
        "year_to": _number(state.year_to),
        "language": state.language or None,
        "max_results_per_query": _number(state.max_results),
        "blocks": {
            row.name: _lines(row.terms)
            for row in state.blocks
            if not row.remove and (row.name or row.terms.strip())
        },
        "queries": _queries(state, _mapping(data.get("queries")), renames),
        "seeds": seed_items(state.seeds, _list(data.get("seeds"))) or None,
        "validation": seed_items(state.validation, _list(data.get("validation")))
        or None,
    }
    return changes, renames


def _renames(state: FormState, current: Mapping[Any, Any]) -> Dict[str, str]:
    """The blocks of the file whose row has another name now."""
    return {
        row.orig: row.name
        for row in state.blocks
        if row.orig in current and not row.remove and row.name != row.orig
    }


def _criteria(state: FormState) -> Optional[Dict[str, Dict[str, str]]]:
    """The criteria with at least one sentence, or None for none at all."""
    both = {
        "include": dict(_filled(state.include)),
        "exclude": dict(_filled(state.exclude)),
    }
    return {kind: texts for kind, texts in both.items() if texts} or None


def _sources(state: FormState, current: List[Any]) -> List[str]:
    """The sources ticked: the file's in its order, then the new ones."""
    kept = [str(source) for source in current if source in state.sources]
    return kept + [s for s in SUPPORTED_SOURCES if s in state.sources and s not in kept]


def _queries(
    state: FormState, current: Mapping[Any, Any], renames: Mapping[str, str]
) -> Dict[str, Any]:
    """Each query that stays, as it would be written."""
    names = _block_names(state)
    queries = {}
    for row in state.queries:
        if row.remove or not row.id:
            continue
        spec = _mapping(current.get(row.orig))
        blocks = _blocks_of(row, spec, names, renames)
        queries[row.id] = _query_spec(row, spec, blocks, state.sources)
    return queries


def duplicates(state: FormState) -> List[str]:
    """Codes, block names and query ids given twice, each with its place.

    Rows become mappings, where the second of two would silently replace
    the first; so they are reported like the validator's problems instead.
    """
    kept_blocks = [row.name for row in state.blocks if not row.remove and row.name]
    kept_queries = [row.id for row in state.queries if not row.remove and row.id]
    listed = {
        "research_questions": [code for code, _ in _filled(state.questions)],
        "criteria.include": [code for code, _ in _filled(state.include)],
        "criteria.exclude": [code for code, _ in _filled(state.exclude)],
    }
    problems = [
        f"{where}: '{code}' is given twice"
        for where, codes in listed.items()
        for code, times in Counter(codes).items()
        if times > 1
    ]
    for kind, names in (("blocks", kept_blocks), ("queries", kept_queries)):
        problems += [
            f"{kind}.{name}: there are {times} with this name"
            for name, times in Counter(names).items()
            if times > 1
        ]
    return problems


def seed_line(item: Any) -> str:
    """A seed as one line: as written, ``title | year`` or ``DOI | title | year``."""
    if not isinstance(item, dict):
        return str(item)
    title, year = _text(item.get("title")), _text(item.get("year"))
    if item.get("doi") is not None:
        if not title and not year:
            return str(item["doi"])
        return SEPARATOR.join([str(item["doi"]), title, year]).strip()
    return SEPARATOR.join([title, year]) if year else title


def seed_items(text: str, current: List[Any]) -> List[Any]:
    """The seeds of a text field; a line left as it was keeps its item."""
    known = {seed_line(item): item for item in current}
    return [known[line] if line in known else _seed(line) for line in _lines(text)]


def _seed(line: str) -> Any:
    """A seed from a line: plain text, or the parts around ``|`` by position."""
    parts = [part.strip() for part in line.split(SEPARATOR.strip())]
    if len(parts) == 1:
        return line
    if len(parts) > 3:  # a title with bars in it
        return {"title": line}
    slots = dict(zip(("doi", "title", "year")[-len(parts) :], parts))
    item = {key: value for key, value in slots.items() if value}
    if "year" in item:  # not a number: left for the validator to refuse
        item["year"] = _number(item["year"])
    return item


def _query_row(query_id: str, spec: Mapping[str, Any], names: List[str]) -> QueryRow:
    """The page's row for one query of the file."""
    return QueryRow(
        orig=query_id,
        id=query_id,
        title=_text(spec.get("title")),
        blocks=[names.index(b) for b in _list(spec.get("blocks")) if b in names],
        rq=", ".join(map(str, _list(spec.get("rq")))),
        max_results=_text(spec.get("max_results")),
        pop_csv=_text(spec.get("pop_csv")),
        raw={str(s): str(t) for s, t in _mapping(spec.get("raw")).items()},
    )


def _block_names(state: FormState) -> Dict[int, str]:
    """The name each block row ends with, for the rows that stay."""
    return {
        index: row.name
        for index, row in enumerate(state.blocks)
        if not row.remove and row.name
    }


def _blocks_of(
    row: QueryRow,
    current: Mapping[str, Any],
    names: Mapping[int, str],
    renames: Mapping[str, str],
) -> List[str]:
    """The blocks ticked: the query's own in their order, then the new ones."""
    ticked = [names[index] for index in sorted(row.blocks) if index in names]
    before = [renames.get(str(b), str(b)) for b in _list(current.get("blocks"))]
    return [b for b in before if b in ticked] + [b for b in ticked if b not in before]


def _query_spec(
    row: QueryRow, current: Mapping[str, Any], blocks: List[str], sources: List[str]
) -> Dict[str, Any]:
    """One query as it would be written, its own keys in the file's order.

    Raw strings count for a query without blocks, and for one that was raw
    (which then has both, and the validator says to choose).
    """
    raw = {s: row.raw[s] for s in sources if row.raw.get(s)}
    spec = dict(current)
    spec.update(
        title=row.title or None,
        blocks=blocks or None,
        raw=(raw or None) if not blocks or current.get("raw") else None,
        rq=[tag.strip() for tag in row.rq.split(",") if tag.strip()] or None,
        pop_csv=row.pop_csv or None,
        max_results=_number(row.max_results),
    )
    order = [*current, "title", "blocks", "raw", "rq", "pop_csv", "max_results"]
    return {key: spec[key] for key in dict.fromkeys(order)}


def _filled(pairs: Pairs) -> Pairs:
    """The rows with a code or a sentence."""
    return [(code, text) for code, text in pairs if code or text]


def _lines(text: str) -> List[str]:
    """The non-empty lines of a text field, stripped."""
    return [line.strip() for line in text.splitlines() if line.strip()]


def _number(text: str) -> Any:
    """A whole number, None for an empty field, else the text for the validator."""
    if not text:
        return None
    return int(text) if text.isdigit() else text


def _count(form: Any, name: str) -> int:
    """How many rows a posted list has (at most 500)."""
    value = str(form.get(name, "0"))
    return min(int(value), 500) if value.isdigit() else 0


def _text(value: Optional[Any]) -> str:
    """A scalar as a field's text."""
    return "" if value is None else str(value)


def _mapping(value: Any) -> Dict[Any, Any]:
    """``value`` if it is a mapping, else an empty one."""
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> List[Any]:
    """``value`` if it is a list, else an empty one."""
    return value if isinstance(value, list) else []


def _pairs(value: Any) -> Pairs:
    """A code-to-sentence mapping as rows."""
    return [(str(code), _text(text)) for code, text in _mapping(value).items()]
