"""Which records are the same publication, and which are versions of one.

Records are grouped by these rules, strongest first:

1. ``seen_before``: a corpus record found again by the same source and
   query, with the same id and first author (keeps reruns stable even for
   records the other rules cannot tell apart).
2. ``doi``: the same DOI.
3. ``source_id``: the same OpenAlex work, Semantic Scholar paper or arXiv id.
4. ``title_year``: the same normalised title and year (titles of at least
   three words; shorter ones are too generic).
5. ``title_author``: the same normalised title, years at most one apart, and
   the same first-author surname. Without authors on either side, only for
   titles of at least three words and the same year.

A ``t:`` record id is a hash of title and year, so it is matched through
the title rules, never on its own.

An arXiv preprint and its published version are separate reports: a match
between a preprint and a non-preprint (by arXiv id or title) links them
instead of merging them, as does an arXiv entry's published DOI.

Two groups are never merged when that would join two corpus records (their
ids and screening decisions must stay) or two different DOIs; such pairs are
reported as possible duplicates instead.
"""

from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ..identifiers import make_record_id, normalize_doi, normalize_title

ARXIV_DOI_PREFIX = "10.48550/arxiv."
MIN_TITLE_WORDS = 3
PREPRINT_OF, PUBLISHED_AS = "preprint_of", "published_as"


@dataclass
class Item:
    """One record taking part in deduplication.

    ``existing`` marks a record from the current corpus.jsonl; the others
    come from search runs.
    """

    data: Dict[str, Any]
    existing: bool = False

    @cached_property
    def doi(self) -> Optional[str]:
        """The canonical DOI, if any."""
        value = self.data.get("doi")
        return normalize_doi(value) if value else None

    @cached_property
    def computed_id(self) -> Optional[str]:
        """The id this record's own metadata gives."""
        return make_record_id(self.doi, self.data.get("title"), self.data.get("year"))

    @property
    def is_preprint(self) -> bool:
        """Whether the record is a preprint."""
        return bool(self.data.get("is_preprint"))

    @cached_property
    def title_key(self) -> str:
        """The normalised title."""
        return normalize_title(self.data.get("title") or "")

    @cached_property
    def first_author(self) -> str:
        """The first author's normalised surname, or ''."""
        authors = self.data.get("authors") or []
        words = normalize_title(str(authors[0])).split() if authors else []
        return words[-1] if words else ""

    def id_keys(self) -> Set[str]:
        """Record ids naming this record: its own, and a corpus record's aliases."""
        keys = {self.computed_id} if self.computed_id else set()
        if self.existing:
            keys.add(self.data.get("record_id") or "")
            keys.update(self.data.get("aliases") or [])
        return {key for key in keys if key}

    def seen_keys(self) -> Set[str]:
        """``id|source|query|first author`` for each place this record was found."""
        found = {
            (str(entry.get("source")), str(entry.get("query_id")))
            for entry in self.data.get("found_by") or []
        }
        return {
            f"{record_id}|{source}|{query}|{self.first_author}"
            for record_id in self.id_keys()
            for source, query in found
        }

    def source_keys(self) -> Set[str]:
        """``source:id`` keys for each source's own identifier."""
        ids = dict(self.data.get("source_ids") or {})
        if self.doi and self.doi.startswith(ARXIV_DOI_PREFIX):
            ids.setdefault("arxiv", self.doi[len(ARXIV_DOI_PREFIX) :])
        return {f"{source}:{str(value).lower()}" for source, value in ids.items()}


@dataclass
class Match:
    """Two items joined (or refused, or linked) by a rule."""

    rule: str
    first: int
    second: int
    reason: str = ""


@dataclass
class Clustering:
    """The groups found, with how they were formed."""

    groups: List[List[int]]
    merges: List[Match] = field(default_factory=list)
    links: List[Match] = field(default_factory=list)
    refused: List[Match] = field(default_factory=list)


class _Groups:
    """Union-find over item indexes that refuses unsafe merges."""

    def __init__(self, items: List[Item]) -> None:
        self.parent = list(range(len(items)))
        self.existing = [1 if item.existing else 0 for item in items]
        self.dois: List[Set[str]] = [
            {item.doi} if item.doi else set() for item in items
        ]

    def find(self, index: int) -> int:
        """Return the group of ``index``."""
        while self.parent[index] != index:
            self.parent[index] = self.parent[self.parent[index]]
            index = self.parent[index]
        return index

    def union(self, first: int, second: int) -> str:
        """Merge two groups; return '' or why the merge was refused."""
        a, b = self.find(first), self.find(second)
        if a == b:
            return ""
        if self.existing[a] and self.existing[b]:
            return "would merge two corpus records"
        if self.dois[a] and self.dois[b] and not self.dois[a] & self.dois[b]:
            return "different DOIs"
        a, b = min(a, b), max(a, b)  # the earlier item's group absorbs
        self.parent[b] = a
        self.existing[a] += self.existing[b]
        self.dois[a] |= self.dois[b]
        return ""


def cluster(items: List[Item]) -> Clustering:
    """Group ``items`` into publications; see the module docstring."""
    groups = _Groups(items)
    result = Clustering(groups=[])
    for rule, pairs_for in _RULES:
        for first, second in pairs_for(items, groups):
            _apply(rule, first, second, items, groups, result)
    result.links.extend(_published_doi_links(items))
    by_root: Dict[int, List[int]] = {}
    for index in range(len(items)):
        by_root.setdefault(groups.find(index), []).append(index)
    result.groups = list(by_root.values())
    return result


def _apply(
    rule: str,
    first: int,
    second: int,
    items: List[Item],
    groups: _Groups,
    result: Clustering,
) -> None:
    """Merge, link or refuse one candidate pair."""
    if rule in ("source_id", "title_year", "title_author") and (
        items[first].is_preprint != items[second].is_preprint
    ):
        result.links.append(Match(rule, first, second))
        return
    if groups.find(first) == groups.find(second):
        return
    reason = groups.union(first, second)
    target = result.refused if reason else result.merges
    target.append(Match(rule, first, second, reason))


def _pairs_by_key(
    items: List[Item], keys_of: Callable[[Item], Set[str]]
) -> List[Tuple[int, int]]:
    """Pair every item with the first item sharing a key, per preprint status.

    Within a key, the first preprint and first non-preprint each pair with
    the later items of their own status, and with each other once (a link).
    """
    buckets: Dict[str, List[int]] = {}
    for index, item in enumerate(items):
        for key in keys_of(item):
            buckets.setdefault(key, []).append(index)
    pairs: List[Tuple[int, int]] = []
    for key in sorted(buckets):
        pairs.extend(_bucket_pairs(buckets[key], items))
    return pairs


def _bucket_pairs(indexes: List[int], items: List[Item]) -> List[Tuple[int, int]]:
    """Return the pairs for one bucket of items sharing a key."""
    leaders: Dict[bool, int] = {}
    pairs: List[Tuple[int, int]] = []
    for index in indexes:
        status = items[index].is_preprint
        if status in leaders:
            pairs.append((leaders[status], index))
        else:
            leaders[status] = index
    if len(leaders) == 2:
        pairs.append((leaders[True], leaders[False]))
    return pairs


def _title_year_keys(item: Item) -> Set[str]:
    """The title + year key, for titles long enough to be distinctive."""
    title = item.title_key
    if len(title.split()) < MIN_TITLE_WORDS:
        return set()
    return {f"{title}|{item.data.get('year') or ''}"}


def _title_author_pairs(items: List[Item], groups: "_Groups") -> List[Tuple[int, int]]:
    """Pairs with the same title and first author, years at most one apart.

    A preprint and its published version may be further apart in years;
    for them the same title and first author are enough to link. Only one
    item per group, year and preprint status is compared, so a publication
    found many times over many runs costs no more than one found once.
    """
    by_title: Dict[Tuple[str, str], List[int]] = {}
    for index, item in enumerate(items):
        long_title = len(item.title_key.split()) >= MIN_TITLE_WORDS
        if item.title_key and (item.first_author or long_title):
            by_title.setdefault((item.title_key, item.first_author), []).append(index)
    pairs: List[Tuple[int, int]] = []
    for key in sorted(by_title):
        shown = _representatives(by_title[key], items, groups)
        for position, first in enumerate(shown):
            for second in shown[position + 1 :]:
                distinct = groups.find(first) != groups.find(second)
                if distinct and _close_years(items[first], items[second]):
                    pairs.append((first, second))
    return pairs


def _representatives(
    indexes: List[int], items: List[Item], groups: "_Groups"
) -> List[int]:
    """The first item of each (group, year, preprint status) among ``indexes``."""
    chosen: Dict[Tuple[int, Any, bool], int] = {}
    for index in indexes:
        item = items[index]
        key = (groups.find(index), item.data.get("year"), item.is_preprint)
        chosen.setdefault(key, index)
    return list(chosen.values())


def _close_years(first: Item, second: Item) -> bool:
    """Years close enough for records with the same title and first author.

    At most one apart; any years for a preprint and its published version;
    the same year (or both unknown) when neither record has authors.
    """
    a, b = first.data.get("year"), second.data.get("year")
    if not first.first_author:
        return a == b and first.is_preprint == second.is_preprint
    if first.is_preprint != second.is_preprint:
        return True
    return a is not None and b is not None and abs(int(a) - int(b)) <= 1


def _published_doi_links(items: List[Item]) -> List[Match]:
    """Link arXiv preprints to the published versions their entries name."""
    by_doi: Dict[str, int] = {}
    for index, item in enumerate(items):
        if item.doi and not item.is_preprint:
            by_doi.setdefault(item.doi, index)
    links = []
    for index, item in enumerate(items):
        for entry in item.data.get("related") or []:
            doi = normalize_doi(str(entry.get("doi") or ""))
            if entry.get("relation") == PREPRINT_OF and doi in by_doi:
                links.append(Match("published_doi", index, by_doi[doi]))
    return links


PairsFor = Callable[[List[Item], _Groups], List[Tuple[int, int]]]
_RULES: Tuple[Tuple[str, PairsFor], ...] = (
    ("seen_before", lambda items, _: _pairs_by_key(items, Item.seen_keys)),
    (
        "doi",
        lambda items, _: _pairs_by_key(items, lambda i: {i.doi} if i.doi else set()),
    ),
    ("source_id", lambda items, _: _pairs_by_key(items, Item.source_keys)),
    ("title_year", lambda items, _: _pairs_by_key(items, _title_year_keys)),
    ("title_author", _title_author_pairs),
)
