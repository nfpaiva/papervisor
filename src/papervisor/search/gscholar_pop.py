"""Publish or Perish import, the ``gscholar_pop`` source.

Google Scholar has no API, so these searches are run by hand in Publish or
Perish with the query string the protocol generates, and exported as CSV.
The connector reads the export named by the query's ``pop_csv`` (relative to
the protocol file) and keeps a copy of it in the run.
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
        records = [row_to_record(row) for _, row in papers.iterrows()]
        yield Page(
            raw=path.read_bytes(),
            raw_ext="csv",
            records=records,
            total_available=len(records),
            request={"pop_csv": str(path)},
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
