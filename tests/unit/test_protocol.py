"""Unit tests for review protocols: loading, validation and query generation."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from papervisor.cli import main
from papervisor.identifiers import normalize_doi
from papervisor.protocol import (
    ProtocolError,
    Seed,
    build_source_queries,
    load_protocol,
    parse_protocol,
    run_metadata,
)

REPO_ROOT = Path(__file__).parent.parent.parent
EXAMPLE = REPO_ROOT / "examples" / "protocol.example.yaml"
LEGACY = Path(__file__).parent.parent / "fixtures" / "legacy"
DEMO_LEGACY = LEGACY / "demo_contact_center_ai" / "search_queries.yaml"
TEST_LEGACY = LEGACY / "test_project" / "search_queries.yaml"


def minimal(**overrides: Any) -> dict[str, Any]:
    """Return a small valid protocol mapping, with keys overridden."""
    data: dict[str, Any] = {
        "id": "review",
        "version": "1.0",
        "sources": ["openalex", "semantic_scholar", "arxiv", "gscholar_pop"],
        "blocks": {
            "setting": ["call center", "contact center"],
            "method": ["optimization"],
        },
        "queries": {"q1": {"blocks": ["setting", "method"], "rq": ["RQ1"]}},
    }
    data.update(overrides)
    return data


def queries_by_source(data: dict[str, Any]) -> dict[str, Any]:
    """Build the source queries for ``data`` and index them by source."""
    return {q.source: q for q in build_source_queries(parse_protocol(data))}


def errors_of(data: dict[str, Any]) -> list[str]:
    """Return the validation errors ``data`` produces."""
    with pytest.raises(ProtocolError) as info:
        parse_protocol(data)
    return info.value.errors


# --- loading -----------------------------------------------------------------


def test_example_protocol_loads() -> None:
    """The shipped example is valid and uses every field."""
    protocol = load_protocol(EXAMPLE)
    assert protocol.id == "contact_center_ai"
    assert protocol.version == "1.0"
    assert protocol.sources == ("openalex", "semantic_scholar", "arxiv", "gscholar_pop")
    assert protocol.queries["q1"].pop_csv == "pop/q1.csv"
    assert (EXAMPLE.parent / "pop" / "q1.csv").is_file()
    assert (protocol.year_from, protocol.year_to, protocol.language) == (
        2015,
        2025,
        "en",
    )
    assert protocol.queries["q2"].rq == ("RQ1", "RQ2")
    assert protocol.max_results_for("q1") == 500
    assert protocol.max_results_for("q2") == 1000
    assert protocol.seeds[1] == Seed(doi="10.1145/2237827.2237832")
    assert protocol.seeds[2].year == 2022


def test_defaults() -> None:
    """Optional fields fall back to their defaults."""
    protocol = parse_protocol(minimal())
    assert protocol.max_results_per_query == 1000
    assert protocol.seeds == ()
    assert protocol.year_from is None and protocol.language is None
    assert protocol.format == "protocol"


def test_numeric_version_is_accepted_as_text() -> None:
    """``version: 2`` in YAML is kept as the string '2'."""
    assert parse_protocol(minimal(version=2)).version == "2"


def test_load_from_any_path(tmp_path: Path) -> None:
    """A protocol file can live anywhere."""
    path = tmp_path / "nested" / "my_protocol.yml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(minimal()), encoding="utf-8")
    assert load_protocol(str(path)).id == "review"


def test_missing_file_is_a_protocol_error(tmp_path: Path) -> None:
    """A missing file is reported as a ProtocolError, not an OSError."""
    with pytest.raises(ProtocolError, match="cannot read file"):
        load_protocol(tmp_path / "absent.yaml")


@pytest.mark.parametrize("text", ["id: [unclosed\n", "- just\n- a list\n", ""])
def test_unparseable_or_non_mapping_file(tmp_path: Path, text: str) -> None:
    """Broken YAML and non-mapping documents are rejected clearly."""
    path = tmp_path / "protocol.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ProtocolError):
        load_protocol(path)


# --- validation --------------------------------------------------------------


def test_all_errors_are_reported_together() -> None:
    """Every problem is listed at once, each with its location."""
    data = minimal(
        id="has space",
        sources=["openalex", "scopus", "openalex"],
        year_from=2025,
        year_to=2015,
        languag="en",
    )
    data["blocks"]["bad"] = ['"quoted"', 2020]
    data["blocks"]["empty"] = []
    data["queries"]["q2"] = {"blocks": ["setting", "nope"]}
    errors = errors_of(data)
    expected = [
        "protocol: unknown key 'languag'",
        "id: must start with a letter or digit",
        "sources[1]: unknown source 'scopus'",
        "sources[2]: 'openalex' is listed twice",
        "year_from: 2025 is after year_to 2015",
        "blocks.bad[0]: '\"quoted\"' must not contain quotes",
        "blocks.bad[1]: must be text (got 2020)",
        "blocks.empty: must be a non-empty list",
        "queries.q2.blocks[1]: unknown block 'nope'",
    ]
    for prefix in expected:
        assert any(e.startswith(prefix) for e in errors), (prefix, errors)


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"id": None}, "id: is required"),
        ({"version": None}, "version: is required"),
        ({"version": True}, "version: is required"),
        ({"sources": []}, "sources: must be a non-empty list"),
        ({"queries": {}}, "queries: must map each query id"),
        ({"year_from": 15}, "year_from: must be a year"),
        ({"year_to": True}, "year_to: must be a year"),
        ({"language": "English"}, "language: must be a two-letter"),
        ({"max_results_per_query": 0}, "max_results_per_query: must be a whole"),
        (
            {"max_results_per_source": {"scholar": 5}},
            "max_results_per_source.scholar: unknown source",
        ),
        (
            {"max_results_per_source": {"arxiv": 0}},
            "max_results_per_source.arxiv: must be a whole",
        ),
        (
            {"max_results_per_source": {"arxiv": None}},
            "max_results_per_source.arxiv: must be a whole",
        ),
        ({"max_results_per_source": 5}, "max_results_per_source: must map a source"),
        ({"seeds": "10.1/x"}, "seeds: must be a list"),
        ({"blocks": ["setting"]}, "blocks: must map each block name"),
    ],
)
def test_single_field_errors(overrides: dict[str, Any], message: str) -> None:
    """Each invalid field produces a clear message naming it."""
    errors = errors_of(minimal(**overrides))
    assert any(e.startswith(message) for e in errors), errors


@pytest.mark.parametrize(
    "spec, message",
    [
        ({}, "queries.q1: needs exactly one of 'blocks' or 'raw'"),
        (
            {"blocks": ["setting"], "raw": {"openalex": "x"}},
            "queries.q1: needs exactly one",
        ),
        ({"blocks": []}, "queries.q1.blocks: must be a non-empty list"),
        ({"blocks": ["setting"], "extra": 1}, "queries.q1: unknown key 'extra'"),
        ({"blocks": ["setting"], "max_results": -5}, "queries.q1.max_results"),
        ({"blocks": ["setting"], "rq": "RQ1"}, "queries.q1.rq: must be a list"),
        ("setting", "queries.q1: must be a mapping"),
    ],
)
def test_composition_errors(spec: Any, message: str) -> None:
    """Malformed query compositions are reported under their query id."""
    errors = errors_of(minimal(queries={"q1": spec}))
    assert any(e.startswith(message) for e in errors), errors


def test_raw_query_must_cover_exactly_the_listed_sources() -> None:
    """A raw query needs a string for each source, and only those."""
    spec = {"raw": {"openalex": "a", "scopus": "b", "arxiv": "  "}}
    errors = errors_of(
        minimal(sources=["openalex", "arxiv", "semantic_scholar"], queries={"q1": spec})
    )
    assert "queries.q1.raw.scopus: 'scopus' is not listed in 'sources'" in errors
    assert "queries.q1.raw.arxiv: must be a non-empty query string" in errors
    assert "queries.q1.raw: no query string for semantic_scholar" in errors


def test_seeds_accept_dois_titles_and_mappings() -> None:
    """Seeds may be DOIs (any common form), titles, or mappings."""
    seeds = parse_protocol(
        minimal(
            seeds=[
                "https://doi.org/10.1145/ABC.123",
                "doi:10.1007/xyz",
                "A paper title",
                {"title": "Another", "year": 2020},
                {"doi": "10.1000/ABCD"},
            ]
        )
    ).seeds
    assert seeds == (
        Seed(doi="10.1145/abc.123"),
        Seed(doi="10.1007/xyz"),
        Seed(title="A paper title"),
        Seed(title="Another", year=2020),
        Seed(doi="10.1000/abcd"),
    )


@pytest.mark.parametrize(
    "seed, message",
    [
        ({"doi": "nope"}, "seeds[0].doi: 'nope' is not a DOI"),
        ({"year": 2020}, "seeds[0]: needs a 'doi' or a 'title'"),
        ({"title": "x", "url": "y"}, "seeds[0]: unknown key 'url'"),
        (42, "seeds[0]: must be a DOI, a title"),
    ],
)
def test_seed_errors(seed: Any, message: str) -> None:
    """Invalid seeds are reported with their index."""
    errors = errors_of(minimal(seeds=[seed]))
    assert any(e.startswith(message) for e in errors), errors


def test_validation_papers_are_parsed_like_seeds() -> None:
    """``validation`` takes DOIs, titles and mappings, apart from ``seeds``."""
    protocol = parse_protocol(
        minimal(
            seeds=["10.1000/seed"],
            validation=[
                "https://doi.org/10.1145/ABC",
                "A known paper",
                {"title": "Another known paper", "year": 2019},
            ],
        )
    )
    assert protocol.seeds == (Seed(doi="10.1000/seed"),)
    assert protocol.validation == (
        Seed(doi="10.1145/abc"),
        Seed(title="A known paper"),
        Seed(title="Another known paper", year=2019),
    )
    assert parse_protocol(minimal()).validation == ()


@pytest.mark.parametrize(
    "value, message",
    [
        (["10.1000/ok", {"doi": "nope"}], "validation[1].doi: 'nope' is not a DOI"),
        ([{"title": "x", "url": "y"}], "validation[0]: unknown key 'url'"),
        ("10.1000/x", "validation: must be a list of DOIs or titles"),
    ],
)
def test_validation_errors(value: Any, message: str) -> None:
    """Invalid validation entries are reported under ``validation``."""
    errors = errors_of(minimal(validation=value))
    assert any(e.startswith(message) for e in errors), errors


def test_research_questions_are_parsed() -> None:
    """Research questions map a query's rq tag to the question's text."""
    protocol = parse_protocol(
        minimal(research_questions={"RQ1": "  How are  calls routed?  "})
    )
    assert protocol.research_questions == {"RQ1": "How are calls routed?"}
    assert parse_protocol(minimal()).research_questions == {}


@pytest.mark.parametrize(
    "value, message",
    [
        (["RQ1"], "research_questions: must map each tag to its text"),
        ({"RQ1": ""}, "research_questions.RQ1: must be the question's text"),
        (
            {"RQ2": "Another question"},
            "queries.q1.rq: 'RQ1' is not in research_questions",
        ),
    ],
)
def test_research_question_errors(value: Any, message: str) -> None:
    """Bad research questions, and rq tags they do not define, are reported."""
    errors = errors_of(minimal(research_questions=value))
    assert any(e.startswith(message) for e in errors), errors


CRITERIA = {
    "include": {"IC1": "  Uses AI   in a contact center  "},
    "exclude": {"EC1": "Not about contact centers", "EC2": "No evaluation"},
}


def test_criteria_are_parsed_with_a_version() -> None:
    """Criteria map codes to their text; the version follows the text."""
    criteria = parse_protocol(minimal(criteria=CRITERIA)).criteria
    assert criteria.include == {"IC1": "Uses AI in a contact center"}
    assert criteria.codes == ("IC1", "EC1", "EC2")
    assert criteria.version.startswith("c-") and len(criteria.version) == 10
    reordered = {
        "exclude": dict(reversed(CRITERIA["exclude"].items())),
        "include": CRITERIA["include"],
    }
    assert parse_protocol(minimal(criteria=reordered)).criteria.version == (
        criteria.version
    )
    reworded = {**CRITERIA, "exclude": {**CRITERIA["exclude"], "EC2": "No data"}}
    assert parse_protocol(minimal(criteria=reworded)).criteria.version != (
        criteria.version
    )
    assert not parse_protocol(minimal()).criteria


@pytest.mark.parametrize(
    "value, message",
    [
        (["EC1"], "criteria: must have 'include' and 'exclude'"),
        ({"include": {"IC1": "x"}}, "criteria.exclude: must list at least one"),
        ({"exclude": {"EC1": ""}}, "criteria.exclude.EC1: must be the criterion's"),
        ({"exclude": ["EC1"]}, "criteria.exclude: must map each code"),
        ({"exclude": {"E C1": "x"}}, "criteria.exclude.E C1: code must start"),
        ({"exclude": {"EC1": "x"}, "other": {}}, "criteria: unknown key 'other'"),
        (
            {"include": {"C1": "x"}, "exclude": {"C1": "y"}},
            "criteria.exclude.C1: repeats criteria.include.C1",
        ),
        (
            {"include": {"C1": "x"}, "exclude": {"c1": "y"}},
            "criteria.exclude.c1: repeats criteria.include.C1 (codes ignore case)",
        ),
        (
            {"exclude": {"EC1": "x", "ec1": "y"}},
            "criteria.exclude.ec1: repeats criteria.exclude.EC1",
        ),
    ],
)
def test_criteria_errors(value: Any, message: str) -> None:
    """Badly written criteria are reported."""
    errors = errors_of(minimal(criteria=value))
    assert any(e.startswith(message) for e in errors), errors


def test_validate_counts_the_criteria(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """protocol validate shows how many criteria there are, and their version."""
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(minimal(criteria=CRITERIA)), encoding="utf-8")
    assert run_cli(monkeypatch, "protocol", "validate", "--protocol", str(path)) == 0
    assert "criteria 1 include, 2 exclude (c-" in capsys.readouterr().out


def test_legacy_protocol_has_no_validation_papers() -> None:
    """A legacy search_queries.yaml has no validation list."""
    assert load_protocol(DEMO_LEGACY).validation == ()


@pytest.mark.parametrize(
    "value, expected",
    [
        ("10.1145/2237827.2237832", "10.1145/2237827.2237832"),
        ("  HTTPS://DOI.ORG/10.1007/ABC  ", "10.1007/abc"),
        ("http://dx.doi.org/10.1000/xyz", "10.1000/xyz"),
        ("doi: 10.1000/XYZ", "10.1000/xyz"),
        ("not a doi", None),
        ("10.12/too-short-prefix", None),
        ("", None),
    ],
)
def test_normalize_doi(value: str, expected: Any) -> None:
    """DOIs are lowercased and stripped of resolver prefixes."""
    assert normalize_doi(value) == expected


# --- query generation --------------------------------------------------------


def test_query_strings_per_source() -> None:
    """Blocks are OR-ed inside and AND-ed together in each source's syntax."""
    by_source = queries_by_source(minimal())
    assert by_source["openalex"].query == (
        '("call center" OR "contact center") AND optimization'
    )
    assert by_source["semantic_scholar"].query == (
        '("call center" | "contact center") + optimization'
    )
    assert by_source["arxiv"].query == (
        '(all:"call center" OR all:"contact center") AND all:optimization'
    )
    assert by_source["gscholar_pop"].query == (
        '("call center" OR "contact center") AND optimization'
    )
    assert by_source["openalex"].filters == {
        "filter": 'title_and_abstract.search:("call center" OR "contact center") '
        "AND optimization"
    }
    others = [q for s, q in by_source.items() if s != "openalex"]
    assert all(q.filters == {} for q in others)
    assert all(q.not_applied == () for q in by_source.values())


@pytest.mark.parametrize(
    "term, rendered",
    [
        ("real-time", '"real-time"'),
        ("C++", '"C++"'),
        ("AND", '"AND"'),
        ("routing", "routing"),
    ],
)
def test_terms_with_special_characters_are_quoted(term: str, rendered: str) -> None:
    """Hyphens, operators and operator words cannot leak into the syntax."""
    data = minimal(blocks={"b": [term]}, queries={"q1": {"blocks": ["b"]}})
    assert queries_by_source(data)["openalex"].query == rendered


def test_year_and_language_filters() -> None:
    """Years and language map to each source's own mechanism."""
    by_source = queries_by_source(minimal(year_from=2015, year_to=2024, language="EN"))
    assert (
        by_source["openalex"]
        .filters["filter"]
        .endswith(
            ",from_publication_date:2015-01-01,"
            "to_publication_date:2024-12-31,language:en"
        )
    )
    assert by_source["openalex"].not_applied == ()
    assert by_source["semantic_scholar"].filters == {"year": "2015-2024"}
    assert by_source["arxiv"].query.endswith(
        " AND submittedDate:[201501010000 TO 202412312359]"
    )
    assert by_source["arxiv"].query.startswith("((all:")
    assert by_source["gscholar_pop"].filters == {
        "year_from": "2015",
        "year_to": "2024",
    }
    for source in ("semantic_scholar", "arxiv", "gscholar_pop"):
        assert by_source[source].not_applied == ("language",)


def test_open_ended_year_ranges() -> None:
    """Only one end of the year range may be given."""
    by_source = queries_by_source(minimal(year_from=2018))
    assert by_source["semantic_scholar"].filters == {"year": "2018-"}
    assert (
        by_source["openalex"]
        .filters["filter"]
        .endswith(",from_publication_date:2018-01-01")
    )
    assert "[201801010000 TO 209912312359]" in by_source["arxiv"].query
    assert queries_by_source(minimal(year_to=2020))["semantic_scholar"].filters == {
        "year": "-2020"
    }


def test_raw_queries_are_passed_through() -> None:
    """Raw query strings reach each source unchanged."""
    raw = {"openalex": 'a AND "b c"', "arxiv": "ti:x"}
    data = minimal(sources=["openalex", "arxiv"], queries={"q9": {"raw": raw}})
    by_source = queries_by_source(data)
    assert by_source["openalex"].query == 'a AND "b c"'
    assert by_source["arxiv"].query == "ti:x"
    assert by_source["arxiv"].query_id == "q9"


def test_source_selection() -> None:
    """Queries can be built for a subset of sources, but not unknown ones."""
    protocol = parse_protocol(minimal())
    assert [q.source for q in build_source_queries(protocol, ["arxiv"])] == ["arxiv"]
    with pytest.raises(ValueError, match="not in protocol sources"):
        build_source_queries(parse_protocol(minimal(sources=["arxiv"])), ["openalex"])


def test_run_metadata_records_protocol_identity(tmp_path: Path) -> None:
    """run.json data ties a run to the exact protocol file and query strings."""
    path = tmp_path / "protocol.yaml"
    path.write_text(yaml.safe_dump(minimal(max_results_per_query=50)), "utf-8")
    metadata = run_metadata(load_protocol(path), path)
    assert metadata["protocol"] == {
        "id": "review",
        "version": "1.0",
        "format": "protocol",
        "path": str(path.resolve()),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    assert len(metadata["queries"]) == 4
    first = metadata["queries"][0]
    assert first["source"] == "openalex" and first["max_results"] == 50
    assert first["rq"] == ["RQ1"]
    json.dumps(metadata)


# --- legacy search_queries.yaml ----------------------------------------------


def test_legacy_search_queries_still_load() -> None:
    """A legacy file becomes raw Publish or Perish queries, strings unchanged."""
    original = yaml.safe_load(DEMO_LEGACY.read_text(encoding="utf-8"))
    protocol = load_protocol(DEMO_LEGACY)
    assert protocol.format == "legacy_search_queries"
    assert protocol.id == "demo_contact_center_ai"
    assert protocol.version == "legacy"
    assert protocol.sources == ("gscholar_pop",)
    assert protocol.language == "en"
    first = original["search_queries"][0]
    composition = protocol.queries[first["id"]]
    assert composition.raw == {"gscholar_pop": first["query"]}
    assert composition.title == first["topic"]
    assert protocol.max_results_for(first["id"]) == 18
    generated = build_source_queries(protocol)
    assert [q.query for q in generated] == [
        e["query"] for e in original["search_queries"]
    ]


def test_legacy_without_project_info_uses_directory_name() -> None:
    """Without project_info the protocol id comes from the folder name."""
    protocol = load_protocol(TEST_LEGACY)
    assert protocol.id == "test_project"
    assert list(protocol.queries) == ["test_query_1", "test_query_2"]


def test_legacy_errors(tmp_path: Path) -> None:
    """Broken legacy entries are reported like protocol errors."""
    path = tmp_path / "search_queries.yaml"
    entries = [{"id": "q1", "query": "a"}, {"id": "q1", "query": "b"}, {"id": "q2"}]
    path.write_text(yaml.safe_dump({"search_queries": entries}), "utf-8")
    with pytest.raises(ProtocolError) as info:
        load_protocol(path)
    assert "search_queries[1].id: duplicate query id 'q1'" in info.value.errors
    assert any(e.startswith("search_queries[2].query") for e in info.value.errors)


# --- CLI ---------------------------------------------------------------------


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run ``papervisor`` with ``argv`` and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def test_cli_validate(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    """``protocol validate`` summarises a valid file and exits 0."""
    code = run_cli(monkeypatch, "protocol", "validate", "--protocol", str(EXAMPLE))
    out = capsys.readouterr().out
    assert code == 0
    assert "OK: protocol 'contact_center_ai' version 1.0" in out
    assert "2 queries x 4 sources = 8 searches; 3 seeds; 2 research questions" in out
    assert "not applied by semantic_scholar, arxiv, gscholar_pop" in out


def test_cli_validate_counts_validation_papers(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """``protocol validate`` says how many validation papers there are."""
    path = tmp_path / "p.yaml"
    data = minimal(seeds=["10.1000/a"], validation=["10.1000/b", "A title"])
    path.write_text(yaml.safe_dump(data), "utf-8")
    code = run_cli(monkeypatch, "protocol", "validate", "--protocol", str(path))
    assert code == 0
    assert "1 seeds; 2 validation papers" in capsys.readouterr().out


def test_cli_validate_invalid(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """``protocol validate`` lists the problems on stderr and exits 1."""
    path = tmp_path / "p.yaml"
    path.write_text(yaml.safe_dump(minimal(sources=["scopus"])), "utf-8")
    code = run_cli(monkeypatch, "protocol", "validate", "--protocol", str(path))
    assert code == 1
    assert "sources[0]: unknown source 'scopus'" in capsys.readouterr().err


def test_cli_queries_text_and_json(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """``protocol queries`` prints the generated strings, as text or JSON."""
    args = ("protocol", "queries", "--protocol", str(EXAMPLE), "--source", "arxiv")
    assert run_cli(monkeypatch, *args) == 0
    out = capsys.readouterr().out
    assert out.startswith("q1 [RQ1] - Real-time decision systems\n  [arxiv]\n")
    assert "[openalex]" not in out

    assert run_cli(monkeypatch, *args, "--json") == 0
    metadata = json.loads(capsys.readouterr().out)
    assert metadata["protocol"]["id"] == "contact_center_ai"
    assert {q["source"] for q in metadata["queries"]} == {"arxiv"}


def test_cli_queries_unknown_source(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """Asking for a source the protocol does not search is an error."""
    path = tmp_path / "p.yaml"
    path.write_text(yaml.safe_dump(minimal(sources=["openalex"])), "utf-8")
    args = ("protocol", "queries", "--protocol", str(path), "--source", "arxiv")
    assert run_cli(monkeypatch, *args) == 1
    assert "not in protocol sources" in capsys.readouterr().err


# --- regressions from review on #37 -----------------------------------------


@pytest.mark.parametrize("value", ["review\n", "q1\n"])
def test_ids_with_trailing_newline_are_rejected(value: str) -> None:
    """``$`` would accept a trailing newline; ids end up in file paths."""
    errors = errors_of(minimal(id=value))
    assert any(e.startswith("id: must start with") for e in errors), errors
    errors = errors_of(minimal(queries={value: {"blocks": ["setting"]}}))
    assert any("must start with" in e for e in errors), errors


def test_language_with_trailing_newline_is_rejected() -> None:
    """A language code must be exactly two letters."""
    assert parse_protocol(minimal(language="en\n")).language == "en"
    errors = errors_of(minimal(language="eng"))
    assert any(e.startswith("language:") for e in errors), errors


@pytest.mark.parametrize("spec", [{"blocks": None}, {"raw": None}])
def test_null_blocks_or_raw_count_as_absent(spec: dict[str, Any]) -> None:
    """``blocks: null`` must not satisfy the blocks-or-raw requirement."""
    errors = errors_of(minimal(queries={"q1": spec}))
    assert "queries.q1: needs exactly one of 'blocks' or 'raw'" in errors


@pytest.mark.parametrize("term", ["model~2", "optimi?ation"])
def test_semantic_scholar_operators_are_quoted(term: str) -> None:
    """``~`` is a Semantic Scholar operator; a literal term must be quoted."""
    data = minimal(blocks={"b": [term]}, queries={"q1": {"blocks": ["b"]}})
    assert queries_by_source(data)["semantic_scholar"].query == f'"{term}"'


def test_legacy_folder_name_must_be_a_valid_id(tmp_path: Path) -> None:
    """Without project_info, an unusable folder name is an error, not an id."""
    folder = tmp_path / "My Review"
    folder.mkdir()
    path = folder / "search_queries.yaml"
    path.write_text(yaml.safe_dump({"search_queries": [{"id": "q1", "query": "x"}]}))
    with pytest.raises(ProtocolError) as info:
        load_protocol(path)
    assert any(
        e.startswith("project_info.project_id: is missing") for e in info.value.errors
    )


# --- additions for #32 --------------------------------------------------------


def test_commas_are_rejected_in_terms_and_raw_openalex_queries() -> None:
    """OpenAlex gets the query inside a comma-separated filter parameter."""
    data = minimal(
        blocks={"b": ["speech, automatic"]}, queries={"q1": {"blocks": ["b"]}}
    )
    assert any(e.startswith("blocks.b[0]:") for e in errors_of(data))
    raw = {"openalex": "a, b", "arxiv": "all:a"}
    errors = errors_of(
        minimal(sources=["openalex", "arxiv"], queries={"q1": {"raw": raw}})
    )
    assert any(
        e.startswith("queries.q1.raw.openalex: must not contain commas") for e in errors
    )


def test_pop_csv_is_kept_and_legacy_results_file_maps_to_it() -> None:
    """gscholar_pop queries point at their Publish or Perish export."""
    spec = {"blocks": ["setting"], "pop_csv": "exports/q1.csv"}
    protocol = parse_protocol(minimal(queries={"q1": spec}))
    assert protocol.queries["q1"].pop_csv == "exports/q1.csv"
    legacy = load_protocol(DEMO_LEGACY)
    assert legacy.queries["q1"].pop_csv == "results/q1.csv"


def test_a_source_cap_limits_that_source_only() -> None:
    """A source takes the lower of its cap and the query's own limit."""
    queries = {
        "q1": {"blocks": ["setting", "method"]},
        "q2": {"blocks": ["setting"], "max_results": 50},
    }
    data = minimal(
        queries=queries,
        max_results_per_query=400,
        max_results_per_source={"arxiv": 200},
    )
    protocol = parse_protocol(data)
    assert protocol.max_results_per_source == {"arxiv": 200}
    found = {
        (q.query_id, q.source): q.max_results for q in build_source_queries(protocol)
    }
    assert found[("q1", "arxiv")] == 200 and found[("q1", "openalex")] == 400
    assert found[("q2", "arxiv")] == 50 and found[("q2", "openalex")] == 50
    assert parse_protocol(minimal()).max_results_per_source == {}
