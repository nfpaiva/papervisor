"""Normalisation helpers for publication identifiers."""

import re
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
