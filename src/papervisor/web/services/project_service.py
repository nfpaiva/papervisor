"""
Project-related business logic for Papervisor web app (refactored).
"""

import ast
import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import pandas as pd

CONSOLIDATED_FILENAME = "consolidated_papers.csv"


def normalise_paper_id(value: Any) -> str:
    """Return ``value`` as a canonical paper id string ("3.0" and 3 become "3")."""
    text = str(value).strip()
    try:
        number = float(text)
    except ValueError:
        return text
    return str(int(number)) if number.is_integer() else text


def ensure_paper_ids(df: pd.DataFrame) -> pd.DataFrame:
    """Give every row a string ``paper_id``, falling back to the row index.

    Consolidated CSVs written by the core/CLI path have no ``paper_id`` column.
    The convention shared by the review page and the duplicate resolution is
    ``paper_id == row index``, so missing ids (column or cell) use the index.
    """
    index_ids = pd.Series(df.index.astype(str), index=df.index)
    if "paper_id" not in df.columns:
        df.insert(0, "paper_id", index_ids)
        return df
    ids = df["paper_id"].astype(object)
    df["paper_id"] = ids.where(ids.notna(), index_ids).map(normalise_paper_id)
    return df


def _as_bool(value: Any) -> bool:
    """Interpret CSV cell values such as True, "true", 1 or "1" as booleans."""
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    if value is None or pd.isna(value):
        return False
    return bool(value)


def _form_lists(form_data: Mapping[str, Any]) -> Dict[str, List[str]]:
    """Return every form field as a list of its string values.

    A Werkzeug ``MultiDict`` (``request.form``) keeps repeated fields such as
    the hidden ``group_*`` inputs only through ``getlist``; plain mappings may
    hold scalars or lists.
    """
    getlist = getattr(form_data, "getlist", None)
    fields: Dict[str, List[str]] = {}
    for key in form_data.keys():
        values = getlist(key) if getlist else form_data[key]
        if not isinstance(values, (list, tuple)):
            values = [values]
        fields[key] = [str(v) for v in values]
    return fields


class ProjectService:
    """Project overview, consolidation and duplicate-resolution operations."""

    def __init__(self, papervisor: Any, data_dir: str = "data") -> None:
        """Bind the service to a Papervisor instance and its data directory."""
        self.papervisor = papervisor
        self.data_dir = data_dir

    # ------------------------------------------------------------------
    # Project overview (landing page and per-project dashboard)
    # ------------------------------------------------------------------
    def _project_dir(self, project: Any) -> Path:
        """Return the on-disk directory of ``project``."""
        return Path(self.data_dir) / str(project.project_path)

    def _load_queries(self, project_id: str) -> List[Any]:
        """Return the project's search queries, or [] if they cannot be loaded."""
        try:
            return list(self.papervisor.list_project_queries(project_id))
        except Exception as e:
            print(f"Error loading queries for project {project_id}: {e}")
            return []

    def _query_stats(
        self, project_id: str, queries: List[Any]
    ) -> Dict[str, Optional[Dict[str, int]]]:
        """Return ``{query_id: {"paper_count": n}}`` (None when no results file)."""
        stats: Dict[str, Optional[Dict[str, int]]] = {}
        for query in queries:
            stats[query.id] = None
            try:
                results_dir = (
                    self.papervisor.project_manager.get_project_results_directory(
                        project_id
                    )
                )
                query_file = results_dir / Path(query.results_file).name
                if query_file.is_file():
                    stats[query.id] = {"paper_count": len(pd.read_csv(query_file))}
            except Exception as e:
                print(f"Error loading query stats for {query.id}: {e}")
        return stats

    def get_project_stats(self, project: Any) -> Dict[str, Any]:
        """Compute paper, download and consolidation figures from project files."""
        pdfs_dir = self._project_dir(project) / "pdfs"
        consolidated_path = pdfs_dir / CONSOLIDATED_FILENAME
        stats: Dict[str, Any] = {
            "total_papers": 0,
            "downloaded_papers": sum(
                len(list((pdfs_dir / source).glob("*.pdf")))
                for source in ("automatic", "manual")
            ),
            "has_consolidated": consolidated_path.is_file(),
            "consolidated_date": None,
            "duplicates_resolved": False,
            "papers_to_progress": 0,
        }
        if not stats["has_consolidated"]:
            return stats
        stats["consolidated_date"] = datetime.datetime.fromtimestamp(
            consolidated_path.stat().st_mtime
        ).strftime("%Y-%m-%d")
        try:
            df = pd.read_csv(consolidated_path)
        except Exception as e:
            print(f"Error reading {consolidated_path}: {e}")
            return stats
        stats["total_papers"] = len(df)
        if "will_progress" in df.columns and df["will_progress"].notna().any():
            stats["duplicates_resolved"] = True
            stats["papers_to_progress"] = int(df["will_progress"].map(_as_bool).sum())
        return stats

    def get_projects_with_stats(self) -> Dict[str, Any]:
        """Return the landing page context: projects with queries and statistics."""
        projects = self.papervisor.list_projects()
        project_queries: Dict[str, List[Any]] = {}
        project_stats: Dict[str, Dict[str, Any]] = {}
        query_stats: Dict[str, Dict[str, Any]] = {}
        for project in projects:
            queries = self._load_queries(project.project_id)
            project_queries[project.project_id] = queries
            project_stats[project.project_id] = self.get_project_stats(project)
            query_stats[project.project_id] = self._query_stats(
                project.project_id, queries
            )
        return {
            "projects": projects,
            "project_queries": project_queries,
            "project_stats": project_stats,
            "query_stats": query_stats,
        }

    def get_project_dashboard(self, project_id: str) -> Dict[str, Any]:
        """Return the context for one project's dashboard page."""
        if not project_id:
            return {"error": "Project ID is required."}
        project = self.papervisor.get_project(project_id)
        if not project:
            return {"error": f"Project '{project_id}' not found"}
        queries = self._load_queries(project_id)
        return {
            "project": project,
            "project_id": project_id,
            "queries": queries,
            "query_stats": self._query_stats(project_id, queries),
            "stats": self.get_project_stats(project),
        }

    # ------------------------------------------------------------------
    # Consolidation
    # ------------------------------------------------------------------
    def consolidate_project(self, project_id: str) -> Dict[str, Any]:
        """
        Concatenate all query result CSVs for a project into one DataFrame and write consolidated_papers.csv (no deduplication).
        Adds merged_source_queries as an array, and leaves deduplication columns empty (to be filled after deduplication step).
        """
        if not project_id:
            return {"error": "Project ID is required."}
        # Get project path
        current_project = self.papervisor.get_project(project_id)
        if not current_project:
            return {"error": f"Project '{project_id}' not found"}
        project_path = self._project_dir(current_project)
        results_dir = project_path / "results"
        pdfs_dir = project_path / "pdfs"
        # Find all query CSVs in results_dir (excluding consolidated_papers.csv)
        query_csvs = [
            f for f in results_dir.glob("*.csv") if f.name != CONSOLIDATED_FILENAME
        ]
        if not query_csvs:
            return {"error": "No query CSVs found to consolidate."}
        # Read and concatenate all query CSVs
        dfs = []
        for csv_path in query_csvs:
            try:
                df = pd.read_csv(csv_path)
                df["source_queries"] = csv_path.stem  # Track source query
                dfs.append(df)
            except Exception as e:
                print(f"Error reading CSV {csv_path}: {e}")
                continue
        if not dfs:
            return {"error": "No valid query CSVs to consolidate."}
        all_papers = pd.concat(dfs, ignore_index=True)
        # Assign paper_id as first column (no deduplication)
        all_papers = all_papers.reset_index(drop=True)
        all_papers.insert(0, "paper_id", all_papers.index.astype(str))
        # Aggregate merged_source_queries as an array of unique queries per paper
        if "merged_source_queries" not in all_papers.columns:
            grouped = (
                all_papers.groupby("paper_id")["source_queries"]
                .apply(lambda x: list(sorted(set(x))))
                .reset_index()
            )
            all_papers = all_papers.drop_duplicates(subset=["paper_id"]).reset_index(
                drop=True
            )
            all_papers = all_papers.merge(grouped, on="paper_id", suffixes=("", "_agg"))
            all_papers["merged_source_queries"] = all_papers[
                "source_queries_agg"
            ].apply(lambda x: str(x))
            all_papers = all_papers.drop(
                columns=["source_queries_agg"]
            )  # keep original source_queries for traceability
        # Prepare empty columns for deduplication/selection (empty string, not False/[])
        all_papers["is_duplicate"] = ""
        all_papers["duplicate_group"] = ""
        all_papers["is_reference"] = ""
        all_papers["will_progress"] = ""
        # Write consolidated_papers.csv (pdfs/ may not exist yet for a new project)
        pdfs_dir.mkdir(parents=True, exist_ok=True)
        consolidated_path = pdfs_dir / CONSOLIDATED_FILENAME
        all_papers.to_csv(consolidated_path, index=False)
        return {
            "status": "success",
            "project_id": project_id,
            "consolidated_path": str(consolidated_path),
        }

    # ------------------------------------------------------------------
    # Legacy duplicate marking (duplicate_of_<paper_id> = <reference_id>)
    # ------------------------------------------------------------------
    def mark_duplicates(
        self, project_id: str, form_data: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """Persist ``duplicate_of_<paper_id>`` form assignments to the CSV.

        Each listed paper is marked ``is_duplicate`` with ``duplicate_of`` set
        to its reference, and the reference is un-marked. ``is_reference`` and
        ``will_progress`` (``is_reference OR NOT is_duplicate``) are rewritten
        for every row so downstream steps see a consistent selection.
        """
        df, consolidated_path = self._load_project_for_duplicates(project_id)
        if isinstance(df, dict):  # Error case
            return df
        mappings = self._parse_duplicate_mappings(form_data)
        if not mappings:
            return {
                "status": "info",
                "project_id": project_id,
                "marked": 0,
                "message": "No duplicate relationships were specified.",
            }
        df, marked = self._apply_duplicate_mappings(ensure_paper_ids(df), mappings)
        df.to_csv(consolidated_path, index=False)
        return {
            "status": "success",
            "project_id": project_id,
            "marked": marked,
            "message": (
                f"Marked {marked} papers as duplicates with their reference papers."
            ),
        }

    @staticmethod
    def _parse_duplicate_mappings(form_data: Mapping[str, Any]) -> Dict[str, str]:
        """Extract ``{paper_id: reference_id}`` from ``duplicate_of_*`` fields."""
        mappings: Dict[str, str] = {}
        for key, values in _form_lists(form_data).items():
            if not key.startswith("duplicate_of_"):
                continue
            reference_id = values[0].strip() if values else ""
            if reference_id:
                paper_id = normalise_paper_id(key[len("duplicate_of_") :])
                mappings[paper_id] = normalise_paper_id(reference_id)
        return mappings

    @staticmethod
    def _apply_duplicate_mappings(
        df: pd.DataFrame, mappings: Dict[str, str]
    ) -> Tuple[pd.DataFrame, int]:
        """Apply duplicate -> reference assignments; return the frame and count."""
        is_duplicate = (
            df["is_duplicate"].map(_as_bool)
            if "is_duplicate" in df.columns
            else pd.Series(False, index=df.index)
        )
        duplicate_of = (
            df["duplicate_of"].map(
                lambda v: "" if pd.isna(v) else normalise_paper_id(v)
            )
            if "duplicate_of" in df.columns
            else pd.Series("", index=df.index)
        )
        ids = df["paper_id"].astype(str)
        known_ids = set(ids)
        marked = 0
        for paper_id, reference_id in mappings.items():
            if paper_id == reference_id or not {paper_id, reference_id} <= known_ids:
                print(f"Skipping invalid duplicate mapping {paper_id}->{reference_id}")
                continue
            is_duplicate[ids == paper_id] = True
            duplicate_of[ids == paper_id] = reference_id
            # The reference itself must not be marked as a duplicate
            is_duplicate[ids == reference_id] = False
            duplicate_of[ids == reference_id] = ""
            marked += 1
        df["is_duplicate"] = is_duplicate.astype(bool)
        df["duplicate_of"] = duplicate_of
        df["is_reference"] = ids.isin(set(duplicate_of[duplicate_of != ""])) & (
            ~df["is_duplicate"]
        )
        df["will_progress"] = df["is_reference"] | (~df["is_duplicate"])
        return df, marked

    # ------------------------------------------------------------------
    # Duplicate-group resolution (review page form)
    # ------------------------------------------------------------------
    def resolve_duplicates_and_proceed(
        self, project_id: str, form_data: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """
        Resolve the review page's duplicate groups into consolidated_papers.csv.

        The form posts every member of a duplicate group as a repeated
        ``group_<group_id>`` field and the chosen record as
        ``reference_<group_id>``. Within a group the chosen record gets
        is_reference=True and the others False. Papers outside any group are
        unique: is_duplicate=False, is_reference=False. Every row gets
        will_progress = is_reference OR NOT is_duplicate, so unique papers and
        group references continue to download/extraction.
        """
        # Load and validate project data
        df, consolidated_path = self._load_project_for_duplicates(project_id)
        if isinstance(df, dict):  # Error case
            return df

        # Initialize required columns (and paper_id = row index if missing)
        df = self._initialize_duplicate_columns(ensure_paper_ids(df))

        # Process form data to build group mappings
        paper_to_group, group_to_papers, ref_paper_map = self._parse_form_data(
            form_data
        )

        # Apply duplicate group logic
        df = self._apply_duplicate_grouping(df, paper_to_group, group_to_papers)

        # Set reference relationships
        df = self._set_reference_relationships(df, paper_to_group, ref_paper_map)

        # Save updated dataframe
        df.to_csv(consolidated_path, index=False)
        return {
            "status": "success",
            "project_id": project_id,
            "consolidated_path": str(consolidated_path),
        }

    def _load_project_for_duplicates(self, project_id: str) -> tuple[Any, Any]:
        """Load and validate project data for duplicate resolution."""
        if not project_id:
            return {"error": "Project ID is required."}, None
        current_project = self.papervisor.get_project(project_id)
        if not current_project:
            return {"error": f"Project '{project_id}' not found"}, None
        consolidated_path = (
            self._project_dir(current_project) / "pdfs" / CONSOLIDATED_FILENAME
        )
        if not consolidated_path.exists():
            return {"error": "No consolidated papers file found."}, None
        df = pd.read_csv(consolidated_path)
        return df, consolidated_path

    def _initialize_duplicate_columns(self, df: Any) -> Any:
        """Initialize required columns for duplicate processing."""
        # Add columns if missing
        if "merged_source_queries" not in df.columns:
            source = df["source_queries"] if "source_queries" in df.columns else ""
            df["merged_source_queries"] = pd.Series(source, index=df.index).astype(str)

        # Drop and recreate deduplication columns for clean state
        for col in [
            "is_duplicate",
            "reference_paper_id",
            "reference_paper",
            "is_reference",
            "will_progress",
        ]:
            if col in df.columns:
                df = df.drop(columns=[col])
        df["is_duplicate"] = False
        df["reference_paper_id"] = ""
        df["reference_paper"] = ""
        df["is_reference"] = False
        df["will_progress"] = False
        return df

    def _parse_form_data(
        self, form_data: Mapping[str, Any]
    ) -> tuple[dict[str, str], dict[str, list[str]], dict[str, str]]:
        """Parse form data to extract group and reference mappings.

        ``group_<id>`` fields are repeated (one per member), so all their
        values are kept; ``reference_<id>`` is a single radio value. A group
        without a valid reference falls back to its first member so that the
        group is never dropped entirely.
        """
        fields = _form_lists(form_data)
        paper_to_group: dict[str, str] = {}
        group_to_papers: dict[str, list[str]] = {}
        ref_paper_map: dict[str, str] = {}

        for key, values in fields.items():
            if key.startswith("group_"):
                group_id = key.split("_", 1)[1]
                members = list(dict.fromkeys(normalise_paper_id(v) for v in values))
                if not members:
                    continue
                group_to_papers[group_id] = members
                for pid in members:
                    paper_to_group[pid] = group_id

        for group_id, members in group_to_papers.items():
            chosen = fields.get(f"reference_{group_id}", [])
            reference = normalise_paper_id(chosen[0]) if chosen else ""
            ref_paper_map[group_id] = reference if reference in members else members[0]

        return paper_to_group, group_to_papers, ref_paper_map

    def _apply_duplicate_grouping(
        self,
        df: Any,
        paper_to_group: dict[str, str],
        group_to_papers: dict[str, list[str]],
    ) -> Any:
        """Apply duplicate group logic to dataframe."""

        def group_of(pid: str) -> str:
            group_id = paper_to_group.get(pid, "")
            return str(group_to_papers.get(group_id, []))

        df["duplicate_group"] = df["paper_id"].astype(str).map(group_of)

        # Set is_duplicate based on group size
        df["is_duplicate"] = df["duplicate_group"].apply(
            lambda x: len(ast.literal_eval(x)) > 1
        )
        return df

    def _set_reference_relationships(
        self, df: Any, paper_to_group: dict[str, str], ref_paper_map: dict[str, str]
    ) -> Any:
        """Set reference paper relationships."""
        # Set reference_paper_id for group members
        df["reference_paper_id"] = (
            df["paper_id"]
            .astype(str)
            .map(lambda pid: ref_paper_map.get(paper_to_group.get(pid, ""), ""))
        )

        # Set is_reference and will_progress
        df["is_reference"] = (
            df["reference_paper_id"].astype(str) == df["paper_id"].astype(str)
        ) & (df["is_duplicate"])
        df["will_progress"] = df["is_reference"] | (~df["is_duplicate"])

        return df
