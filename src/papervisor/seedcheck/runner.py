"""Check that the search finds the papers known to be relevant (#52).

The papers are the protocol's ``validation`` list, known before searching;
without one, its ``seeds``, which is weaker: a seed found by reading these
very results tests nothing. Each paper is looked for in the latest search
results of every query and source (see :mod:`.results`) by dedupe's rules:
the same DOI, else the same title (three words or more), of any year when
the paper gives none. A paper no search found is explained where possible
(see :mod:`.explain`), from the corpus record snowballing may have added and
from OpenAlex. Its abstract, which the block-by-block reasons test, is
looked for in the corpus, then on OpenAlex, then on arXiv (for a paper with
an arXiv id, or without a DOI), then on Semantic Scholar: the first that
has one (#66).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..dedupe.corpus import CORPUS_JSONL, read_jsonl
from ..progress import LOOKUP, STEP, ProgressFn, emit
from ..protocol.model import ARXIV, OPENALEX, SEMANTIC_SCHOLAR, Protocol, Seed
from ..snowball.identity import Known
from .explain import Metadata, Reason, explain
from .lookup import Found, SeedLookup, on_arxiv
from .results import Column, latest_results

VALIDATION, SEEDS = "validation", "seeds"


class SeedCheckError(ValueError):
    """The check cannot run; the message says why."""


@dataclass
class PaperResult:
    """One known paper: where it was found and, if nowhere, why perhaps."""

    seed: Seed
    marks: Dict[str, Optional[bool]]
    meta: Optional[Metadata] = None
    indexed: Dict[str, bool] = field(default_factory=dict)
    reasons: List[Reason] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        """Whether at least one search found the paper."""
        return any(self.marks.values())

    @property
    def found_by(self) -> List[str]:
        """The ``query/source`` columns that found the paper."""
        return [label for label, mark in self.marks.items() if mark]

    @property
    def label(self) -> str:
        """The paper as the protocol names it."""
        title = self.seed.title or (self.meta.title if self.meta else None)
        if title and self.seed.doi:
            return f"{title} (doi:{self.seed.doi})"
        return title or f"doi:{self.seed.doi}"


@dataclass
class SeedCheck:
    """The outcome of the check."""

    protocol: Protocol
    checked: str
    columns: List[Column]
    papers: List[PaperResult]
    skipped_runs: List[str] = field(default_factory=list)

    @property
    def found(self) -> int:
        """How many papers at least one search found."""
        return sum(paper.found for paper in self.papers)

    @property
    def missed(self) -> List[PaperResult]:
        """The papers no search found."""
        return [paper for paper in self.papers if not paper.found]


def papers_to_check(protocol: Protocol) -> Tuple[Tuple[Seed, ...], str]:
    """The ``validation`` papers, else the ``seeds``, and which list it is."""
    if protocol.validation:
        return protocol.validation, VALIDATION
    if protocol.seeds:
        return protocol.seeds, SEEDS
    raise SeedCheckError(
        "the protocol lists no 'validation' papers and no 'seeds' to check"
    )


def run_seed_check(
    protocol: Protocol,
    out_dir: Path,
    lookup: Optional[SeedLookup] = None,
    semantic_scholar: bool = False,
    progress: Optional[ProgressFn] = None,
) -> SeedCheck:
    """Run the check on ``out_dir``'s search runs.

    ``lookup`` (None: offline) explains misses with OpenAlex's metadata and
    indexing, and asks arXiv and Semantic Scholar for an abstract OpenAlex
    lacks; ``semantic_scholar`` asks Semantic Scholar about every missed
    paper, to tell whether it indexes it, when it is one of the protocol's
    sources.
    ``progress`` is told when the results are read and of each lookup.
    """
    out_dir = Path(out_dir)
    papers, checked = papers_to_check(protocol)
    if not (out_dir / "runs").is_dir():
        raise SeedCheckError(f"no runs in {out_dir}: run 'papervisor search' first")
    emit(progress, STEP, f"Reading the latest search results in {out_dir} ...")
    results = latest_results(protocol, out_dir)
    found_in = {c.label: _index(c.records) for c in results.columns if c.was_run}
    corpus = _corpus(out_dir)
    capped = [c.label for c in results.columns if c.capped]
    check = SeedCheck(protocol, checked, results.columns, [], results.skipped)
    asked = _Asked(lookup, semantic_scholar, progress)
    for seed in papers:
        marks = {
            c.label: _found(found_in[c.label], seed) if c.was_run else None
            for c in results.columns
        }
        paper = PaperResult(seed=seed, marks=marks)
        if not paper.found:
            _explain(paper, protocol, corpus, asked, capped)
        check.papers.append(paper)
    return check


@dataclass
class _Asked:
    """Which sources are asked about a missed paper, and who is told."""

    lookup: Optional[SeedLookup]
    semantic_scholar: bool
    progress: Optional[ProgressFn]
    lookups: int = 0

    def tell(self, paper: PaperResult, source: str, found: Found) -> None:
        """Report one lookup and its answer."""
        self.lookups += 1
        if found.error:
            answer = f"failed: {found.error}"
        else:
            answer = "indexed" if found.indexed else "not indexed"
            if found.indexed and not found.abstract:
                answer += ", no abstract"
        emit(
            self.progress,
            LOOKUP,
            f"  lookup {self.lookups}: {source}, {_short(paper.label)} ... {answer}",
            number=self.lookups,
            source=source,
            paper=paper.label,
            indexed=found.indexed,
            error=found.error,
        )


def _short(text: str, limit: int = 60) -> str:
    """``text`` cut to ``limit`` characters, for a progress line."""
    return text if len(text) <= limit else text[: limit - 3] + "..."


def seed_data(seed: Seed) -> Dict[str, Any]:
    """A seed as a record-like mapping, for matching."""
    return {"doi": seed.doi, "title": seed.title, "year": seed.year}


def _index(records: List[Dict[str, Any]]) -> "Known[bool]":
    """Index records by identity."""
    known: Known[bool] = Known()
    for record in records:
        known.add(record, True)
    return known


def _found(known: "Known[bool]", seed: Seed) -> bool:
    """Whether a known record is the seed."""
    return known.find(seed_data(seed), seed=True) is not None


def _corpus(out_dir: Path) -> "Known[Dict[str, Any]]":
    """The corpus records, indexed by identity."""
    known: Known[Dict[str, Any]] = Known()
    for record in read_jsonl(out_dir / CORPUS_JSONL):
        known.add(record, record)
    return known


def _explain(
    paper: PaperResult,
    protocol: Protocol,
    corpus: "Known[Dict[str, Any]]",
    asked: _Asked,
    capped: List[str],
) -> None:
    """Gather what is known about a missed paper and why it was missed."""
    meta = Metadata()
    record = corpus.find(seed_data(paper.seed), seed=True)
    if record is not None:
        _fill(meta, _from_record(record), "corpus")
    lookup = asked.lookup
    if lookup is not None:
        found = lookup.openalex(paper.seed)
        asked.tell(paper, OPENALEX, found)
        _note_lookup(paper, protocol, OPENALEX, found)
        _fill(meta, found, OPENALEX)
        if not meta.abstract and on_arxiv(paper.seed):
            found = lookup.arxiv(paper.seed)
            asked.tell(paper, ARXIV, found)
            _note_lookup(paper, protocol, ARXIV, found)
            _fill(meta, found, ARXIV)
        indexing = asked.semantic_scholar and SEMANTIC_SCHOLAR in protocol.sources
        if indexing or not meta.abstract:
            found = lookup.semantic_scholar(paper.seed)
            asked.tell(paper, SEMANTIC_SCHOLAR, found)
            _note_lookup(paper, protocol, SEMANTIC_SCHOLAR, found)
            _fill(meta, found, SEMANTIC_SCHOLAR)
    seed = paper.seed
    _fill(meta, Found(indexed=True, title=seed.title, year=seed.year), "protocol")
    paper.meta = meta
    paper.reasons = explain(protocol, meta, paper.indexed, capped)


def _from_record(record: Dict[str, Any]) -> Found:
    """A corpus record's title, abstract and year."""
    return Found(
        indexed=True,
        title=record.get("title"),
        abstract=record.get("abstract"),
        year=record.get("year"),
    )


def _note_lookup(
    paper: PaperResult, protocol: Protocol, source: str, found: Found
) -> None:
    """Record a source's answer: indexed or not, or why it could not tell."""
    if found.error:
        paper.notes.append(f"{source} lookup failed: {found.error}")
    elif source in protocol.sources:
        paper.indexed[source] = bool(found.indexed)


def _fill(meta: Metadata, found: Found, origin: str) -> None:
    """Fill the fields ``meta`` lacks from ``found``; note where they came from."""
    added = False
    for name in ("title", "abstract", "year", "language"):
        value = getattr(found, name)
        if getattr(meta, name) in (None, "") and value not in (None, ""):
            setattr(meta, name, value)
            added = True
    if added:
        meta.origins.append(origin)
