"""Whether a record found by snowballing is one the run already knows.

The run must tell, before deduplication, whether a record is in the corpus
or was expanded already, so it follows the same rules as dedupe (see
:mod:`papervisor.dedupe.matching`): the same DOI; otherwise no two different
DOIs, and the same source id or the same title (three words or more) and
year, with the same preprint status and no conflicting source id. A journal
article sharing its preprint's arXiv id is thus a different report.
"""

from typing import Any, Dict, Generic, List, Mapping, Optional, Set, Tuple, TypeVar

from ..dedupe.matching import MIN_TITLE_WORDS, Item, compatible

T = TypeVar("T")
ANY_YEAR = "*"


def same_report(first: Item, second: Item) -> bool:
    """Whether two records sharing a key are the same report."""
    if first.doi and second.doi:
        return first.doi == second.doi
    return compatible(first, second)


def _keys(item: Item, any_year: bool = False) -> Set[str]:
    """DOI, source-id and title keys; ``any_year`` for a record without one."""
    keys = {f"doi:{item.doi}"} if item.doi else set()
    keys |= item.source_keys()
    if len(item.title_key.split()) >= MIN_TITLE_WORDS:
        year = item.data.get("year")
        if year is not None:
            keys.add(f"title:{item.title_key}|{year}")
        elif any_year:
            keys.add(f"title:{item.title_key}|{ANY_YEAR}")
    return keys


class Known(Generic[T]):
    """Records indexed by identity, each with a value to return when matched."""

    def __init__(self) -> None:
        """Start empty."""
        self._by_key: Dict[str, List[Tuple[Item, T]]] = {}

    def add(self, data: Mapping[str, Any], value: T) -> None:
        """Index a record (title keys with and without its year)."""
        item = Item(dict(data))
        keys = _keys(item)
        if len(item.title_key.split()) >= MIN_TITLE_WORDS:
            keys.add(f"title:{item.title_key}|{ANY_YEAR}")
        for key in keys:
            self._by_key.setdefault(key, []).append((item, value))

    def find(self, data: Mapping[str, Any], any_year: bool = False) -> Optional[T]:
        """The value of the first known record that is the same report.

        ``any_year`` lets a record without a year (a protocol seed given as
        a bare title) match a known record of any year by title.
        """
        item = Item(dict(data))
        for key in sorted(_keys(item, any_year)):
            for other, value in self._by_key.get(key, []):
                if same_report(item, other):
                    return value
        return None

    def __contains__(self, data: Mapping[str, Any]) -> bool:
        """Whether a known record is the same report as ``data``."""
        return self.find(data) is not None
