"""Editing a protocol file: the round trip, the plan, the change log (#63)."""

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict

import pytest
import yaml

from papervisor.cli import main
from papervisor.protocol import load_protocol
from papervisor.protocol.changelog import (
    CHANGES_FILE,
    append_change,
    new_change,
    read_changes,
)
from papervisor.protocol.edit import (
    EditError,
    FileChanged,
    apply_edit,
    next_version,
    plan_edit,
)
from papervisor.protocol.queries import SourceQuery
from papervisor.protocol.writer import ProtocolFile, ProtocolFileError
from papervisor.searchreview.counts import count_block_terms

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "protocol.example.yaml"
NOW = datetime(2026, 12, 20, 9, 30, tzinfo=timezone.utc)


def copy_of_example(tmp_path: Path) -> Path:
    """A copy of the example protocol to change."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copy(EXAMPLE, tmp_path / "protocol.yaml"))


def changed(change: Callable[[Dict[str, Any]], Dict[str, Any]]) -> ProtocolFile:
    """The example with ``change`` applied: it gets the data, returns the keys to set."""
    document = ProtocolFile.read(EXAMPLE)
    document.apply(change(document.data()))
    document.check()
    return document


def lines_added(document: ProtocolFile) -> list[str]:
    """The lines the change added to the file, stripped."""
    before = document.text.splitlines()
    return [
        line.strip() for line in document.render().splitlines() if line not in before
    ]


# --- the round trip -----------------------------------------------------------


def test_setting_every_key_to_what_it_is_changes_nothing() -> None:
    """The file's own values, applied, give the file back byte for byte."""
    document = changed(lambda data: data)
    assert document.render() == document.text


def test_a_new_entry_goes_above_the_comment_of_the_next_key() -> None:
    """A term, a block and a query are added where they belong."""

    def change(data: Dict[str, Any]) -> Dict[str, Any]:
        data["blocks"]["setting"].append("help desk")
        data["blocks"]["channel"] = ["chat", "voice"]
        data["queries"]["q3"] = {"title": "Third", "blocks": ["setting", "channel"]}
        return {"blocks": data["blocks"], "queries": data["queries"]}

    text = changed(change).render()
    assert "    - customer service center\n    - help desk\n  ai_methods:\n" in text
    assert (
        "    - scheduling\n  channel:\n    - chat\n    - voice\n\n# Each query ANDs"
        in text
    )
    assert (
        "    max_results: 1000          # overrides max_results_per_query for this query\n"
        "  q3:\n    title: Third\n    blocks: [setting, channel]\n\n# Hand-written queries"
    ) in text


def test_removing_an_entry_keeps_the_comment_that_follows_it() -> None:
    """The last query, the last block and a filter go; the next key's comment stays."""

    def change(data: Dict[str, Any]) -> Dict[str, Any]:
        del data["queries"]["q2"]
        del data["blocks"]["decisions"]
        data["queries"]["q1"]["blocks"] = ["setting", "ai_methods"]
        return {
            "queries": data["queries"],
            "blocks": data["blocks"],
            "max_results_per_query": None,
        }

    document = changed(change)
    text = document.render()
    assert "q2:" not in text and "decisions:" not in text
    assert "max_results_per_query" not in text
    for comment in (
        "# Blocks are named lists of synonyms.",
        "# Each query ANDs its blocks together.",
        "# Hand-written queries are kept as",
        "# Known publications to snowball from",
    ):
        assert comment in text
    assert "    blocks: [setting, ai_methods]\n" in text
    assert lines_added(document) == []  # lines only went away


def test_every_kind_of_field_can_be_set() -> None:
    """Scalars, mappings, lists on one line and lists of mappings."""

    def change(data: Dict[str, Any]) -> Dict[str, Any]:
        data["criteria"]["exclude"]["EC4"] = "Not in English"
        data["research_questions"]["RQ1"] = "Reworded?"
        data["seeds"][2]["year"] = 2023
        data["seeds"].append("10.1000/new.one")
        return {
            "title": "A new: title",
            "sources": ["openalex", "arxiv"],
            "year_to": 2026,
            "language": None,
            "criteria": data["criteria"],
            "research_questions": data["research_questions"],
            "seeds": data["seeds"],
            "validation": [{"title": "A known paper", "year": 2002}],
        }

    document = changed(change)
    protocol = document.check()
    assert protocol.title == "A new: title" and protocol.language is None
    assert protocol.sources == ("openalex", "arxiv") and protocol.year_to == 2026
    assert protocol.criteria.exclude["EC4"] == "Not in English"
    assert protocol.seeds[2].year == 2023 and len(protocol.seeds) == 4
    assert protocol.validation[0].title == "A known paper"
    text = document.render()
    assert "sources: [openalex, arxiv]" in text and "# gscholar_pop imports" in text
    assert (
        "year_from: 2015                # optional; either end may be left open" in text
    )
    assert "  RQ2: Which AI methods are used in contact centers, and for what?" in text
    assert "    year: 2023\n  - 10.1000/new.one\n" in text


def test_a_block_is_renamed_where_it_is_and_in_its_queries() -> None:
    """The block keeps its place, terms and users."""
    document = ProtocolFile.read(EXAMPLE)
    document.rename_block("setting", "place")
    protocol = document.check()
    assert list(protocol.blocks) == ["place", "ai_methods", "decisions"]
    assert protocol.queries["q1"].blocks == ("place", "ai_methods", "decisions")
    assert protocol.queries["q2"].blocks == ("place", "ai_methods")
    assert lines_added(document) == [
        "place:",
        "blocks: [place, ai_methods, decisions]",
        "blocks: [place, ai_methods]",
    ]
    with pytest.raises(ProtocolFileError, match="no block named"):
        document.rename_block("setting", "x")
    with pytest.raises(ProtocolFileError, match="already"):
        document.rename_block("place", "decisions")


def test_the_version_stays_quoted() -> None:
    """A version set through apply is written as text."""
    document = ProtocolFile.read(EXAMPLE)
    document.apply({"version": "1.10"})
    assert 'version: "1.10"' in document.render()


# --- the plan -----------------------------------------------------------------


def test_the_plan_says_what_changes_and_whether_the_search_does(tmp_path: Path) -> None:
    """A term changes the search; a title or a criterion does not."""
    path = copy_of_example(tmp_path)
    data = ProtocolFile.read(path).data()
    data["blocks"]["setting"].append("help desk")
    plan = plan_edit(path, {"blocks": data["blocks"], "year_to": 2026})
    assert plan.search_changed and not plan.criteria_changed
    assert plan.summary == ["year_to: 2025 → 2026", "block 'setting': added help desk"]
    assert (plan.from_version, plan.suggested_version) == ("1.0", "1.1")
    assert "+    - help desk" in plan.diff
    assert path.read_text("utf-8") == EXAMPLE.read_text("utf-8")  # nothing written
    data["criteria"]["include"]["IC1"] = "Reworded"
    del data["queries"]["q1"]["title"]
    plan = plan_edit(
        path, {"criteria": data["criteria"], "title": "T", "queries": data["queries"]}
    )
    assert not plan.search_changed and plan.criteria_changed
    assert plan.summary == [
        "query 'q1': changed title",
        "include criterion IC1 reworded",
        "title: 'T'",
    ]


def test_an_invalid_edit_lists_every_problem_with_its_place(tmp_path: Path) -> None:
    """As ``protocol validate``; the file is not touched."""
    path = copy_of_example(tmp_path)
    data = ProtocolFile.read(path).data()
    data["blocks"]["setting"] = []
    data["queries"]["q1"]["blocks"] = ["setting", "nowhere"]
    with pytest.raises(EditError) as info:
        plan_edit(
            path,
            {"blocks": data["blocks"], "queries": data["queries"], "year_from": "soon"},
        )
    problems = info.value.problems
    assert any(p.startswith("blocks.setting:") for p in problems)
    assert any(
        p.startswith("queries.q1.blocks[1]: unknown block 'nowhere'") for p in problems
    )
    assert any(p.startswith("year_from:") for p in problems)
    assert path.read_text("utf-8") == EXAMPLE.read_text("utf-8")


def test_what_cannot_be_planned(tmp_path: Path) -> None:
    """The id and version are not edited here; no change is an error."""
    path = copy_of_example(tmp_path)
    with pytest.raises(EditError, match="cannot edit id, version"):
        plan_edit(path, {"id": "other", "version": "9", "title": "T"})
    with pytest.raises(EditError, match="nothing to change"):
        plan_edit(path, {"year_to": 2025})
    with pytest.raises(EditError, match="cannot read"):
        plan_edit(tmp_path / "none.yaml", {"year_to": 2026})


def test_a_file_changed_since_it_was_read_is_refused(tmp_path: Path) -> None:
    """Before the plan (by its hash) and between the plan and the write."""
    path = copy_of_example(tmp_path)
    opened = ProtocolFile.read(path).sha256
    plan = plan_edit(path, {"year_to": 2026}, expected_sha256=opened)
    by_hand = path.read_text("utf-8").replace("year_from: 2015", "year_from: 2010")
    path.write_text(by_hand, "utf-8")
    with pytest.raises(FileChanged) as info:
        plan_edit(path, {"year_to": 2026}, expected_sha256=opened)
    assert info.value.text == by_hand
    with pytest.raises(FileChanged):
        apply_edit(plan, tmp_path, reason="wider")
    assert path.read_text("utf-8") == by_hand
    assert not (tmp_path / CHANGES_FILE).exists()


# --- writing, and the change log ----------------------------------------------


def test_a_change_to_the_search_takes_a_version_and_a_reason(tmp_path: Path) -> None:
    """Without a reason or a folder nothing is written; with them, the log too."""
    path = copy_of_example(tmp_path)
    plan = plan_edit(path, {"year_to": 2026})
    with pytest.raises(EditError, match="one-line reason"):
        apply_edit(plan, tmp_path)
    with pytest.raises(EditError, match="review folder"):
        apply_edit(plan, None, reason="wider")
    with pytest.raises(EditError, match=r"must differ from the current one \(1.0\)"):
        apply_edit(plan, tmp_path, version="1.0", reason="wider")
    assert path.read_text("utf-8") == EXAMPLE.read_text("utf-8")
    edited = apply_edit(plan, tmp_path / "out", reason="  one more\n year ", now=NOW)
    assert edited.version == "1.1" and edited.logged == tmp_path / "out" / CHANGES_FILE
    protocol = load_protocol(path)
    assert (protocol.version, protocol.year_to) == ("1.1", 2026)
    assert "# bump when the search strategy changes" in path.read_text("utf-8")
    (change,) = read_changes(tmp_path / "out")
    assert change.to_dict() == {
        "version": "1.1",
        "from_version": "1.0",
        "at": "2026-12-20T09:30:00+00:00",
        "by": "protocol edit",
        "reason": "one more year",
        "changes": ["year_to: 2025 → 2026"],
    }


def test_another_change_is_written_without_a_new_version(tmp_path: Path) -> None:
    """A title needs none; given one, it is logged like any other."""
    path = copy_of_example(tmp_path)
    edited = apply_edit(plan_edit(path, {"title": "Renamed"}), tmp_path)
    assert edited.version == "1.0" and edited.logged is None
    assert not (tmp_path / CHANGES_FILE).exists()
    plan = plan_edit(path, {"title": "Renamed again"})
    edited = apply_edit(
        plan, tmp_path, version="2.0", reason="new title", by="me", now=NOW
    )
    assert load_protocol(path).version == "2.0"
    assert [(c.version, c.by) for c in read_changes(tmp_path)] == [("2.0", "me")]


def test_the_change_log_grows_and_a_broken_one_is_reported(tmp_path: Path) -> None:
    """Entries are appended; a file that is not a list is an error."""
    assert read_changes(tmp_path) == []
    for version in ("1.1", "1.2"):
        append_change(
            tmp_path, new_change(version, "1.0", "why", ["what"], "test", NOW)
        )
    assert [c.version for c in read_changes(tmp_path)] == ["1.1", "1.2"]
    (tmp_path / CHANGES_FILE).write_text("not: a list\n", "utf-8")
    with pytest.raises(ValueError, match="must be a list of changes"):
        read_changes(tmp_path)
    with pytest.raises(ValueError):
        append_change(tmp_path, new_change("1.3", "1.2", "why", [], "test", NOW))


def test_next_version() -> None:
    """The last number goes up by one."""
    assert [next_version(v) for v in ("1.0", "0.9", "v2", "draft")] == [
        "1.1",
        "0.10",
        "v3",
        "draft.1",
    ]


# --- the commands -------------------------------------------------------------


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run papervisor with argv and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def test_cli_edit_previews_then_writes_with_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """``protocol edit`` shows the change; ``--yes`` writes it and logs it."""
    path = copy_of_example(tmp_path)
    changes = tmp_path / "changes.yaml"
    changes.write_text(
        yaml.safe_dump(
            {
                "rename_blocks": {"setting": "place"},
                "year_to": 2026,
                "blocks": {
                    "place": ["call center", "help desk"],
                    "ai_methods": ["machine learning"],
                    "decisions": ["routing"],
                },
            }
        ),
        "utf-8",
    )
    argv = ["protocol", "edit", "--protocol", str(path), "--changes", str(changes)]
    assert run_cli(monkeypatch, *argv) == 0
    out = capsys.readouterr().out
    assert "  - block 'setting' renamed to 'place'" in out
    assert "The search changes: version 1.0 -> 1.1" in out
    assert "+  place:" in out and "Nothing was written" in out
    assert path.read_text("utf-8") == EXAMPLE.read_text("utf-8")
    assert run_cli(monkeypatch, *argv, "--yes") == 1
    assert "one-line reason" in capsys.readouterr().err
    done = [*argv, "--yes", "--out", str(tmp_path / "out"), "--reason", "narrower"]
    assert run_cli(monkeypatch, *done) == 0
    out = capsys.readouterr().out
    assert "(version 1.1)" in out and "Added to the change log" in out
    assert "run 'papervisor search' again" in out
    assert list(load_protocol(path).blocks) == ["place", "ai_methods", "decisions"]
    assert run_cli(monkeypatch, "protocol", "validate", "--protocol", str(path)) == 0
    assert run_cli(monkeypatch, *done) == 1  # the block is renamed already
    assert "no block named 'setting'" in capsys.readouterr().err
    changes.write_text("- not a mapping\n", "utf-8")
    assert run_cli(monkeypatch, *argv) == 1


def fake_count(query: SourceQuery) -> int:
    """A count that depends on the query text only."""
    if "optimization" in query.query:
        raise ValueError("HTTP 503")
    return 1000 + len(query.query)


def test_each_term_of_a_block_is_counted_alone(tmp_path: Path) -> None:
    """One OpenAlex query per term, under the protocol's filters."""
    protocol = load_protocol(EXAMPLE)
    seen = []

    def count(query: SourceQuery) -> int:
        seen.append(query)
        return fake_count(query)

    rows = count_block_terms(protocol, "ai_methods", count, env={})
    assert [row.term for row in rows] == list(protocol.blocks["ai_methods"])
    assert rows[0].results == 1000 + len('"machine learning"') and not rows[0].error
    assert rows[3].results is None and rows[3].error == "ValueError: HTTP 503"
    assert [q.query for q in seen][:2] == [
        '"machine learning"',
        '"artificial intelligence"',
    ]
    assert {q.source for q in seen} == {"openalex"}
    assert "from_publication_date:2015-01-01" in seen[0].filters["filter"]
    with pytest.raises(ValueError, match="no block 'nope'"):
        count_block_terms(protocol, "nope", count, env={})


def test_cli_count_terms(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    """``protocol count-terms`` prints each term's count, per block."""
    monkeypatch.setattr(
        "papervisor.searchreview.commands.openalex_count", lambda: fake_count
    )
    argv = ["protocol", "count-terms", "--protocol", str(EXAMPLE)]
    assert run_cli(monkeypatch, *argv, "--block", "setting", "--quiet") == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines()[:2] == ["setting:", "  call center: 1,013"]
    assert captured.err == ""
    assert run_cli(monkeypatch, *argv) == 0
    captured = capsys.readouterr()
    assert "  optimization: failed: ValueError: HTTP 503" in captured.out
    assert "count 1: 'call center' alone ... 1013 results" in captured.err
    assert run_cli(monkeypatch, *argv, "--block", "nope") == 1


# --- after review -------------------------------------------------------------


@pytest.mark.parametrize("content", ["{}\n", "false\n", "0\n", "- changes: 42\n"])
def test_a_change_log_that_is_not_a_list_of_entries_is_refused(
    tmp_path: Path, content: str
) -> None:
    """Falsy YAML is not an empty log, and an entry's changes must be a list."""
    (tmp_path / CHANGES_FILE).write_text(content, "utf-8")
    with pytest.raises(ValueError, match="must be a list"):
        read_changes(tmp_path)
    (tmp_path / CHANGES_FILE).write_text("", "utf-8")
    assert read_changes(tmp_path) == []


def test_nothing_is_written_when_the_log_cannot_take_the_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken log refuses the edit first; a failed append puts the file back."""
    path = copy_of_example(tmp_path)
    (tmp_path / CHANGES_FILE).write_text("not: a list\n", "utf-8")
    with pytest.raises(EditError, match="change log cannot be read"):
        apply_edit(plan_edit(path, {"year_to": 2026}), tmp_path, reason="wider")
    assert path.read_text("utf-8") == EXAMPLE.read_text("utf-8")
    (tmp_path / CHANGES_FILE).unlink()

    def full_disk(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("papervisor.protocol.edit.append_change", full_disk)
    with pytest.raises(EditError, match="put back as it was"):
        apply_edit(plan_edit(path, {"year_to": 2026}), tmp_path, reason="wider")
    assert path.read_text("utf-8") == EXAMPLE.read_text("utf-8")


def test_research_question_tags_are_not_part_of_the_search(tmp_path: Path) -> None:
    """Retagging a query sends every source the same request: no new version."""
    path = copy_of_example(tmp_path)
    data = ProtocolFile.read(path).data()
    data["queries"]["q1"]["rq"] = ["RQ2"]
    plan = plan_edit(path, {"queries": data["queries"]})
    assert not plan.search_changed and plan.summary == ["query 'q1': changed rq"]
    data["queries"]["q1"]["max_results"] = 50
    assert plan_edit(path, {"queries": data["queries"]}).search_changed


def test_a_source_cap_is_set_and_is_a_change_of_the_search(tmp_path: Path) -> None:
    """A cap per source is written to the file, said in words, and versioned."""
    path = copy_of_example(tmp_path)
    plan = plan_edit(path, {"max_results_per_source": {"arxiv": 100}})
    assert plan.search_changed
    assert "max_results_per_source: not set → arxiv 100" in plan.summary
    apply_edit(plan, reason="Fewer from arXiv", out_dir=tmp_path, now=NOW)
    after = load_protocol(path)
    assert after.max_results_per_source == {"arxiv": 100}
    untouched = plan_edit(path, {"title": "Another title"})
    assert untouched.after.max_results_per_source == {"arxiv": 100}
