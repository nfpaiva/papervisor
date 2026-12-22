"""``papervisor snowball``: follow references and citations (#34).

Seeds are the corpus records whose ``screen_decision`` is ``include`` and the
protocol's ``seeds``. Each is looked up on every chosen source (unless the
source's id is already known) and expanded backward (the works it cites)
and/or forward (the works citing it): at most ``max_per_record`` records per
seed, source and direction. With ``depth`` > 1, the records one level found
are expanded in turn, before anyone screens them; records already in the
corpus are not expanded again (they are seeds already, or were screened).

The run is written like a search run, so ``papervisor dedupe`` merges it::

    runs/{run_id}/run.json                          kind "snowball": seeds,
                                                    expansions, counts
    runs/{run_id}/{source}/snowball/page_0001.json  raw responses, as received
    runs/{run_id}/{source}/snowball/page_0002.failed.json  one that could not be
                                                    read (secrets redacted)

In run.json, each saved page is listed as ``{file, request}``.
    runs/{run_id}/{source}/snowball/records.jsonl   the records found

Records found carry no ``found_by``, and one ``snowball`` entry
``{from_record_id, direction, source}`` per seed that led to them:
``backward`` means the seed cites the record, ``forward`` that the record
cites the seed. A protocol seed not in the corpus is written too, with
direction ``seed``, so it is screened like the rest. In the run, each entry
also names its seed by source id (``from_source_id``, e.g. ``openalex:w12``):
two seeds can share a ``t:`` id, and dedupe uses it to point the entry at
the right record, then drops it.

Whether a record is in the corpus, was expanded already, or is the seed
itself is decided by dedupe's rules (see :mod:`.identity`).
"""

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
)

from .. import __version__
from ..protocol.model import Protocol
from ..protocol.queries import run_metadata
from ..runkinds import SNOWBALL
from ..search.base import Page, SearchContext
from ..search.http import (
    SearchError,
    env_secrets,
    redact,
    redact_bytes,
    redact_request,
)
from ..search.records import Record
from ..search.runner import new_run_dir
from .identity import Known, same_as_all
from .sources import BACKWARD, FORWARD, CitationSource, Work

KIND = SNOWBALL
QUERY_ID = "snowball"
SEED = "seed"
INCLUDE = "include"
DEFAULT_MAX_PER_RECORD = 200
ORIGIN_CORPUS, ORIGIN_PROTOCOL, ORIGIN_FOUND = "corpus", "protocol", "found"
STATUS_OK, STATUS_ERROR = "ok", "error"

SourceFactory = Callable[[str], CitationSource]
Progress = Callable[[str], None]


@dataclass
class Settings:
    """How far to snowball."""

    sources: List[str]
    directions: List[str] = field(default_factory=lambda: [BACKWARD, FORWARD])
    depth: int = 1
    max_per_record: int = DEFAULT_MAX_PER_RECORD

    def to_dict(self) -> Dict[str, Any]:
        """Return the run.json entry."""
        return {
            "sources": list(self.sources),
            "directions": list(self.directions),
            "depth": self.depth,
            "max_per_record": self.max_per_record,
        }


@dataclass
class Start:
    """A record to expand, and where each source knows it."""

    work: Work
    depth: int
    origin: str
    label: str
    record_id: Optional[str] = None
    source_ids: Dict[str, str] = field(default_factory=dict)
    unresolved: Dict[str, str] = field(default_factory=dict)
    # Per source, the pages of its lookup (a failed one included), as saved.
    lookups: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    # Records naming this start (corpus record, records found or looked up).
    identities: List[Dict[str, Any]] = field(default_factory=list)

    def known(self) -> "Known[bool]":
        """The start's identities, to recognise it among records found."""
        known: Known[bool] = Known()
        for data in self.identities:
            known.add(data, True)
        return known

    def to_dict(self) -> Dict[str, Any]:
        """Return the run.json entry."""
        return {
            "record_id": self.record_id,
            "origin": self.origin,
            "label": self.label,
            "depth": self.depth,
            "source_ids": dict(self.source_ids),
            "unresolved": dict(self.unresolved),
            "lookups": {name: list(pages) for name, pages in self.lookups.items()},
        }


@dataclass
class Expansion:
    """One seed expanded in one direction on one source."""

    from_record_id: Optional[str]
    source: str
    direction: str
    depth: int
    status: str = STATUS_OK
    records: int = 0
    total_available: Optional[int] = None
    error: Optional[str] = None
    note: Optional[str] = None
    pages: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Return the run.json entry."""
        return dict(self.__dict__)


@dataclass
class SnowballResult:
    """Where a snowball run was written and how it went."""

    run_id: str
    run_dir: Path
    starts: List[Start]
    expansions: List[Expansion]
    records_per_source: Dict[str, int]

    @property
    def failed(self) -> List[Expansion]:
        """Expansions that ended in an error."""
        return [e for e in self.expansions if e.status == STATUS_ERROR]

    @property
    def lookup_errors(self) -> List[str]:
        """``label (source): error`` for each failed lookup."""
        return [
            f"{start.label} ({source}): {error}"
            for start in self.starts
            for source, error in start.unresolved.items()
            if error
        ]


def plan_seeds(protocol: Protocol, corpus: List[Dict[str, Any]]) -> List[Start]:
    """The level-1 starts: included corpus records, then protocol seeds.

    A protocol seed already in the corpus (by dedupe's rules: a seed given
    with a DOI never matches a record with another DOI) is expanded as that
    corpus record, once. A seed given as a title alone matches by title.
    """
    starts = [_corpus_start(r) for r in corpus if r.get("screen_decision") == INCLUDE]
    in_corpus: Known[Dict[str, Any]] = Known()
    for record in corpus:
        in_corpus.add(record, record)
    planned = {start.record_id for start in starts}
    for seed in protocol.seeds:
        data = {"doi": seed.doi, "title": seed.title, "year": seed.year}
        match = in_corpus.find(data, seed=True)
        if match is None:
            work = Work(doi=seed.doi, title=seed.title, year=seed.year)
            start = Start(work, 1, ORIGIN_PROTOCOL, seed.doi or seed.title or "")
            start.identities = [{"doi": seed.doi}] if seed.doi else []
            starts.append(start)
        elif match["record_id"] not in planned:
            planned.add(match["record_id"])
            starts.append(_corpus_start(match))
    return starts


def _corpus_start(record: Dict[str, Any]) -> Start:
    """A start for a corpus record, with the source ids it already has."""
    source_ids = {k: str(v) for k, v in (record.get("source_ids") or {}).items()}
    work = Work(
        doi=record.get("doi"),
        title=record.get("title"),
        year=record.get("year"),
        source_ids=source_ids,
    )
    return Start(
        work,
        1,
        ORIGIN_CORPUS,
        record.get("doi") or record.get("title") or record["record_id"],
        record_id=record["record_id"],
        identities=[record],
    )


def run_snowball(
    protocol: Protocol,
    protocol_path: Path,
    out_dir: Path,
    corpus: List[Dict[str, Any]],
    settings: Settings,
    source_for: SourceFactory,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    progress: Optional[Progress] = None,
) -> SnowballResult:
    """Snowball from the corpus and protocol seeds; write the run."""
    started = now or datetime.now(timezone.utc)
    metadata = run_metadata(protocol, protocol_path)["protocol"]
    run_id, run_dir = new_run_dir(Path(out_dir), started)
    sources = {name: source_for(name) for name in settings.sources}
    snowball = _Snowball(
        run_dir,
        sources,
        settings,
        SearchContext(env=dict(os.environ if env is None else env)),
        corpus,
        progress or (lambda message: None),
    )
    starts = plan_seeds(protocol, corpus)
    with _reporting_retries(sources, progress):
        snowball.run(starts)
    written = snowball.write_records()
    result = SnowballResult(
        run_id, run_dir, snowball.starts, snowball.expansions, written
    )
    _write_run_json(result, started, metadata, settings)
    return result


@contextmanager
def _reporting_retries(
    sources: Mapping[str, CitationSource], progress: Optional[Progress]
) -> Iterator[None]:
    """Send each source's HTTP retries to ``progress`` while the run lasts.

    A client waiting out HTTP 429s would otherwise say nothing for minutes.
    Each client gets back the hook it had afterwards, also on Ctrl-C; a
    source without an HTTP client has nothing to report.
    """
    hooked: List[Tuple[Any, Any]] = []
    try:
        for name, source in sources.items():
            client = getattr(source, "client", None)
            if progress is None or client is None or not hasattr(client, "on_retry"):
                continue
            hooked.append((client, client.on_retry))
            client.on_retry = _retry_reporter(name, progress)
        yield
    finally:
        while hooked:
            client, previous = hooked.pop()
            client.on_retry = previous


def _retry_reporter(name: str, progress: Progress) -> Callable[[str, float], None]:
    """Report one source's retries as ``papervisor search`` does."""

    def retrying(problem: str, wait: float) -> None:
        """Say what failed and how long the client waits."""
        progress(f"  {name}: {problem}, retrying in {wait:.0f} s")

    return retrying


@dataclass
class _Found:
    """A record found on one source, with every seed that led to it."""

    record: Record
    edges: Dict[str, Dict[str, Any]] = field(default_factory=dict)


class _Snowball:
    """The state of one run: what was expanded, found and saved."""

    def __init__(
        self,
        run_dir: Path,
        sources: Dict[str, CitationSource],
        settings: Settings,
        context: SearchContext,
        corpus: List[Dict[str, Any]],
        progress: Progress,
    ) -> None:
        """Prepare a run writing under ``run_dir``."""
        self.run_dir = run_dir
        self.sources = sources
        self.settings = settings
        self.context = context
        self.progress = progress
        self.found: Dict[str, Dict[str, _Found]] = {name: {} for name in sources}
        self.page_count: Dict[str, int] = {name: 0 for name in sources}
        self.in_corpus: Known[bool] = Known()
        for record in corpus:
            self.in_corpus.add(record, True)
        # Per source: a report expanded on one source may still turn up on
        # another under an id that source has not followed yet.
        self.expanded: Dict[str, Known[bool]] = {name: Known() for name in sources}
        self.starts: List[Start] = []
        self.expansions: List[Expansion] = []

    def run(self, starts: List[Start]) -> None:
        """Expand level by level, up to the configured depth."""
        level = 1
        while starts:
            for start in starts:
                self._expand_start(start)
            level += 1
            starts = self._frontier(level) if level <= self.settings.depth else []

    def _expand_start(self, start: Start) -> None:
        """Expand one start on every source and in every direction."""
        self.starts.append(start)
        followed = []
        for name, source in self.sources.items():
            source_id = self._resolve(start, name, source)
            if source_id is None:
                continue
            followed.append(name)
            for direction in self.settings.directions:
                self._expand(start, name, source, source_id, direction)
        for name in followed:
            for data in start.identities:
                self.expanded[name].add(data, True)

    def _resolve(
        self, start: Start, name: str, source: CitationSource
    ) -> Optional[str]:
        """This source's id for the start, looking it up when needed."""
        if start.work.source_ids.get(name):
            start.source_ids[name] = start.work.source_ids[name]
            return start.source_ids[name]
        if start.origin == ORIGIN_FOUND:
            return None  # found on another source: no lookups past level 1
        self.progress(f"looking up {start.label} on {name}")
        try:
            lookup = source.lookup(start.work, self.context)
        except (SearchError, ValueError, OSError) as exc:
            start.unresolved[name], failed = self._failure(name, exc)
            if failed is not None:
                start.lookups[name] = [failed]
            return None
        start.lookups[name] = [self._save(name, page) for page in lookup.pages]
        record = lookup.record
        if record is None or not record.source_ids.get(name):
            start.unresolved[name] = ""
            return None
        start.source_ids[name] = record.source_ids[name]
        start.identities.append(record.to_dict())
        if start.record_id is None:  # a protocol seed not in the corpus
            start.record_id = record.record_id
        if start.origin == ORIGIN_PROTOCOL:
            self._add(name, record, {"from_record_id": None, "direction": SEED})
        return start.source_ids[name]

    def _expand(
        self,
        start: Start,
        name: str,
        source: CitationSource,
        source_id: str,
        direction: str,
    ) -> None:
        """Follow one direction from one start on one source."""
        self.progress(f"{direction:<8} {start.label} on {name}")
        expansion = Expansion(start.record_id, name, direction, start.depth)
        self.expansions.append(expansion)
        own = start.known()
        edge = {
            "from_record_id": start.record_id,
            "direction": direction,
            "from_source_id": f"{name}:{source_id.lower()}",
        }
        records: List[Record] = []
        try:
            pages = source.neighbours(
                source_id, direction, self.settings.max_per_record, self.context
            )
            for page in pages:
                expansion.pages.append(self._save(name, page))
                expansion.total_available = page.total_available
                expansion.note = page.note or expansion.note
                records.extend(page.records)
                if len(records) >= self.settings.max_per_record:
                    break
        except (SearchError, ValueError, OSError) as exc:
            expansion.status = STATUS_ERROR
            expansion.error, failed = self._failure(name, exc)
            if failed is not None:
                expansion.pages.append(failed)
        for record in records[: self.settings.max_per_record]:
            if record.to_dict() not in own:  # not the seed itself
                self._add(name, record, edge)
                expansion.records += 1

    def _add(self, name: str, record: Record, edge: Dict[str, Any]) -> None:
        """Keep a found record and the edge that led to it."""
        key = record.source_ids.get(name) or record.record_id or record.title
        entry = self.found[name].setdefault(key, _Found(record))
        full = {**edge, "source": name}
        entry.edges.setdefault(json.dumps(full, sort_keys=True), full)

    def _save(self, name: str, page: Page, suffix: str = "") -> Dict[str, Any]:
        """Write a raw response; return its run.json entry."""
        self.page_count[name] += 1
        folder = self.run_dir / name / QUERY_ID
        folder.mkdir(parents=True, exist_ok=True)
        filename = f"page_{self.page_count[name]:04d}{suffix}.{page.raw_ext}"
        (folder / filename).write_bytes(page.raw)
        # Apart, so a request parameter (OpenAlex's "page") never hides the file.
        return {"file": f"{name}/{QUERY_ID}/{filename}", "request": dict(page.request)}

    def _failure(
        self, name: str, exc: Exception
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Return the error message and, if a response came, its saved entry.

        A response that arrived but could not be read is kept as
        ``page_NNNN.failed.{ext}``, with secrets redacted.
        """
        secrets = env_secrets(self.context.env)
        message = redact(f"{type(exc).__name__}: {exc}", secrets)
        if not isinstance(exc, SearchError) or exc.raw is None:
            return message, None
        page = Page(
            raw=redact_bytes(exc.raw, secrets),
            raw_ext=exc.raw_ext,
            records=[],
            request=redact_request(exc.request, secrets),
        )
        return message, self._save(name, page, suffix=".failed")

    def _frontier(self, level: int) -> List[Start]:
        """The records found so far that are neither in the corpus nor expanded."""
        groups: List[Tuple[Record, Dict[str, str], List[Dict[str, Any]]]] = []
        grouped: Known[int] = Known()
        for name, found in self.found.items():
            for entry in found.values():
                record, source_id = entry.record, entry.record.source_ids.get(name)
                data = record.to_dict()
                if (
                    not source_id
                    or data in self.in_corpus
                    or data in self.expanded[name]
                ):
                    continue
                # Join a group only if the record is the same report as all
                # its members (a record without a DOI must not bridge two
                # DOIs) and the group has no other id on this source.
                index = next(
                    (
                        i
                        for i in grouped.find_all(data)
                        if groups[i][1].get(name, source_id) == source_id
                        and same_as_all(data, groups[i][2])
                    ),
                    len(groups),
                )
                if index == len(groups):
                    groups.append((record, {}, []))
                groups[index][1][name] = source_id
                groups[index][2].append(data)
                grouped.add(data, index)
        return [
            Start(
                Work(record.doi, record.title, record.year, ids),
                level,
                ORIGIN_FOUND,
                record.doi or record.title,
                record_id=record.record_id,
                identities=identities,
            )
            for record, ids, identities in groups
        ]

    def write_records(self) -> Dict[str, int]:
        """Write each source's records.jsonl; return the counts."""
        written = {}
        for name, found in self.found.items():
            folder = self.run_dir / name / QUERY_ID
            folder.mkdir(parents=True, exist_ok=True)
            with open(folder / "records.jsonl", "w", encoding="utf-8") as handle:
                for entry in found.values():
                    entry.record.found_by = []
                    entry.record.snowball = [
                        entry.edges[k] for k in sorted(entry.edges)
                    ]
                    data = entry.record.to_dict()
                    handle.write(json.dumps(data, ensure_ascii=False) + "\n")
            written[name] = len(found)
        return written


def _write_run_json(
    result: SnowballResult,
    started: datetime,
    protocol: Dict[str, Any],
    settings: Settings,
) -> None:
    """Write run.json: protocol identity, settings, seeds, expansions, counts."""
    run = {
        "run_id": result.run_id,
        "kind": KIND,
        "papervisor_version": __version__,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "protocol": protocol,
        "settings": settings.to_dict(),
        "starts": [start.to_dict() for start in result.starts],
        "expansions": [e.to_dict() for e in result.expansions],
        "counts": _counts(result),
    }
    with open(result.run_dir / "run.json", "w", encoding="utf-8") as handle:
        json.dump(run, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def _counts(result: SnowballResult) -> Dict[str, Any]:
    """Seeds, expansions and records found."""
    return {
        "seeds": sum(start.depth == 1 for start in result.starts),
        "seeds_not_found": sum(
            start.depth == 1 and not start.source_ids for start in result.starts
        ),
        "records_expanded": len(result.starts),
        "expansions_failed": len(result.failed),
        "records_per_source": dict(result.records_per_source),
        "records_total": sum(result.records_per_source.values()),
    }


def describe(starts: Iterable[Start], settings: Settings) -> List[str]:
    """Lines describing a planned run, for ``--dry-run``."""
    starts = list(starts)
    lines = [
        f"{start.origin:<9} {start.label}"
        + (
            f"  [{', '.join(sorted(start.work.source_ids))}]"
            if start.work.source_ids
            else ""
        )
        for start in starts
    ]
    bound = len(starts) * len(settings.sources) * len(settings.directions)
    lines.append(
        f"{len(starts)} seeds x {len(settings.sources)} sources x "
        f"{len(settings.directions)} directions: up to "
        f"{bound * settings.max_per_record} records at depth 1"
    )
    if settings.depth > 1:
        lines.append(
            f"depth {settings.depth}: each level also expands every new record "
            f"found, up to {len(settings.directions) * settings.max_per_record} "
            "records each per source"
        )
    return lines
