"""How many of a query's results contain the query's own terms (#67).

A source may match a query more loosely than it reads: word stems, or the
words of a quoted phrase near each other. A search then returns hundreds of
records of which a few contain the phrase, and nothing says so. After each
search, the records are checked against the query's blocks:

- a record **matches** when its title or abstract contains at least one
  term of every block of the query. Terms are matched as plain text after
  the normalisation of titles (case, accents, hyphens and other punctuation
  ignored), from the start of a word: "call center" is in "call centers",
  "routing" is not in "rerouting". This is looser than the seed check's
  whole words, so that a plural is not reported as a missing term. A block
  that lists both spellings of a word matches either. The title and the
  abstract are searched apart, so a phrase is not found half in each.
- records that do not match and have **no abstract** are counted apart: a
  term can be in an abstract the source did not return.
- the match is **low** when fewer than half of the records that could be
  judged match, for a query with at least :data:`MIN_JUDGED` of them.

Nothing is dropped: this is a report, kept in run.json and printed in the
search summary. Raw queries have no blocks and are not checked.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from ..identifiers import normalize_title
from .records import Record

MIN_JUDGED = 10
LOW_SHARE = 0.5


@dataclass
class TermMatch:
    """One search's records against the terms of its query.

    ``blocks`` maps each block of the query to the records containing one
    of its terms; ``no_abstract`` counts the records that do not match and
    came without an abstract.
    """

    records: int = 0
    matched: int = 0
    no_abstract: int = 0
    blocks: Dict[str, int] = field(default_factory=dict)

    @property
    def judged(self) -> int:
        """The records that match, or whose abstract shows they do not."""
        return self.records - self.no_abstract

    @property
    def low(self) -> bool:
        """Whether most of the records that could be judged lack the terms."""
        return self.judged >= MIN_JUDGED and self.matched < LOW_SHARE * self.judged

    def to_dict(self) -> Dict[str, Any]:
        """The run.json entry."""
        return {
            "records": self.records,
            "matched": self.matched,
            "no_abstract": self.no_abstract,
            "blocks": dict(self.blocks),
            "low": self.low,
        }

    def warning(self, label: str) -> str:
        """``q7/openalex: 2 of 280 records contain a term of block 'b'``."""
        if len(self.blocks) == 1:
            what = f"a term of block '{next(iter(self.blocks))}'"
        else:
            weakest = min(self.blocks, key=lambda name: self.blocks[name])
            what = (
                f"a term of every block (block '{weakest}' is in "
                f"{self.blocks[weakest]})"
            )
        text = f"{label}: {self.matched} of {self.records} records contain {what}"
        if self.no_abstract:
            text += f"; {self.no_abstract} more have no abstract to check"
        return text


def match_terms(
    blocks: Mapping[str, Sequence[str]], records: Iterable[Record]
) -> Optional[TermMatch]:
    """Check ``records`` against ``blocks`` (name to terms) of their query.

    Returns None when there is nothing to check against (a raw query).
    """
    if not blocks:
        return None
    wanted = {
        name: [f" {words}" for words in map(normalize_title, terms) if words]
        for name, terms in blocks.items()
    }
    match = TermMatch(blocks={name: 0 for name in blocks})
    for record in records:
        # Each field apart: a phrase must not match across the two.
        texts = [
            " " + normalize_title(text or "")
            for text in (record.title, record.abstract)
        ]
        found = [
            name
            for name, terms in wanted.items()
            if any(term in text for term in terms for text in texts)
        ]
        for name in found:
            match.blocks[name] += 1
        match.records += 1
        if len(found) == len(blocks):
            match.matched += 1
        elif not (record.abstract or "").strip():
            match.no_abstract += 1
    return match


def warnings_of(entries: Iterable[Mapping[str, Any]]) -> List[str]:
    """The warnings of a run, from its run.json entries or their like."""
    lines = []
    for entry in entries:
        found = entry.get("term_match")
        if not isinstance(found, Mapping) or not found.get("low"):
            continue
        match = TermMatch(
            records=int(found.get("records") or 0),
            matched=int(found.get("matched") or 0),
            no_abstract=int(found.get("no_abstract") or 0),
            blocks={str(k): int(v) for k, v in (found.get("blocks") or {}).items()},
        )
        lines.append(match.warning(f"{entry.get('query_id')}/{entry.get('source')}"))
    return lines
