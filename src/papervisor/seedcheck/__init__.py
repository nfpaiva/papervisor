"""Check that the search finds the papers known to be relevant (issue #52)."""

from .explain import Metadata, Reason, explain, term_in
from .lookup import ApiLookup, Found, SeedLookup
from .report import methods_sentence, to_dict, to_markdown, write_report
from .results import Column, SearchResults, latest_results
from .runner import PaperResult, SeedCheck, SeedCheckError, run_seed_check

__all__ = [
    "ApiLookup",
    "Column",
    "Found",
    "Metadata",
    "PaperResult",
    "Reason",
    "SearchResults",
    "SeedCheck",
    "SeedCheckError",
    "SeedLookup",
    "explain",
    "latest_results",
    "methods_sentence",
    "run_seed_check",
    "term_in",
    "to_dict",
    "to_markdown",
    "write_report",
]
