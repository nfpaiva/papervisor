"""Unit tests for the Publish or Perish CSV loader."""

from pathlib import Path

from papervisor.data_loader import PublishOrPerishLoader

EXAMPLE_EXPORTS = Path(__file__).parent.parent.parent / "examples" / "pop"


def test_the_example_export_loads_with_normalised_columns() -> None:
    """The example's q1 export loads, with snake-case column names."""
    df = PublishOrPerishLoader(EXAMPLE_EXPORTS).load_csv("q1.csv")
    assert len(df) == 18
    for column in ("title", "authors", "year", "citations"):
        assert column in df.columns
    assert (
        df["title"].iloc[0]
        == "Predicting call center performance with machine learning"
    )


def test_raw_columns_are_kept_when_asked() -> None:
    """Without normalising, the export's own column names stay."""
    df = PublishOrPerishLoader(EXAMPLE_EXPORTS).load_csv(
        "q1.csv", normalize_columns=False
    )
    assert {"Title", "Authors", "Year", "Cites"} <= set(df.columns)


def test_a_header_only_file_is_an_empty_table(tmp_path: Path) -> None:
    """A header-only export gives an empty, valid table."""
    (tmp_path / "empty.csv").write_text("Title,Authors,Year,Cites\n")
    df = PublishOrPerishLoader(tmp_path).load_csv("empty.csv")
    assert len(df) == 0
