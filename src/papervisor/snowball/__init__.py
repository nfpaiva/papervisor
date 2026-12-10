"""Citation snowballing from included records and protocol seeds (issue #34)."""

from .runner import Settings, SnowballResult, plan_seeds, run_snowball
from .sources import (
    BACKWARD,
    CITATION_SOURCES,
    DIRECTIONS,
    FORWARD,
    CitationSource,
    Lookup,
    OpenAlexCitations,
    SemanticScholarCitations,
    Work,
    default_citation_source,
)

__all__ = [
    "BACKWARD",
    "CITATION_SOURCES",
    "DIRECTIONS",
    "FORWARD",
    "CitationSource",
    "Lookup",
    "OpenAlexCitations",
    "SemanticScholarCitations",
    "Settings",
    "SnowballResult",
    "Work",
    "default_citation_source",
    "plan_seeds",
    "run_snowball",
]
