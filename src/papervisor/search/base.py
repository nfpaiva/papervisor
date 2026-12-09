"""The interface every search connector implements."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Protocol

from ..protocol.queries import SourceQuery
from .records import Record


@dataclass
class Page:
    """One response from a source: the raw body and the records parsed from it.

    ``raw`` is saved as-is under ``runs/{run}/{source}/{query_id}/`` with the
    extension ``raw_ext``; ``request`` describes what was asked (without
    credentials) so the run can be audited. ``note`` explains an empty
    answer that is not an error (such as data a publisher withholds).
    """

    raw: bytes
    raw_ext: str
    records: List[Record]
    total_available: Optional[int] = None
    request: Dict[str, Any] = field(default_factory=dict)
    note: Optional[str] = None


@dataclass
class SearchContext:
    """What a connector needs besides the query itself."""

    env: Mapping[str, str]
    protocol_dir: Optional[Path] = None
    pop_csv: Optional[str] = None


class Connector(Protocol):
    """A source that turns a SourceQuery into pages of records.

    Connectors stop by themselves once ``query.max_results`` records have
    been returned; the runner also truncates, so overshooting is harmless.
    """

    name: str

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        """Yield the pages of results for ``query``."""
        ...  # pragma: no cover


class MissingImportError(FileNotFoundError):
    """An import-based source (Publish or Perish) has no file for the query."""
