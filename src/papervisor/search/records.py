"""The publication record every connector returns (output contract of #30)."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..identifiers import make_record_id, normalize_doi

# Written by external screening tools (or ``import-decisions``, #35); a
# search leaves them empty and later steps preserve whatever was filled in.
# ``screen_stage`` and ``screening_history`` extend the #30 contract so
# PRISMA can tell title/abstract from full-text decisions (see
# papervisor.corpus.screening). ``llm_screen`` holds an LLM's answers per
# stage (#49): never a decision, so PRISMA and the decision fields ignore it.
SCREENING_FIELDS = (
    "screen_decision",
    "screen_stage",
    "screen_criterion",
    "screen_reason",
    "criteria_version",
    "screened_by",
    "human_override",
    "screening_history",
    "llm_screen",
)
FULLTEXT_FIELDS = ("fulltext_path", "fulltext_status")


@dataclass
class Record:
    """One publication as found by one source.

    ``source_ids`` keeps each source's own identifier (OpenAlex work id,
    Semantic Scholar paper id, arXiv id), which citation snowballing (#34)
    needs. ``related`` links other versions of the same work, such as
    ``{"relation": "preprint_of", "doi": ...}`` for an arXiv preprint whose
    published version is known; deduplication (#33) resolves these links to
    record ids. Both are additions to the contract's field list.
    """

    title: str
    doi: Optional[str] = None
    authors: List[str] = field(default_factory=list)
    year: Optional[int] = None
    venue: Optional[str] = None
    venue_type: Optional[str] = None
    abstract: Optional[str] = None
    url: Optional[str] = None
    oa_pdf_url: Optional[str] = None
    cited_by_count: Optional[int] = None
    is_preprint: bool = False
    source_ids: Dict[str, str] = field(default_factory=dict)
    found_by: List[Dict[str, str]] = field(default_factory=list)
    snowball: List[Dict[str, str]] = field(default_factory=list)
    related: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Store the DOI in canonical form and tidy the title."""
        self.doi = normalize_doi(self.doi) if self.doi else None
        self.title = " ".join((self.title or "").split())

    @property
    def record_id(self) -> Optional[str]:
        """``doi:{doi}``, or ``t:`` plus a hash of the title and year."""
        return make_record_id(self.doi, self.title, self.year)

    def to_dict(self) -> Dict[str, Any]:
        """Return the record in the field order of the output contract."""
        data: Dict[str, Any] = {
            "record_id": self.record_id,
            "doi": self.doi,
            "title": self.title,
            "authors": list(self.authors),
            "year": self.year,
            "venue": self.venue,
            "venue_type": self.venue_type,
            "abstract": self.abstract,
            "url": self.url,
            "oa_pdf_url": self.oa_pdf_url,
            "cited_by_count": self.cited_by_count,
            "is_preprint": self.is_preprint,
            "source_ids": dict(self.source_ids),
            "found_by": [dict(entry) for entry in self.found_by],
            "snowball": [dict(entry) for entry in self.snowball],
            "related": [dict(entry) for entry in self.related],
        }
        data.update({name: None for name in SCREENING_FIELDS + FULLTEXT_FIELDS})
        return data


def clean_text(value: Any) -> Optional[str]:
    """Return stripped, whitespace-collapsed text, or None if empty."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def to_int(value: Any) -> Optional[int]:
    """Return ``value`` as an int, or None if it is missing or not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None
