"""Records as a reference list: BibTeX (``.bib``) and RIS (``.ris``) (#80).

``papervisor export --to refs.bib`` writes the records a review ends with,
for a LaTeX bibliography or a reference manager. Only what a record holds
is written; a missing field is left out, never guessed.

A record says little about its type, so the type is a rule: a preprint is
``@misc`` (RIS ``UNPB``), a record with a venue ``@article`` (``JOUR``),
anything else ``@misc`` (``GEN``). A conference paper therefore comes out
as an article; the reference manager is the place to correct it.
"""

import hashlib
import re
import unicodedata
from typing import Any, Callable, Dict, List

from .screening import (
    BORDERLINE,
    FULL_TEXT,
    INCLUDE,
    TITLE_ABSTRACT,
    effective_decisions,
)

INCLUDED = "included"
PASSED_TITLE_ABSTRACT = "passed-title-abstract"
ALL = "all"
# What each set is, as the command says it.
SETS = {
    INCLUDED: "included at full text",
    PASSED_TITLE_ABSTRACT: "included or borderline at title/abstract",
    ALL: "in the corpus",
}
FORMATS = (".bib", ".ris")
# Words a BibTeX key's title word is not taken from.
_SMALL_WORDS = frozenset("a an the on of in for and to with from by at is are".split())
_BIBTEX_ESCAPES = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}


def select(records: List[Dict[str, Any]], which: str) -> List[Dict[str, Any]]:
    """The records of one of ``SETS``, by their current decisions."""
    if which == ALL:
        return list(records)
    chosen = []
    for record in records:
        decisions = effective_decisions(record)
        if which == INCLUDED:
            keep = _decision(decisions, FULL_TEXT) == INCLUDE
        else:
            keep = _decision(decisions, TITLE_ABSTRACT) in (INCLUDE, BORDERLINE)
        if keep:
            chosen.append(record)
    return chosen


def _decision(decisions: Dict[str, Dict[str, Any]], stage: str) -> Any:
    """The decision at ``stage``, or None."""
    return (decisions.get(stage) or {}).get("decision")


def to_bibtex(records: List[Dict[str, Any]]) -> str:
    """The records as BibTeX entries, in ``record_id`` order."""
    ordered = sorted(records, key=lambda r: str(r.get("record_id")))
    keys = bibtex_keys(ordered)
    entries = []
    for record in ordered:
        kind = _kind(record)
        fields = {
            "title": _text(record.get("title")),
            "author": " and ".join(_authors(record)),
            "year": _text(record.get("year")),
            ("journal" if kind == "article" else "howpublished"): _text(
                record.get("venue")
            ),
            "doi": _text(record.get("doi")),
            "url": _text(record.get("url")),
            "abstract": _text(record.get("abstract")),
        }
        lines = [f"@{kind}{{{keys[str(record.get('record_id'))]},"]
        lines += [
            f"  {name} = {{{_escape(value, name)}}},"
            for name, value in fields.items()
            if value
        ]
        entries.append("\n".join(lines + ["}"]))
    return "\n\n".join(entries) + ("\n" if entries else "")


def bibtex_keys(records: List[Dict[str, Any]]) -> Dict[str, str]:
    """A key per ``record_id``: ``doe2024routing``, from what the record holds.

    The key depends only on the record, so it is the same at every export.
    When two records would share a key, the one with the lowest
    ``record_id`` keeps it and each other gets four characters taken from
    its own ``record_id``.
    """
    keys: Dict[str, str] = {}
    taken = set()
    for record in sorted(records, key=lambda r: str(r.get("record_id"))):
        record_id = str(record.get("record_id"))
        key = _base_key(record)
        if key in taken:
            digest = hashlib.sha256(record_id.encode("utf-8")).hexdigest()
            key = f"{key}-{digest[:4]}"
        taken.add(key)
        keys[record_id] = key
    return keys


def _base_key(record: Dict[str, Any]) -> str:
    """First author's last name, year and first telling word of the title."""
    authors = _authors(record)
    name = authors[0] if authors else ""
    # "Doe, Jane" and "Jane Doe" both give "doe".
    last = name.split(",")[0] if "," in name else (name.split() or [""])[-1]
    words = [w for w in _ascii(record.get("title")).split() if w not in _SMALL_WORDS]
    key = _ascii(last).replace(" ", "") + _text(record.get("year")) + "".join(words[:1])
    return key or "record"


def _ascii(value: Any) -> str:
    """Lower-case ASCII letters and digits of ``value``, words kept apart."""
    plain = unicodedata.normalize("NFKD", _text(value))
    plain = plain.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", plain).strip()


def to_ris(records: List[Dict[str, Any]]) -> str:
    """The records in RIS, in ``record_id`` order."""
    types = {"article": "JOUR", "preprint": "UNPB", "misc": "GEN"}
    lines: List[str] = []
    for record in sorted(records, key=lambda r: str(r.get("record_id"))):
        kind = "preprint" if record.get("is_preprint") else _kind(record)
        tags = [("TY", types[kind]), ("TI", _text(record.get("title")))]
        tags += [("AU", author) for author in _authors(record)]
        tags += [
            ("PY", _text(record.get("year"))),
            ("JO" if kind == "article" else "PB", _text(record.get("venue"))),
            ("DO", _text(record.get("doi"))),
            ("UR", _text(record.get("url"))),
            ("AB", _text(record.get("abstract"))),
            ("ID", _text(record.get("record_id"))),
        ]
        lines += [f"{tag}  - {value}" for tag, value in tags if value]
        lines += ["ER  - ", ""]
    return "\n".join(lines)


WRITERS: Dict[str, Callable[[List[Dict[str, Any]]], str]] = {
    ".bib": to_bibtex,
    ".ris": to_ris,
}


def _kind(record: Dict[str, Any]) -> str:
    """``article`` for a published record with a venue, else ``misc``."""
    if record.get("venue") and not record.get("is_preprint"):
        return "article"
    return "misc"


def _authors(record: Dict[str, Any]) -> List[str]:
    """The record's author names, as it holds them."""
    authors = record.get("authors")
    if isinstance(authors, str):
        authors = [authors]
    return [_text(a) for a in authors or [] if _text(a)]


def _text(value: Any) -> str:
    """``value`` on one line, or '' for nothing."""
    return "" if value is None else " ".join(str(value).split())


def _escape(value: str, field: str) -> str:
    """``value`` safe inside a BibTeX ``{...}``; links are left as they are."""
    if field in ("url", "doi"):
        return value
    return "".join(_BIBTEX_ESCAPES.get(char, char) for char in value)


__all__ = [
    "ALL",
    "FORMATS",
    "INCLUDED",
    "PASSED_TITLE_ABSTRACT",
    "SETS",
    "WRITERS",
    "bibtex_keys",
    "select",
    "to_bibtex",
    "to_ris",
]
