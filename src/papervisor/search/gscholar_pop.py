"""Publish or Perish import, the ``gscholar_pop`` source.

Google Scholar has no API, so these searches are run by hand in Publish or
Perish with the query string the protocol generates, and exported as CSV.
The connector reads the export named by the query's ``pop_csv`` (relative to
the protocol file) and keeps a copy of it in the run.

The other sources apply the protocol's years themselves; an export holds
whatever years were entered in Publish or Perish. Rows with a year outside
``year_from``-``year_to`` are left out here, and the page's note says how
many (#87). A row without a year is kept: nothing says it is outside.
"""

from pathlib import Path
from typing import Any, Iterator, List, Optional

import pandas as pd

from ..data_loader import PublishOrPerishLoader
from ..protocol.queries import SourceQuery
from .base import MissingImportError, Page, SearchContext
from .records import Record, clean_text, to_int


class PublishOrPerishConnector:
    """Turns a Publish or Perish CSV export into records."""

    name = "gscholar_pop"

    def search(self, query: SourceQuery, context: SearchContext) -> Iterator[Page]:
        """Yield the whole export as one page."""
        path = export_path(context)
        loader = PublishOrPerishLoader(path.parent)
        papers = loader.load_csv(path.name, normalize_columns=False)
        if "Title" not in papers.columns:
            raise ValueError(
                f"{path} has no 'Title' column: is it a Publish or Perish CSV export?"
            )
        rows = [row_to_record(row) for _, row in papers.iterrows()]
        start, end = _year(query, "year_from"), _year(query, "year_to")
        records = [r for r in rows if _within(r.year, start, end)]
        outside = len(rows) - len(records)
        yield Page(
            raw=path.read_bytes(),
            raw_ext="csv",
            records=records,
            total_available=len(rows),
            request={"pop_csv": str(path), "outside_years": outside},
            note=_outside_note(outside, start, end) if outside else None,
        )


def export_path(context: SearchContext) -> Path:
    """Return the export's path, or raise MissingImportError."""
    if not context.pop_csv:
        raise MissingImportError(
            "no Publish or Perish export: set 'pop_csv' on this query to the CSV "
            "exported after running its query string in Publish or Perish"
        )
    path = Path(context.pop_csv)
    if not path.is_absolute() and context.protocol_dir is not None:
        path = context.protocol_dir / path
    if not path.is_file():
        raise MissingImportError(f"Publish or Perish export not found: {path}")
    return path


def _year(query: SourceQuery, name: str) -> Optional[int]:
    """One end of the protocol's years, as the query's filters give it."""
    value = query.filters.get(name)
    return int(value) if value else None


def _within(year: Optional[int], start: Optional[int], end: Optional[int]) -> bool:
    """Whether a year is in the range; an unknown year always is."""
    if year is None:
        return True
    return (start is None or year >= start) and (end is None or year <= end)


def _outside_note(outside: int, start: Optional[int], end: Optional[int]) -> str:
    """Say how many rows were left out for their year."""
    years = f"{start or ''}-{end or ''}"
    rows = "1 row" if outside == 1 else f"{outside} rows"
    return f"{rows} outside the protocol's years {years} left out"


def row_to_record(row: Any) -> Record:
    """Map one Publish or Perish CSV row to a Record."""
    full_text = _value(row, "FullTextURL")
    source = _value(row, "Source")
    return Record(
        title=_value(row, "Title") or "",
        doi=_value(row, "DOI"),
        authors=_authors(_value(row, "Authors")),
        year=to_int(_value(row, "Year")),
        venue=source,
        venue_type=None,
        abstract=_value(row, "Abstract"),
        url=_value(row, "ArticleURL"),
        oa_pdf_url=full_text if full_text and "pdf" in full_text.lower() else None,
        cited_by_count=to_int(_value(row, "Cites")),
        is_preprint=bool(source and "arxiv" in source.lower()),
    )


def _value(row: Any, column: str) -> Optional[str]:
    """Return a cell as text, treating blanks and the string 'nan' as missing."""
    value = row.get(column)
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    text = clean_text(value)
    return None if text is None or text.lower() == "nan" else text


def _authors(value: Optional[str]) -> List[str]:
    """Split Publish or Perish's comma-separated author list."""
    if not value:
        return []
    return [name for name in (clean_text(part) for part in value.split(",")) if name]
