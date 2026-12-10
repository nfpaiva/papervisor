"""``import-decisions``: merge screening decisions from a file into the corpus.

The file is CSV or JSON lines, one decision per row, keyed by ``record_id``
(a record's current id or any of its ``aliases``), with the contract's
field names: ``screen_decision`` (required), ``screen_stage``,
``screen_criterion``, ``screen_reason``, ``criteria_version``,
``screened_by``, ``human_override``. corpus.csv itself can be edited and
imported back: rows without a decision are skipped.

The whole file is checked first; if any row is wrong, nothing changes. A
decision marked ``human_override`` is only replaced by another human
decision, unless ``force``. Replaced decisions stay in
``screening_history``, and importing the same file twice changes nothing.
"""

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..dedupe.corpus import CORPUS_JSONL, read_jsonl, write_corpus
from .screening import (
    DECISIONS,
    EXCLUDE,
    FIELD_KEYS,
    STAGES,
    corpus_problems,
    current_decisions,
    stage_conflict,
    furthest,
    same_decision,
    set_fields,
)

INPUT_COLUMNS = frozenset({"record_id", *FIELD_KEYS})
TRUE_TEXT, FALSE_TEXT = {"true", "1", "yes", "y"}, {"false", "0", "no", "n", ""}


class DecisionsError(ValueError):
    """The decisions file has problems; nothing was imported."""

    def __init__(self, problems: List[str]) -> None:
        """Keep every problem; the message lists them all."""
        self.problems = problems
        listed = "\n  ".join(problems)
        super().__init__(f"{len(problems)} problem(s), nothing imported:\n  {listed}")


@dataclass
class ImportResult:
    """What an import did."""

    records: List[Dict[str, Any]]
    applied: List[str] = field(default_factory=list)
    unchanged: int = 0
    protected: List[str] = field(default_factory=list)
    without_decision: int = 0
    warnings: List[str] = field(default_factory=list)


@dataclass
class Defaults:
    """Values for rows that leave a column empty."""

    stage: str = STAGES[0]
    screened_by: Optional[str] = None


def import_decisions(
    out_dir: Path,
    path: Path,
    defaults: Optional[Defaults] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> ImportResult:
    """Apply the decisions in ``path`` to ``out_dir``'s corpus (not written)."""
    records = load_corpus(out_dir)
    rows, columns = read_rows(Path(path))
    return apply_decisions(
        records, rows, columns, Path(path).name, defaults, force, now
    )


def load_corpus(out_dir: Path) -> List[Dict[str, Any]]:
    """The corpus records, or DecisionsError if missing or invalid."""
    corpus_path = Path(out_dir) / CORPUS_JSONL
    if not corpus_path.is_file():
        raise DecisionsError([f"no corpus in {out_dir}: run 'papervisor dedupe' first"])
    records = read_jsonl(corpus_path)
    invalid = corpus_problems(records, conflicts=False)
    if invalid:
        raise DecisionsError([f"{CORPUS_JSONL}: {problem}" for problem in invalid])
    return records


def apply_decisions(
    records: List[Dict[str, Any]],
    rows: "Rows",
    columns: List[str],
    source: str,
    defaults: Optional[Defaults] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> ImportResult:
    """Apply decision rows to ``records`` in place; ``source`` names their origin.

    Rows are ``(line number, row)`` pairs with the import file's columns.
    On any problem DecisionsError is raised; ``records`` may then be partly
    changed, so the caller must not write them.
    """
    result = ImportResult(records=records)
    ignored = sorted(set(columns) - INPUT_COLUMNS)
    if ignored:
        result.warnings.append("columns ignored: " + ", ".join(ignored))
    stamp = {
        "at": (now or datetime.now(timezone.utc)).isoformat(),
        "source": source,
    }
    decisions = _parse(
        rows, record_index(records), defaults or Defaults(), stamp, result
    )
    # Title/abstract first, so a file may fix both stages of a record at once.
    decisions.sort(key=lambda item: STAGES.index(item[2]["stage"]))
    for position, _, entry in decisions:
        _apply(records[position], entry, force, result)
    problems = _conflicts(records, decisions)
    if problems:
        raise DecisionsError(problems)
    return result


def _conflicts(
    records: List[Dict[str, Any]], decisions: List[Tuple[int, int, Dict[str, Any]]]
) -> List[str]:
    """Stage conflicts anywhere in the imported corpus.

    A conflict on a record the file decided names the file's line; one the
    file left alone is already in the corpus and must be fixed too, or the
    PRISMA counts would miss it.
    """
    line_of = {position: number for position, number, _ in decisions}
    problems = []
    for position, record in enumerate(records):
        conflict = stage_conflict(current_decisions(record))
        if conflict:
            where = f"line {line_of[position]}" if position in line_of else CORPUS_JSONL
            problems.append(f"{where}: {record['record_id']}: {conflict}")
    return problems


def write_import(out_dir: Path, result: ImportResult) -> None:
    """Write the corpus an import produced."""
    write_corpus(Path(out_dir), result.records)


Rows = List[Tuple[int, Dict[str, Any]]]


def read_rows(path: Path) -> Tuple[Rows, List[str]]:
    """Return (line number, row) pairs and the column names."""
    if not path.is_file():
        raise DecisionsError([f"decisions file not found: {path}"])
    if path.suffix.lower() == ".csv":
        return _read_csv(path)
    return _read_json_lines(path)


def _read_csv(path: Path) -> Tuple[Rows, List[str]]:
    """Rows of a CSV file with a header line."""
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])  # reads the header
        rows: Rows = []
        start = reader.line_num + 1
        for row in reader:  # a quoted cell may span several lines
            rows.append((start, dict(row)))
            start = reader.line_num + 1
        return rows, columns


def _read_json_lines(path: Path) -> Tuple[Rows, List[str]]:
    """Rows of a JSON-lines file, one object per line."""
    rows: Rows = []
    columns: List[str] = []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DecisionsError([f"line {number}: not JSON ({exc.msg})"]) from None
            if not isinstance(row, dict):
                raise DecisionsError(
                    [f"line {number}: expected a JSON object, got {type(row).__name__}"]
                )
            rows.append((number, row))
            columns.extend(name for name in row if name not in columns)
    return rows, columns


def record_index(records: List[Dict[str, Any]]) -> Dict[str, int]:
    """Position of each record by its id and its aliases (ids win)."""
    index: Dict[str, int] = {}
    for position, record in enumerate(records):
        for alias in record.get("aliases") or []:
            index.setdefault(alias, position)
    for position, record in enumerate(records):
        index[record["record_id"]] = position
    return index


def _parse(
    rows: Rows,
    index: Dict[str, int],
    defaults: Defaults,
    stamp: Dict[str, str],
    result: ImportResult,
) -> List[Tuple[int, int, Dict[str, Any]]]:
    """Check every row; return (record position, line, history entry) triples."""
    problems: List[str] = []
    decisions: List[Tuple[int, int, Dict[str, Any]]] = []
    seen: Dict[Tuple[int, str], int] = {}
    no_criterion = 0
    for number, row in rows:
        entry, errors = _entry(row, defaults)
        if entry is None and not errors:
            result.without_decision += 1
            continue
        record_id = _text(row.get("record_id")) or ""
        position = index.get(record_id)
        if not record_id:
            errors.append("record_id is missing")
        elif position is None:
            errors.append(f"record_id {record_id!r} is not in the corpus")
        if errors or entry is None or position is None:
            problems.extend(f"line {number}: {error}" for error in errors)
            continue
        key = (position, entry["stage"])
        if key in seen:
            problems.append(
                f"line {number}: second decision for {record_id} at "
                f"{entry['stage']} (first on line {seen[key]})"
            )
            continue
        seen[key] = number
        no_criterion += entry["decision"] == EXCLUDE and not entry["criterion"]
        decisions.append((position, number, {**entry, **stamp}))
    if problems:
        raise DecisionsError(problems)
    if no_criterion:
        result.warnings.append(
            f"{no_criterion} exclusion(s) without screen_criterion: PRISMA "
            "counts them as '(no criterion)'"
        )
    return decisions


def _entry(
    row: Dict[str, Any], defaults: Defaults
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """A history entry from one row, or None for a row without a decision."""
    decision = (_text(row.get("screen_decision")) or "").lower()
    if not decision:
        return None, []
    errors = []
    if decision not in DECISIONS:
        errors.append(
            f"screen_decision {decision!r} is not one of {', '.join(DECISIONS)}"
        )
    stage = (_text(row.get("screen_stage")) or defaults.stage).lower()
    if stage not in STAGES:
        errors.append(f"screen_stage {stage!r} is not one of {', '.join(STAGES)}")
    override = _flag(row.get("human_override"))
    if override is None:
        errors.append(f"human_override {row.get('human_override')!r} is not true/false")
    entry = {
        "stage": stage,
        "decision": decision,
        "criterion": _text(row.get("screen_criterion")),
        "reason": _text(row.get("screen_reason")),
        "criteria_version": _text(row.get("criteria_version")),
        "screened_by": _text(row.get("screened_by")) or defaults.screened_by,
        "human_override": bool(override),
    }
    return entry, errors


def _text(value: Any) -> Optional[str]:
    """Stripped text, or None when empty."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _flag(value: Any) -> Optional[bool]:
    """A boolean from true/false, 1/0, yes/no or empty (false); else None."""
    if isinstance(value, bool):
        return value
    text = str(value if value is not None else "").strip().lower()
    if text in TRUE_TEXT:
        return True
    if text in FALSE_TEXT:
        return False
    return None


def _apply(
    record: Dict[str, Any], entry: Dict[str, Any], force: bool, result: ImportResult
) -> None:
    """Add one decision to a record, unless it repeats or is protected."""
    current = current_decisions(record)
    known = current.get(entry["stage"])
    label = f"{record['record_id']} ({entry['stage']})"
    if known is not None and same_decision(known, entry):
        result.unchanged += 1
        return
    if (
        known
        and known.get("human_override")
        and not entry["human_override"]
        and not force
    ):
        result.protected.append(label)
        return
    history = list(record.get("screening_history") or [])
    # A decision a tool wrote straight into the fields joins the history first.
    history += [
        {**e, "at": None, "source": "corpus fields"}
        for e in current.values()
        if not any(e is h for h in history)
    ]
    history.append(entry)
    record["screening_history"] = history
    set_fields(record, None)  # the fields now follow the history
    set_fields(record, furthest(current_decisions(record)))
    result.applied.append(label)
