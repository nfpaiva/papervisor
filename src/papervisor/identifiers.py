"""Normalisation helpers for publication identifiers."""

import hashlib
import re
import unicodedata
from typing import Optional

_DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi:",
)
_DOI_PATTERN = re.compile(r"^10\.\d{4,9}/\S+$")


def normalize_doi(value: str) -> Optional[str]:
    """Return the canonical form of a DOI, or None if ``value`` is not a DOI.

    The canonical form is lowercase with no resolver prefix, e.g.
    ``https://doi.org/10.1145/ABC`` and ``doi: 10.1145/abc`` both become
    ``10.1145/abc``.
    """
    text = value.strip().lower()
    for prefix in _DOI_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    return text if _DOI_PATTERN.match(text) else None


def normalize_title(title: str) -> str:
    """Return a title reduced for matching.

    Lowercase, accents removed, punctuation turned into spaces, whitespace
    collapsed: ``"Réal-time  Decisions!"`` becomes ``"real time decisions"``.
    """
    decomposed = unicodedata.normalize("NFKD", title)
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    words = re.sub(r"[\W_]+", " ", without_accents.lower())
    return " ".join(words.split())


def make_record_id(
    doi: Optional[str], title: Optional[str], year: Optional[int]
) -> Optional[str]:
    """Return the record id of the output contract (#30).

    ``doi:{doi}`` when the DOI is known, otherwise ``t:`` and the first 16
    hex digits of SHA-256 over the normalised title and the year. None when
    there is neither a DOI nor a title.
    """
    canonical = normalize_doi(doi) if doi else None
    if canonical:
        return f"doi:{canonical}"
    if not title or not normalize_title(title):
        return None
    key = f"{normalize_title(title)}|{year if year is not None else ''}"
    return "t:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
