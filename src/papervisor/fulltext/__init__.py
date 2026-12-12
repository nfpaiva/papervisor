"""Full texts of a review's records (#41): find, download, upload, extract."""

from .fetch import Fetcher, NotAPDF, extract_text, looks_like_pdf
from .files import (
    EXTRACTED,
    NOT_FOUND,
    NOT_RETRIEVED,
    RETRIEVED,
    STATUSES,
    FulltextError,
    file_stem,
    resolve_inside,
    set_fields,
)
from .locate import Locator
from .runner import Outcome, Retriever, select

__all__ = [
    "EXTRACTED",
    "NOT_FOUND",
    "NOT_RETRIEVED",
    "RETRIEVED",
    "STATUSES",
    "Fetcher",
    "FulltextError",
    "Locator",
    "NotAPDF",
    "Outcome",
    "Retriever",
    "extract_text",
    "file_stem",
    "looks_like_pdf",
    "resolve_inside",
    "select",
    "set_fields",
]
