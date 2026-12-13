"""Migrating an old project into a review folder, once.

The old project is copied whole into ``{out}/legacy`` (the backup, and the
source of everything below) and never changed. Then, in ``--out``:

1. ``protocol.yaml`` is written from the old ``search_queries.yaml``, its
   Publish or Perish exports read from ``legacy/results``;
2. the search and dedupe steps build ``corpus.jsonl`` from those exports,
   as for any review, so each old paper gets a ``record_id`` (duplicates
   the old UI kept apart become one record);
3. each old paper is found in the corpus by the id its own row gives;
4. its PDFs (a person's upload first) are taken through the full-text
   upload path, so the text is extracted again and the record's
   ``fulltext_*`` fields are set;
5. old screening actions, set after reading the full text, are imported as
   full-text decisions through the import-decisions path.

``migration_report.json`` lists what was migrated and what was not.
"""

import json
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from ..corpus.decisions import (
    Defaults,
    DecisionsError,
    apply_decisions,
    load_corpus,
    write_import,
)
from ..corpus.prisma import write_prisma
from ..corpus.screening import FULL_TEXT
from ..dedupe.corpus import corpus_lock
from ..dedupe.matching import Item
from ..dedupe.runner import run_dedupe
from ..fulltext.files import FulltextError
from ..fulltext.runner import Retriever
from ..protocol.loader import load_protocol
from ..protocol.model import Protocol
from ..search import default_connector
from ..search.runner import STATUS_OK, run_search
from ..data_loader import PublishOrPerishLoader
from .legacy_project import (
    CONSOLIDATED,
    PDF_FOLDERS,
    SEARCH_QUERIES,
    LegacyProject,
    OldPaper,
)

LEGACY_DIR = "legacy"
PROTOCOL_FILE = "protocol.yaml"
REPORT_FILE = "migration_report.json"
SOURCE = "migration"


class MigrationError(ValueError):
    """The migration cannot start; nothing was written."""


@dataclass
class MigrationReport:
    """What a migration did, written as ``migration_report.json``."""

    project: str
    out: str
    migrated_at: str
    protocol: str = PROTOCOL_FILE
    results_files_found: List[str] = field(default_factory=list)
    failed_queries: List[Dict[str, str]] = field(default_factory=list)
    old_papers: int = 0
    records: int = 0
    papers: Dict[str, str] = field(default_factory=dict)  # paper_id -> record_id
    unmatched: List[Dict[str, str]] = field(default_factory=list)
    pdfs_migrated: List[Dict[str, str]] = field(default_factory=list)
    pdfs_refused: List[Dict[str, str]] = field(default_factory=list)
    pdfs_not_migrated: List[Dict[str, str]] = field(default_factory=list)
    decisions_migrated: int = 0
    decision_problems: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """The report as JSON-ready data."""
        return asdict(self)


def migrate(
    project_dir: Path, out_dir: Path, now: Optional[datetime] = None
) -> MigrationReport:
    """Migrate the old project at ``project_dir`` into ``out_dir``.

    Raises MigrationError, before writing anything, if ``project_dir`` is
    not an old project (its files or queries cannot be read), or if
    ``out_dir`` is not empty or lies inside it: a migration runs once, and
    never writes into the project it migrates.
    """
    project_dir, out_dir = Path(project_dir), Path(out_dir)
    when = now or datetime.now(timezone.utc)
    try:  # everything that can fail on the old files, before copying anything
        LegacyProject.read(project_dir)
        legacy = load_protocol(project_dir / SEARCH_QUERIES)
    except ValueError as exc:  # a malformed CSV, status file or query file too
        raise MigrationError(str(exc)) from exc
    if out_dir.resolve().is_relative_to(project_dir.resolve()):
        raise MigrationError(
            f"{out_dir} is inside the old project: choose a folder outside it"
        )
    if out_dir.exists() and any(out_dir.iterdir()):
        raise MigrationError(f"{out_dir} is not empty: migrate into a new folder")
    report = MigrationReport(str(project_dir), str(out_dir), when.isoformat())
    legacy_dir = out_dir / LEGACY_DIR
    shutil.copytree(project_dir, legacy_dir)
    old = LegacyProject.read(legacy_dir)
    protocol = _write_protocol(legacy, project_dir, out_dir, report)
    _search_and_dedupe(protocol, out_dir, report, when)
    by_record = _match(old, out_dir, report)
    _migrate_pdfs(old, by_record, protocol.id, out_dir, report, when)
    _migrate_decisions(old, by_record, protocol.id, out_dir, report, when)
    (out_dir / REPORT_FILE).write_text(
        json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return report


def _write_protocol(
    legacy: Protocol, project_dir: Path, out_dir: Path, report: MigrationReport
) -> Protocol:
    """Write ``protocol.yaml`` from the old queries; return it as loaded.

    ``legacy`` was read from the project itself, so a missing project id
    still defaults to the project's folder name. A query without its
    ``results_file`` takes ``results/{id}.csv`` if the project has it.
    Each export is taken whole: the query's ``max_results`` is the number of
    rows it holds, not the old ``maximum_results`` asked of Publish or
    Perish, which the search would otherwise cut it to.
    """
    legacy_dir = out_dir / LEGACY_DIR
    queries: Dict[str, Any] = {}
    for query_id, query in legacy.queries.items():
        pop_csv = query.pop_csv
        if pop_csv is None and (legacy_dir / "results" / f"{query_id}.csv").is_file():
            pop_csv = f"results/{query_id}.csv"
            report.results_files_found.append(query_id)
        spec: Dict[str, Any] = {"raw": dict(query.raw)}
        if query.title:
            spec["title"] = query.title
        if pop_csv:
            spec["pop_csv"] = f"{LEGACY_DIR}/{pop_csv}"
            rows = _rows_in(legacy_dir / pop_csv)
            if rows:
                spec["max_results"] = rows
        queries[query_id] = spec
    data = {
        "id": legacy.id,
        "version": legacy.version,
        "title": legacy.title,
        "sources": list(legacy.sources),
        "language": legacy.language,
        "queries": queries,
    }
    path = out_dir / PROTOCOL_FILE
    header = (
        f"# Migrated by 'papervisor migrate' from {project_dir / SEARCH_QUERIES}.\n"
        "# The searches were run by hand in Publish or Perish; their exports\n"
        f"# are kept in {LEGACY_DIR}/results.\n"
    )
    body = yaml.safe_dump(
        {key: value for key, value in data.items() if value is not None},
        sort_keys=False,
        allow_unicode=True,
    )
    path.write_text(header + body, encoding="utf-8")
    return load_protocol(path)


def _rows_in(export: Path) -> int:
    """The rows of a Publish or Perish export, read as the search reads it."""
    if not export.is_file():
        return 0  # the search reports the missing export
    loader = PublishOrPerishLoader(export.parent)
    try:
        return len(loader.load_csv(export.name, normalize_columns=False))
    except (ValueError, OSError):  # empty or malformed: the search reports it
        return 0


def _search_and_dedupe(
    protocol: Protocol, out_dir: Path, report: MigrationReport, when: datetime
) -> None:
    """Build the corpus from the old exports, as 'search' and 'dedupe' do."""
    result = run_search(
        protocol, out_dir / PROTOCOL_FILE, out_dir, default_connector, env={}, now=when
    )
    report.failed_queries = [  # an export missing, or one that could not be read
        {"query_id": outcome.query.query_id, "error": outcome.error or outcome.status}
        for outcome in result.outcomes
        if outcome.status != STATUS_OK
    ]
    report.records = len(run_dedupe(protocol.id, out_dir, now=when).records)


def _match(
    old: LegacyProject, out_dir: Path, report: MigrationReport
) -> Dict[str, List[OldPaper]]:
    """Find each old paper's record; return the old papers by record_id.

    A paper with a DOI is found by it. Otherwise its title and year are all
    it has, and different works can share them (two papers called
    "Introduction" in one year): the candidates are every record its
    ``t:`` id may name, and every record with its title and year, and only
    one whose first author agrees, and that has no other DOI, is taken, even
    when it is the only candidate. A paper left with none, or several, is
    reported unmatched.
    """
    records = load_corpus(out_dir)
    named_by = _records_by_id(records)
    by_title = _records_by_title(records)
    report.old_papers = len(old.papers)
    by_record: Dict[str, List[OldPaper]] = {}
    for paper in old.papers.values():
        found = _find(Item(paper.record), records, named_by, by_title)
        if len(found) != 1:
            reason = "matches several records" if found else "not in the corpus"
            report.unmatched.append(
                {
                    "paper_id": paper.paper_id,
                    "title": paper.record.get("title") or "",
                    "reason": reason,
                }
            )
            continue
        position = found[0]
        record_id = records[position]["record_id"]
        report.papers[paper.paper_id] = record_id
        by_record.setdefault(record_id, []).append(paper)
    return by_record


def _find(
    item: Item,
    records: List[Dict[str, Any]],
    named_by: Dict[str, List[int]],
    by_title: Dict[str, List[int]],
) -> List[int]:
    """The positions of the records an old paper may be (one if it is found)."""
    if item.doi:
        found = named_by.get(item.computed_id or "", [])
        if len(found) == 1:
            return found
    candidates = dict.fromkeys(
        named_by.get(item.computed_id or "", [])
        + by_title.get(_title_year(item.data), [])
    )
    return [
        position for position in candidates if _same_work(Item(records[position]), item)
    ]


def _same_work(record: Item, paper: Item) -> bool:
    """Whether a record found by title and year may be the paper.

    Its first author must agree, and it must not carry another DOI: a paper
    whose DOI is not in the corpus is never given to a different work.
    """
    other_doi = bool(record.doi and paper.doi and record.doi != paper.doi)
    return not other_doi and _same_first_author(record, paper)


def _same_first_author(record: Item, paper: Item) -> bool:
    """Whether the first authors agree (or one side names none)."""
    return (
        not record.first_author
        or not paper.first_author
        or (record.first_author == paper.first_author)
    )


def _title_year(data: Dict[str, Any]) -> str:
    """A key of a work's normalised title and its year."""
    return f"{Item(data).title_key}|{data.get('year')}"


def _records_by_title(records: List[Dict[str, Any]]) -> Dict[str, List[int]]:
    """Each title-and-year key to the positions of the records that have it."""
    by_title: Dict[str, List[int]] = {}
    for position, record in enumerate(records):
        by_title.setdefault(_title_year(record), []).append(position)
    return by_title


def _records_by_id(records: List[Dict[str, Any]]) -> Dict[str, List[int]]:
    """Each id to the positions of the records it may name.

    A record is named by its id, its aliases, and the id its own metadata
    gives, which ``t:…#2`` shares with ``t:…``.
    """
    named_by: Dict[str, List[int]] = {}
    for position, record in enumerate(records):
        for key in Item(record, existing=True).id_keys():
            named_by.setdefault(key, []).append(position)
    return named_by


def _migrate_pdfs(
    old: LegacyProject,
    by_record: Dict[str, List[OldPaper]],
    protocol_id: str,
    out_dir: Path,
    report: MigrationReport,
    when: datetime,
) -> None:
    """Give each record the first usable PDF of its old papers.

    A person's upload (``pdfs/manual``) of any of them goes before the
    automatic downloads of all of them.
    """
    retriever = Retriever(out_dir, protocol_id, {}, now=lambda: when)
    for record_id, papers in by_record.items():
        files = sorted(  # stable: the old papers' order within each folder
            (name for paper in papers for name in paper.files),
            key=lambda name: not name.startswith(f"{PDF_FOLDERS[0]}/"),
        )
        for name in files:
            source = f"{LEGACY_DIR}/{name}"
            try:
                content = (old.path / name).read_bytes()
                retriever.from_upload({"record_id": record_id}, content, source)
            except (FulltextError, OSError) as exc:
                report.pdfs_refused.append({"file": source, "reason": str(exc)})
                continue
            report.pdfs_migrated.append({"record_id": record_id, "file": source})
            break
    for paper in old.papers.values():
        if paper.paper_id not in report.papers:
            for name in paper.files:
                report.pdfs_not_migrated.append(
                    {
                        "file": f"{LEGACY_DIR}/{name}",
                        "reason": "its paper was not found",
                    }
                )
    for name in old.unnumbered:
        report.pdfs_not_migrated.append(
            {"file": f"{LEGACY_DIR}/{name}", "reason": "no paper number in its name"}
        )


def _migrate_decisions(
    old: LegacyProject,
    by_record: Dict[str, List[OldPaper]],
    protocol_id: str,
    out_dir: Path,
    report: MigrationReport,
    when: datetime,
) -> None:
    """Import the old screening actions as full-text decisions."""
    for paper_id, action in old.orphan_actions.items():
        report.decision_problems.append(
            f"old paper {paper_id}: {action} not migrated, the paper is not in "
            f"{CONSOLIDATED}"
        )
    for paper in old.papers.values():
        if paper.action and paper.paper_id not in report.papers:
            report.decision_problems.append(
                f"old paper {paper.paper_id} ({paper.record.get('title') or ''}): "
                f"{paper.action} not migrated, the paper was not found in the corpus"
            )
    rows = []
    for record_id, papers in by_record.items():
        actions = {paper.action for paper in papers if paper.action}
        if len(actions) > 1:
            old_ids = ", ".join(paper.paper_id for paper in papers)
            report.decision_problems.append(
                f"{record_id}: old papers {old_ids} were both included and "
                "excluded; decide it again in the web UI"
            )
        elif actions:
            rows.append(
                {
                    "record_id": record_id,
                    "screen_decision": actions.pop(),
                    "screen_reason": "screening action in the old web UI",
                    "human_override": True,
                }
            )
    if not rows:
        return
    numbered = list(enumerate(rows, start=1))
    with corpus_lock(out_dir):
        records = load_corpus(out_dir)
        try:
            result = apply_decisions(
                records,
                numbered,
                list(rows[0]),
                SOURCE,
                Defaults(stage=FULL_TEXT),
                now=when,
            )
        except DecisionsError as exc:
            report.decision_problems += exc.problems
            return
        write_import(out_dir, result)
        write_prisma(out_dir, result.records, protocol_id, when)
    report.decisions_migrated = len(result.applied)
