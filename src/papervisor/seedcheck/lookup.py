"""Looking up a missed paper on the sources themselves.

OpenAlex gives the paper's title, abstract, year and language, which explain
a miss, and tells whether OpenAlex indexes it at all. Semantic Scholar tells
the same about itself. Both reuse snowballing's lookups: by DOI, then arXiv
id (Semantic Scholar), then exact title. arXiv is asked by arXiv id (read
from arXiv's own DOI), else by exact title.

OpenAlex has some papers without their abstract (many arXiv preprints), so
the seed check asks arXiv and Semantic Scholar for an abstract it still
lacks (#66).
"""

import json
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Protocol

from ..protocol.model import Seed
from ..search.arxiv import ArxivConnector
from ..search.base import Page, SearchContext
from ..search.http import SearchError, env_secrets, redact
from ..snowball.sources import (
    Lookup,
    OpenAlexCitations,
    SemanticScholarCitations,
    Work,
    title_matches,
)


@dataclass
class Found:
    """What a source knows about a paper; ``indexed`` False when it has none.

    ``error`` says why the source could not be asked (``indexed`` is then
    None: unknown).
    """

    indexed: Optional[bool]
    title: Optional[str] = None
    abstract: Optional[str] = None
    year: Optional[int] = None
    language: Optional[str] = None
    error: Optional[str] = None


class SeedLookup(Protocol):
    """Finds a paper on OpenAlex, on arXiv and on Semantic Scholar."""

    def openalex(self, seed: Seed) -> Found:
        """Find ``seed`` on OpenAlex."""
        ...  # pragma: no cover

    def arxiv(self, seed: Seed) -> Found:
        """Find ``seed`` on arXiv."""
        ...  # pragma: no cover

    def semantic_scholar(self, seed: Seed) -> Found:
        """Find ``seed`` on Semantic Scholar."""
        ...  # pragma: no cover


class ApiLookup:
    """The live lookups, with the run's environment (API keys)."""

    def __init__(
        self,
        env: Mapping[str, str],
        openalex: Optional[OpenAlexCitations] = None,
        semantic_scholar: Optional[SemanticScholarCitations] = None,
        arxiv: Optional[ArxivConnector] = None,
    ) -> None:
        """Use the given sources, or new ones with their default rate limits."""
        self.context = SearchContext(env=env)
        self.secrets = env_secrets(env)
        self._openalex = openalex or OpenAlexCitations()
        self._semantic_scholar = semantic_scholar or SemanticScholarCitations()
        self._arxiv = arxiv or ArxivConnector()

    def openalex(self, seed: Seed) -> Found:
        """Find ``seed`` on OpenAlex, with its language."""
        try:
            lookup = self._openalex.lookup(_work(seed), self.context)
        except (SearchError, ValueError, OSError) as exc:
            return self._failed(exc)
        found = _found(lookup)
        if lookup.record is not None:
            work_id = lookup.record.source_ids.get("openalex")
            found.language = _openalex_language(lookup.pages, work_id)
        return found

    def arxiv(self, seed: Seed) -> Found:
        """Find ``seed`` on arXiv: by its arXiv id, else by exact title."""
        work = _work(seed)
        if not work.arxiv_id and not work.title:
            return Found(indexed=False)
        try:
            page = self._arxiv.find(work.arxiv_id, work.title)
        except (SearchError, ValueError, OSError) as exc:
            return self._failed(exc)
        records = (r for r in page.records if work.arxiv_id or title_matches(r, work))
        return _found(Lookup(record=next(records, None), pages=[page]))

    def semantic_scholar(self, seed: Seed) -> Found:
        """Find ``seed`` on Semantic Scholar."""
        try:
            return _found(self._semantic_scholar.lookup(_work(seed), self.context))
        except (SearchError, ValueError, OSError) as exc:
            return self._failed(exc)

    def _failed(self, exc: Exception) -> Found:
        """An unknown answer, with the error (secrets removed)."""
        return Found(
            indexed=None, error=redact(f"{type(exc).__name__}: {exc}", self.secrets)
        )


def on_arxiv(seed: Seed) -> bool:
    """Whether arXiv is worth asking: the paper has an arXiv id, or no DOI."""
    return bool(_work(seed).arxiv_id or (not seed.doi and seed.title))


def _work(seed: Seed) -> Work:
    """The lookup target for a seed."""
    return Work(doi=seed.doi, title=seed.title, year=seed.year)


def _found(lookup: Lookup) -> Found:
    """Turn a lookup into what the check needs."""
    record = lookup.record
    if record is None:
        return Found(indexed=False)
    return Found(
        indexed=True, title=record.title, abstract=record.abstract, year=record.year
    )


def _openalex_language(pages: List[Page], wanted: Optional[str]) -> Optional[str]:
    """The ``language`` of the work ``wanted``, read from the raw responses.

    Records do not carry a language, so it is read from the page the record
    came from, by its OpenAlex id.
    """
    for page in pages:
        for work in _results(page.raw):
            if str(work.get("id", "")).rsplit("/", 1)[-1] == wanted:
                language = work.get("language")
                return str(language).lower() if language else None
    return None


def _results(raw: bytes) -> List[Any]:
    """The ``results`` of an OpenAlex response, or [] if unreadable."""
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    results = data.get("results") if isinstance(data, dict) else None
    return [work for work in results or [] if isinstance(work, dict)]
