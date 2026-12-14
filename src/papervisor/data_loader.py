"""CSV data loader for Publish or Perish exports."""

from pathlib import Path
import pandas as pd


class PublishOrPerishLoader:
    """Loads and processes CSV files exported from Publish or Perish."""

    # Standard column mapping for Publish or Perish exports
    STANDARD_COLUMNS = {
        "Cites": "citations",
        "Authors": "authors",
        "Title": "title",
        "Year": "year",
        "Source": "source",
        "Publisher": "publisher",
        "ArticleURL": "article_url",
        "CitesURL": "cites_url",
        "GSRank": "gs_rank",
    }

    def __init__(self, data_dir: Path):
        """Initialize with data directory path."""
        self.data_dir = Path(data_dir)

    def load_csv(self, filename: str, normalize_columns: bool = True) -> pd.DataFrame:
        """
        Load a Publish or Perish CSV file.

        Args:
            filename: Name/path of the CSV file to load (can be relative to
                data_dir or absolute)
            normalize_columns: Whether to normalize column names to standard format

        Returns:
            DataFrame with the loaded data
        """
        # Handle both absolute and relative paths
        if Path(filename).is_absolute():
            file_path = Path(filename)
        else:
            file_path = self.data_dir / filename

        if not file_path.exists():
            raise FileNotFoundError(f"CSV file not found: {file_path}")

        # Load CSV with proper encoding (Publish or Perish may use different encodings)
        try:
            df = pd.read_csv(file_path, encoding="utf-8")
        except UnicodeDecodeError:
            # Try alternative encodings
            for encoding in ["latin-1", "cp1252", "iso-8859-1"]:
                try:
                    df = pd.read_csv(file_path, encoding=encoding)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                raise ValueError(f"Could not decode CSV file: {file_path}")

        if normalize_columns:
            df = self._normalize_columns(df)

        # Clean and process the data
        df = self._clean_data(df)

        return df

    def _normalize_columns(self, df: pd.DataFrame) -> pd.DataFrame:
        """Normalize column names to standard format."""
        # Create a copy to avoid modifying original
        df_normalized = df.copy()

        # Rename columns according to mapping
        column_mapping = {}
        for col in df.columns:
            if col in self.STANDARD_COLUMNS:
                column_mapping[col] = self.STANDARD_COLUMNS[col]

        df_normalized = df_normalized.rename(columns=column_mapping)
        return df_normalized

    def _clean_data(self, df: pd.DataFrame) -> pd.DataFrame:
        """Clean and process the loaded data."""
        df_clean = df.copy()

        # Convert citations to numeric (handle cases where it might be string)
        if "citations" in df_clean.columns:
            df_clean["citations"] = pd.to_numeric(
                df_clean["citations"], errors="coerce"
            ).fillna(0)
        elif "Cites" in df_clean.columns:
            df_clean["Cites"] = pd.to_numeric(
                df_clean["Cites"], errors="coerce"
            ).fillna(0)

        # Convert year to numeric
        if "year" in df_clean.columns:
            df_clean["year"] = pd.to_numeric(df_clean["year"], errors="coerce")
        elif "Year" in df_clean.columns:
            df_clean["Year"] = pd.to_numeric(df_clean["Year"], errors="coerce")

        # Convert GS rank to numeric
        if "gs_rank" in df_clean.columns:
            df_clean["gs_rank"] = pd.to_numeric(df_clean["gs_rank"], errors="coerce")
        elif "GSRank" in df_clean.columns:
            df_clean["GSRank"] = pd.to_numeric(df_clean["GSRank"], errors="coerce")

        # Strip whitespace from string columns
        string_columns = df_clean.select_dtypes(include=["object"]).columns
        for col in string_columns:
            df_clean[col] = df_clean[col].astype(str).str.strip()

        # Remove rows where title is missing or empty
        title_col = "title" if "title" in df_clean.columns else "Title"
        if title_col in df_clean.columns:
            df_clean = df_clean[df_clean[title_col].notna()]
            df_clean = df_clean[df_clean[title_col] != ""]
            df_clean = df_clean[df_clean[title_col] != "nan"]

        return df_clean
