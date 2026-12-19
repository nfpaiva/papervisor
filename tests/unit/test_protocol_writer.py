"""Writing a protocol back with its comments and key order (#61)."""

import shutil
from pathlib import Path

import pytest

from papervisor.protocol import ProtocolError, load_protocol
from papervisor.protocol.writer import ProtocolFile, ProtocolFileError

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "protocol.example.yaml"


def example(tmp_path: Path) -> Path:
    """A copy of the example protocol to change."""
    return Path(shutil.copy(EXAMPLE, tmp_path / "protocol.yaml"))


def changed_lines(before: str, after: str) -> "tuple[list[str], list[str]]":
    """The lines only in ``before`` and the lines only in ``after``."""
    old, new = before.splitlines(), after.splitlines()
    return [x for x in old if x not in new], [x for x in new if x not in old]


def test_an_unchanged_file_is_written_back_byte_for_byte(tmp_path: Path) -> None:
    """Reading and rendering the example changes nothing."""
    document = ProtocolFile.read(example(tmp_path))
    assert document.render() == document.text
    assert document.version == "1.0"
    assert document.blocks()["setting"] == [
        "call center",
        "contact center",
        "customer service center",
    ]


def test_only_the_changed_lines_differ_and_comments_stay(tmp_path: Path) -> None:
    """Adding and removing terms and setting the version touch those lines only."""
    path = example(tmp_path)
    document = ProtocolFile.read(path)
    document.set_block("setting", ["contact center", "call center", "help desk"])
    document.set_block(
        "decisions", ["real-time decision", "routing", "scheduling", "dispatch: live"]
    )
    document.set_version("1.1")
    written = document.write()
    assert path.read_text("utf-8") == written
    removed, added = changed_lines(document.text, written)
    assert removed == [
        'version: "1.0"                 # bump when the search strategy changes',
        "    - customer service center",
        "    - workforce management",
    ]
    assert added == [
        'version: "1.1"                 # bump when the search strategy changes',
        "    - help desk",
        "    - 'dispatch: live'",
    ]
    protocol = load_protocol(path)
    assert protocol.version == "1.1"
    assert protocol.blocks["setting"] == ("call center", "contact center", "help desk")
    assert list(protocol.blocks) == ["setting", "ai_methods", "decisions"]


def test_a_term_added_to_the_last_block_stays_above_the_next_comment(
    tmp_path: Path,
) -> None:
    """The comment introducing the next key is not pushed into the list."""
    document = ProtocolFile.read(example(tmp_path))
    document.set_block("decisions", [*document.blocks()["decisions"], "dispatching"])
    lines = document.render().splitlines()
    at = lines.index("    - dispatching")
    assert lines[at - 1] == "    - scheduling"
    assert lines[at + 1 : at + 4] == [
        "",
        "# Each query ANDs its blocks together. rq tags link it to research questions.",
        "queries:",
    ]


def test_removing_the_last_term_keeps_the_comment_after_it(tmp_path: Path) -> None:
    """The lines after a removed last item move to the new last item."""
    document = ProtocolFile.read(example(tmp_path))
    document.set_block("decisions", document.blocks()["decisions"][:-1])
    text = document.render()
    assert "    - scheduling" not in text
    assert (
        "    - workforce management\n\n# Each query ANDs its blocks together." in text
    )


OTHER_LAYOUT = """\
id: demo
version: 1.0   # a number, not text
sources: [openalex]
blocks:
  a: [one, two]  # on one line
  b:
  - three   # kept
  - four

# about the queries
queries:
  q1: {blocks: [a, b]}
"""


def test_other_layouts_are_kept(tmp_path: Path) -> None:
    """Lists level with their key, lists on one line and plain versions work."""
    path = tmp_path / "protocol.yaml"
    path.write_text(OTHER_LAYOUT, "utf-8")
    document = ProtocolFile.read(path)
    assert document.render() == OTHER_LAYOUT
    document.set_block("a", ["one", "two", "2 new"])
    document.set_block("b", ["three", "five"])
    document.set_version("1.10")
    text = document.write()
    assert "  a: [one, two, 2 new] # on one line\n" in text
    assert "  b:\n  - three   # kept\n  - five\n\n# about the queries\n" in text
    assert load_protocol(path).version == "1.10"


def test_a_term_written_with_spaces_around_it_stays_in_place(tmp_path: Path) -> None:
    """The loader strips terms; the same term is not removed and added again."""
    path = tmp_path / "protocol.yaml"
    text = OTHER_LAYOUT.replace("  - three   # kept", '  - " three "   # kept')
    path.write_text(text, "utf-8")
    document = ProtocolFile.read(path)
    document.set_block("b", [*load_protocol(path).blocks["b"], "five"])
    assert '  b:\n  - " three "   # kept\n  - four\n  - five\n' in document.render()


def test_two_writers_of_the_same_file_do_not_overwrite_each_other(
    tmp_path: Path,
) -> None:
    """Both read the file; the first writes, the second is refused."""
    path = example(tmp_path)
    first, second = ProtocolFile.read(path), ProtocolFile.read(path)
    first.set_version("1.1")
    second.set_version("7.0")
    first.write()
    with pytest.raises(ProtocolFileError, match="changed on disk"):
        second.write()
    assert load_protocol(path).version == "1.1"


def test_a_lock_waits_for_the_file_that_replaced_the_one_it_waited_on(
    tmp_path: Path,
) -> None:
    """A writer waiting while the file is replaced then locks the new file."""
    import threading

    from papervisor.locking import file_lock

    path = tmp_path / "file.txt"
    path.write_text("one", "utf-8")
    seen = []

    def second() -> None:
        with file_lock(path):
            seen.append(path.read_text("utf-8"))

    with file_lock(path):
        waiter = threading.Thread(target=second)
        waiter.start()
        waiter.join(timeout=0.2)
        assert waiter.is_alive() and not seen  # it waits
        replacement = tmp_path / "file.tmp"
        replacement.write_text("two", "utf-8")
        replacement.replace(path)
    waiter.join(timeout=5)
    assert seen == ["two"]
    with file_lock(tmp_path / "missing.txt"):  # nothing to lock
        pass


def test_an_invalid_result_is_not_written(tmp_path: Path) -> None:
    """The loader's validation runs before the file is replaced."""
    path = example(tmp_path)
    document = ProtocolFile.read(path)
    document.set_block("setting", ['a "quoted" term'])
    with pytest.raises(ProtocolError, match="must not contain quotes"):
        document.write()
    assert path.read_text("utf-8") == document.text


def test_a_file_changed_on_disk_is_not_overwritten(tmp_path: Path) -> None:
    """Someone edited the file after it was read: the write is refused."""
    path = example(tmp_path)
    document = ProtocolFile.read(path)
    document.set_version("1.1")
    path.write_text(document.text + "# edited meanwhile\n", "utf-8")
    with pytest.raises(ProtocolFileError, match="changed on disk"):
        document.write()
    assert path.read_text("utf-8").endswith("# edited meanwhile\n")


def test_what_cannot_be_changed_is_refused(tmp_path: Path) -> None:
    """Unknown blocks, empty versions, legacy files and broken YAML are errors."""
    document = ProtocolFile.read(example(tmp_path))
    with pytest.raises(ProtocolFileError, match="no block named 'nope'"):
        document.set_block("nope", ["x"])
    with pytest.raises(ProtocolFileError, match="must not be empty"):
        document.set_version(" ")
    legacy = tmp_path / "search_queries.yaml"
    legacy.write_text("search_queries:\n  - query: x\n", "utf-8")
    with pytest.raises(ProtocolFileError, match="legacy"):
        ProtocolFile.read(legacy)
    broken = tmp_path / "broken.yaml"
    broken.write_text("id: [unclosed\n", "utf-8")
    with pytest.raises(ProtocolFileError, match="not valid YAML"):
        ProtocolFile.read(broken)
    with pytest.raises(ProtocolFileError, match="cannot read"):
        ProtocolFile.read(tmp_path / "missing.yaml")
