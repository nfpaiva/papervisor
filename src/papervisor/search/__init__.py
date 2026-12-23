"""Search connectors and the search run (issue #32)."""

from typing import Callable, Dict

from .arxiv import ArxivConnector
from .base import Connector, MissingImportError, Page, SearchContext
from .gscholar_pop import PublishOrPerishConnector
from .gscholar_serpapi import SerpApiScholarConnector
from .http import PoliteClient, SearchError
from .openalex import OpenAlexConnector
from .records import Record
from .runner import RunResult, run_search
from .semantic_scholar import SemanticScholarConnector

CONNECTORS: Dict[str, Callable[[], Connector]] = {
    "openalex": OpenAlexConnector,
    "semantic_scholar": SemanticScholarConnector,
    "arxiv": ArxivConnector,
    "gscholar_pop": PublishOrPerishConnector,
    "gscholar_serpapi": SerpApiScholarConnector,
}


def default_connector(source: str) -> Connector:
    """Return a new connector for ``source`` with its default rate limits."""
    return CONNECTORS[source]()


__all__ = [
    "CONNECTORS",
    "ArxivConnector",
    "Connector",
    "MissingImportError",
    "OpenAlexConnector",
    "Page",
    "PoliteClient",
    "PublishOrPerishConnector",
    "Record",
    "RunResult",
    "SearchContext",
    "SearchError",
    "SemanticScholarConnector",
    "SerpApiScholarConnector",
    "default_connector",
    "run_search",
]
