"""Which records are the same publication, and which are versions of one.

Records are grouped by these rules, strongest first:

1. ``seen_before``: a new record that replays a corpus record: the same id,
   source, query and first author, no conflicting source id, and the same
   preprint status. It keeps reruns stable for records no other rule can
   tell apart (an author-less "Introduction"), and never joins two new
   records.
2. ``doi``: the same DOI.
3. ``source_id``: the same OpenAlex work, Semantic Scholar paper or arXiv id.
4. ``title_year``: the same normalised title and year (titles of at least
   three words; shorter ones are too generic).
5. ``title_author``: the same normalised title, years at most one apart, and
   the same first-author surname. Without authors on either side, only for
   titles of at least three words and the same year.

A ``t:`` record id is a hash of title and year, so it is matched through
the title rules, never on its own.

A DOI names one report, so the DOI rule merges whatever the sources say
about preprint status; the other rules only merge records of the same
status. An arXiv preprint and its published version are separate reports: after merging, every preprint
group is linked to every published group sharing an arXiv id, a title and
year, or a title and first author with it, or named by its arXiv entry's
published DOI.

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
NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})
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
        while len(words) > 1 and words[-1] in NAME_SUFFIXES:
            words.pop()  # "John Smith Jr." -> smith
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
            if groups.find(first) == groups.find(second):
                continue
            reason = groups.union(first, second)
            target = result.refused if reason else result.merges
            target.append(Match(rule, first, second, reason))
    result.links = _version_links(items, groups)
    by_root: Dict[int, List[int]] = {}
    for index in range(len(items)):
        by_root.setdefault(groups.find(index), []).append(index)
    result.groups = list(by_root.values())
    return result


def _seen_before_pairs(items: List[Item], _: "_Groups") -> List[Tuple[int, int]]:
    """New records that replay a corpus record (see the module docstring).

    Several corpus records can share a key (two author-less "Introduction"
    rows of one export). Each occurrence (run, source, query) claims one
    compatible corpus record, in order, so rereading a run maps its rows
    back one to one instead of piling them into the first record.
    """
    candidates: Dict[str, List[int]] = {}
    for index, item in enumerate(items):
        if item.existing:
            for key in item.seen_keys():
                candidates.setdefault(key, []).append(index)
    claimed: Set[Tuple[int, Tuple[str, ...]]] = set()
    pairs = []
    for index, item in enumerate(items):
        if item.existing:
            continue
        match = _claim(item, candidates, claimed, items)
        if match is not None:
            pairs.append((match, index))
    return pairs


def _claim(
    item: Item,
    candidates: Dict[str, List[int]],
    claimed: Set[Tuple[int, Tuple[str, ...]]],
    items: List[Item],
) -> Optional[int]:
    """The first compatible corpus record not yet claimed by this occurrence."""
    occurrence = tuple(
        str(entry.get(name))
        for entry in item.data.get("found_by") or []
        for name in ("run", "source", "query_id")
    )
    for key in sorted(item.seen_keys()):
        for candidate in candidates.get(key, []):
            slot = (candidate, occurrence)
            if slot not in claimed and _compatible(items[candidate], item):
                claimed.add(slot)
                return candidate
    return None


def _compatible(first: Item, second: Item) -> bool:
    """Same preprint status, and no source id that differs between them."""
    if first.is_preprint != second.is_preprint:
        return False
    ids_a = first.data.get("source_ids") or {}
    ids_b = second.data.get("source_ids") or {}
    return all(
        str(ids_a[name]).lower() == str(ids_b[name]).lower()
        for name in ids_a.keys() & ids_b.keys()
    )


def _buckets(
    items: List[Item], keys_of: Callable[[Item], Set[str]]
) -> Dict[str, List[int]]:
    """Item indexes per key, keys in sorted order."""
    buckets: Dict[str, List[int]] = {}
    for index, item in enumerate(items):
        for key in keys_of(item):
            buckets.setdefault(key, []).append(index)
    return {key: buckets[key] for key in sorted(buckets)}


def _key_pairs(
    keys_of: Callable[[Item], Set[str]], same_status: bool = True
) -> Callable[[List[Item], "_Groups"], List[Tuple[int, int]]]:
    """A rule pairing items that share a key (and, by default, a preprint status).

    The first item (of each status) pairs with the later ones, so a key
    shared by n items gives at most n - 1 pairs.
    """

    def pairs_for(items: List[Item], _: "_Groups") -> List[Tuple[int, int]]:
        pairs: List[Tuple[int, int]] = []
        for indexes in _buckets(items, keys_of).values():
            leaders: Dict[bool, int] = {}
            for index in indexes:
                status = items[index].is_preprint if same_status else True
                leader = leaders.setdefault(status, index)
                if leader != index:
                    pairs.append((leader, index))
        return pairs

    return pairs_for


def _doi_keys(item: Item) -> Set[str]:
    """The DOI, as a key."""
    return {item.doi} if item.doi else set()


def _title_year_keys(item: Item) -> Set[str]:
    """The title + year key, for titles long enough to be distinctive."""
    title = item.title_key
    if len(title.split()) < MIN_TITLE_WORDS:
        return set()
    return {f"{title}|{item.data.get('year') or ''}"}


def _title_author_keys(item: Item) -> Set[str]:
    """The title + first author key, when there is a first author."""
    if not (item.title_key and item.first_author):
        return set()
    return {f"{item.title_key}|{item.first_author}"}


def _title_author_pairs(items: List[Item], groups: "_Groups") -> List[Tuple[int, int]]:
    """Pairs with the same title, first author and preprint status, years at
    most one apart; without authors, titles of 3+ words and the same year.

    Only one item per group, year and preprint status is compared, and only
    groups still apart, so a publication found many times over many runs
    costs no more than one found once.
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
    """Same preprint status, and years at most one apart (the same year,
    or both unknown, when neither record has authors)."""
    if first.is_preprint != second.is_preprint:
        return False
    a, b = first.data.get("year"), second.data.get("year")
    if not first.first_author:
        return a == b
    return a is not None and b is not None and abs(int(a) - int(b)) <= 1


def _version_links(items: List[Item], groups: "_Groups") -> List[Match]:
    """Link every preprint group to every published group it matches.

    Matching keys: arXiv and other source ids, title + year, title + first
    author (any years: a preprint often precedes its publication by more
    than one), and the published DOI an arXiv entry names.
    """
    links: List[Match] = []
    for rule, keys_of in (
        ("source_id", Item.source_keys),
        ("title_year", _title_year_keys),
        ("title_author", _title_author_keys),
    ):
        for indexes in _buckets(items, keys_of).values():
            links.extend(_cross_status_links(rule, indexes, items, groups))
    links.extend(_published_doi_links(items))
    return links


def _cross_status_links(
    rule: str, indexes: List[int], items: List[Item], groups: "_Groups"
) -> List[Match]:
    """One link per (preprint group, published group) pair in a bucket."""
    by_status: Dict[bool, Dict[int, int]] = {True: {}, False: {}}
    for index in indexes:
        by_status[items[index].is_preprint].setdefault(groups.find(index), index)
    return [
        Match(rule, preprint, published)
        for preprint in by_status[True].values()
        for published in by_status[False].values()
    ]


def _published_doi_links(items: List[Item]) -> List[Match]:
    """Link arXiv preprints to the published versions their entries name."""
    by_doi: Dict[str, List[int]] = {}
    for index, item in enumerate(items):
        if item.doi and not item.is_preprint:
            by_doi.setdefault(item.doi, []).append(index)
    links = []
    for index, item in enumerate(items):
        for entry in item.data.get("related") or []:
            doi = normalize_doi(str(entry.get("doi") or ""))
            if entry.get("relation") == PREPRINT_OF and doi in by_doi:
                links.append(Match("published_doi", index, by_doi[doi][0]))
    return links


PairsFor = Callable[[List[Item], _Groups], List[Tuple[int, int]]]
_RULES: Tuple[Tuple[str, PairsFor], ...] = (
    ("seen_before", _seen_before_pairs),
    ("doi", _key_pairs(_doi_keys, same_status=False)),
    ("source_id", _key_pairs(Item.source_keys)),
    ("title_year", _key_pairs(_title_year_keys)),
    ("title_author", _title_author_pairs),
)
