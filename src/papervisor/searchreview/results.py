"""What the searches returned, as the search review is told (#66).

A reviewer who sees only the protocol cannot know that a query returned
320 records of which 2 are on topic, or 4 records in all. So the review is
sent, for each query:

- **the counts of its latest run**, per source: the records kept, how many
  the source said it has, whether the result cap was hit, whether the query
  was edited since, and how many of the records contain a term of every
  block of the query (#67);
- **after merging**, how many of the corpus's records the query found, and
  how many only it found;
- **a sample of titles**, :data:`SAMPLE_SIZE` of the records of its latest
  run on any source, chosen at random with a fixed seed, so the same runs
  give the same sample.

The counts are read from each run's run.json and from ``found_by`` in the
corpus. Only for the sample are records read, and only their titles are
sent.
"""

import random
from pathlib import Path
from typing import Any, Dict, List

from ..identifiers import normalize_title
from ..protocol.model import Protocol
from ..searchstatus import Cell, QueryRow, search_status
from ..seedcheck.results import latest_results

SAMPLE_SIZE = 10
SAMPLE_SEED = "papervisor search review"


def search_results(
    protocol: Protocol, out_dir: Path, sample: bool
) -> List[Dict[str, Any]]:
    """Per query, what its latest run returned; [] before any search ran.

    ``sample`` adds the sampled titles.
    """
    out_dir = Path(out_dir)
    status = search_status(protocol, out_dir)
    if not status.runs:
        return []
    titles = sample_titles(protocol, out_dir) if sample else {}
    results = []
    for row in status.rows:
        entry = _query(row, status.has_corpus)
        if titles.get(row.query_id):
            entry["sample_titles"] = titles[row.query_id]
        results.append(entry)
    return results


def sample_titles(protocol: Protocol, out_dir: Path) -> Dict[str, List[str]]:
    """Per query, up to :data:`SAMPLE_SIZE` titles of its latest results.

    The records of every source are pooled, a title counted once. The
    choice depends only on the query's id and its titles.
    """
    pooled: Dict[str, Dict[str, str]] = {}
    for column in latest_results(protocol, Path(out_dir)).columns:
        titles = pooled.setdefault(column.query_id, {})
        for record in column.records:
            title = " ".join(str(record.get("title") or "").split())
            key = normalize_title(title)
            if key:
                titles.setdefault(key, title)
    samples = {}
    for query_id, titles in pooled.items():
        ordered = [titles[key] for key in sorted(titles)]
        # Not for security: a repeatable choice of which titles to show.
        chooser = random.Random(f"{SAMPLE_SEED}:{query_id}")  # nosec B311
        samples[query_id] = chooser.sample(ordered, min(SAMPLE_SIZE, len(ordered)))
    return samples


def _query(row: QueryRow, has_corpus: bool) -> Dict[str, Any]:
    """One query's counts."""
    entry: Dict[str, Any] = {
        "query_id": row.query_id,
        "per_source": {source: _cell(cell) for source, cell in row.cells.items()},
    }
    if has_corpus:
        entry["in_corpus"] = row.in_corpus
        entry["only_this_query"] = row.only
    return entry


def _cell(cell: Cell) -> Dict[str, Any]:
    """One query on one source: its latest good run, or that it has none."""
    if cell.records is None:
        return {"status": "failed" if cell.failed else "not_run"}
    found: Dict[str, Any] = {
        "records": cell.records,
        "available_on_source": cell.available,
        "hit_cap": cell.capped,
        "edited_since_run": cell.edited,
    }
    if cell.failed:
        found["latest_run_failed"] = True
    match = cell.term_match
    if match:
        found["contain_query_terms"] = match.get("matched")
        found["no_abstract_to_check"] = match.get("no_abstract")
    return found
