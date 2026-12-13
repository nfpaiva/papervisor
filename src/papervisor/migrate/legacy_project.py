"""Reading a project of the old web UI, under ``data/literature_reviews/``.

An old project keeps its papers by row position: ``pdfs/consolidated_papers.csv``
numbers them ``paper_id`` 0, 1, …; PDFs are named ``{paper_id}_….pdf`` in
``pdfs/manual`` and ``pdfs/automatic``; ``extraction_status.json`` is keyed by
``paper_id`` and may hold a ``screening_action`` (include or exclude) set on
the text-extraction page, that is, after reading the full text.
"""

import csv
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..search.gscholar_pop import row_to_record

SEARCH_QUERIES = "search_queries.yaml"
CONSOLIDATED = "pdfs/consolidated_papers.csv"
STATUS = "extraction_status.json"
PDF_FOLDERS = ("pdfs/manual", "pdfs/automatic")  # a person's choice first
OLD_ACTIONS = ("include", "exclude")
NUMBERED = re.compile(r"^(\d+)_")

# Some exports name the Publish or Perish columns in snake case.
POP_COLUMNS = {
    "Title": "title",
    "Authors": "authors",
    "Year": "year",
    "Source": "source",
    "ArticleURL": "article_url",
    "Cites": "citations",
}


class LegacyProjectError(ValueError):
    """The folder is not an old project that can be migrated."""


@dataclass
class OldPaper:
    """One row of the old consolidated list."""

    paper_id: str
    record: Dict[str, Any]  # as the search would build it from the same row
    files: List[str] = field(default_factory=list)  # relative to the project
    action: Optional[str] = None  # the old screening action, if any


@dataclass
class LegacyProject:
    """What an old project holds, by old ``paper_id``."""

    path: Path
    papers: Dict[str, OldPaper]
    unnumbered: List[str]  # PDFs whose name gives no paper_id
    orphan_actions: Dict[str, str]  # actions on paper_ids the list does not have

    @classmethod
    def read(cls, path: Path) -> "LegacyProject":
        """Read the project at ``path``; LegacyProjectError if it is not one."""
        path = Path(path)
        for needed in (SEARCH_QUERIES, CONSOLIDATED):
            if not (path / needed).is_file():
                raise LegacyProjectError(f"{path} has no {needed}: not an old project")
        papers = {paper.paper_id: paper for paper in _papers(path / CONSOLIDATED)}
        unnumbered = []
        for relpath in _pdfs(path):
            number = NUMBERED.match(Path(relpath).name)
            paper_id = paper_number(number.group(1)) if number else None
            if paper_id in papers:
                papers[paper_id].files.append(relpath)
            else:
                unnumbered.append(relpath)
        orphans = {}
        for key, entry in _status(path / STATUS).items():
            action = entry.get("screening_action") if isinstance(entry, dict) else None
            if action not in OLD_ACTIONS:
                continue
            paper_id = paper_number(key)
            if paper_id in papers:
                papers[paper_id].action = action
            else:
                orphans[paper_id] = action
        return cls(path, papers, unnumbered, orphans)


def paper_number(value: Any) -> str:
    """A paper_id as the old UI read it: ``0``, ``0.0`` and ``00`` are paper 0."""
    text = str(value).strip()
    try:
        number = float(text)
    except ValueError:
        return text
    return str(int(number)) if number.is_integer() and number >= 0 else text


def _papers(consolidated: Path) -> List[OldPaper]:
    """The consolidated rows, each as the record the search makes of it."""
    with open(consolidated, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    papers = []
    for position, row in enumerate(rows):
        for pop, snake in POP_COLUMNS.items():
            if pop not in row and snake in row:
                row[pop] = row[snake]
        paper_id = paper_number(row.get("paper_id") or position)
        papers.append(OldPaper(paper_id, row_to_record(row).to_dict()))
    return papers


def _pdfs(project: Path) -> List[str]:
    """Every PDF the old UI kept, relative to the project, manual ones first."""
    found = []
    for folder in PDF_FOLDERS:
        if (project / folder).is_dir():
            found += sorted(
                str(path.relative_to(project))
                for path in (project / folder).iterdir()
                if path.is_file() and path.suffix.lower() == ".pdf"
            )
    return found


def _status(path: Path) -> Dict[str, Any]:
    """The old extraction status, or nothing if there is none."""
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}
