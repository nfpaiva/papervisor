"""Change a protocol file and write it back, keeping comments and key order (#61).

The loader reads a protocol with PyYAML, which drops comments. A protocol
is written by hand and commented, so a change made by papervisor (terms
added to a block, a new version) must leave the rest of the file as it was.
:class:`ProtocolFile` reads the file with ``ruamel.yaml``, which keeps
comments, key order, quotes and the file's list indentation, changes only
what it is asked to, and checks the result with the loader's own validation
before anything is written.
"""

import copy
import hashlib
import io
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from ..dedupe.corpus import atomic_write
from ..locking import file_lock
from .loader import parse_protocol
from .model import Protocol
from .roundtrip import merge, rename_key
from .validation import ProtocolError

_LIST_ITEM = re.compile(r"^( *)- ")
_KEY_LINE = re.compile(r"^( *)[^\s#-][^#]*:\s*(#.*)?$")
DEFAULT_INDENT = (4, 2)  # a list item is indented two spaces under its key


class ProtocolFileError(ValueError):
    """The protocol file cannot be changed as asked; the message says why."""


def sha256_text(text: str) -> str:
    """The SHA-256 of ``text`` as UTF-8, to tell whether a file changed."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ProtocolFile:
    """A protocol file open for changes.

    ``text`` is the file as read and ``sha256`` its hash; :meth:`render`
    gives the file with the changes made so far. :meth:`write` replaces the
    file only if it is still the one that was read and the result is a valid
    protocol.
    """

    def __init__(self, path: Path, text: str) -> None:
        """Parse ``text``, the content of ``path``."""
        self.path = Path(path)
        self.text = text
        self.sha256 = sha256_text(text)
        self._yaml = _round_trip(text)
        try:
            data = self._yaml.load(text)
        except YAMLError as exc:
            raise ProtocolFileError(f"{path}: not valid YAML: {exc}") from exc
        if not isinstance(data, CommentedMap):
            raise ProtocolFileError(f"{path}: the file must be a mapping")
        if "search_queries" in data:
            raise ProtocolFileError(
                f"{path}: a legacy search_queries.yaml cannot be changed here; "
                "write it as a protocol.yaml first"
            )
        self._data = data

    @classmethod
    def read(cls, path: Path) -> "ProtocolFile":
        """Open the protocol file at ``path``."""
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            raise ProtocolFileError(f"cannot read {path}: {exc}") from exc
        return cls(Path(path), text)

    @property
    def version(self) -> str:
        """The protocol's version, as text."""
        return str(self._data.get("version", "")).strip()

    def blocks(self) -> Dict[str, List[str]]:
        """Each block's terms, as the file has them now."""
        blocks = self._data.get("blocks")
        if not isinstance(blocks, CommentedMap):
            return {}
        return {
            str(name): [str(term) for term in terms]
            for name, terms in blocks.items()
            if isinstance(terms, CommentedSeq)
        }

    def set_version(self, version: str) -> None:
        """Set the version, written in double quotes so 1.10 stays 1.10."""
        version = str(version).strip()
        if not version:
            raise ProtocolFileError("the version must not be empty")
        self._data["version"] = DoubleQuotedScalarString(version)

    def set_block(self, name: str, terms: Sequence[str]) -> None:
        """Make block ``name`` hold exactly ``terms``.

        Terms the block already has stay where they are, with their
        comments; the others are removed, and new ones are added at the
        end, in the order given.
        """
        blocks = self._data.get("blocks")
        if not isinstance(blocks, CommentedMap) or name not in blocks:
            raise ProtocolFileError(f"{self.path}: no block named {name!r}")
        block = blocks[name]
        if not isinstance(block, CommentedSeq):
            raise ProtocolFileError(f"{self.path}: block {name!r} is not a list")
        # As the loader reads them: a term written with spaces around it is
        # the same term, and stays where it is.
        wanted = [str(term).strip() for term in terms]
        trailing = _detach_trailing(block)
        for index in reversed(range(len(block))):
            if str(block[index]).strip() not in wanted:
                del block[index]
        kept = {str(term).strip() for term in block}
        for term in wanted:
            if term not in kept:
                block.append(term)
                kept.add(term)
        _attach_trailing(block, trailing)

    def data(self) -> Dict[str, Any]:
        """The file's content as plain data, with the changes made so far."""
        loaded = yaml.safe_load(self.render())
        return loaded if isinstance(loaded, dict) else {}

    def apply(self, changes: Mapping[str, Any]) -> None:
        """Set the top-level keys given; a None value removes its key.

        Keys not given stay as they are. Under a key, what already has the
        value wanted is left untouched, with its comments and quotes.
        """
        wanted = {**{key: self._data[key] for key in self._data}, **changes}
        if "version" in changes and changes["version"] is not None:
            wanted["version"] = self._data.get("version")
        merge(self._data, wanted)
        if changes.get("version") is not None:
            if str(changes["version"]).strip() != self.version:
                self.set_version(str(changes["version"]))

    def rename_block(self, old: str, new: str) -> None:
        """Rename a block where it is, and in every query that uses it."""
        blocks = self._data.get("blocks")
        if not isinstance(blocks, CommentedMap) or old not in blocks:
            raise ProtocolFileError(f"{self.path}: no block named {old!r}")
        if new in blocks:
            raise ProtocolFileError(f"{self.path}: there is a block {new!r} already")
        rename_key(blocks, old, new)
        queries = self._data.get("queries")
        for query in queries.values() if isinstance(queries, CommentedMap) else []:
            used = query.get("blocks") if isinstance(query, CommentedMap) else None
            if isinstance(used, list) and old in used:
                used[used.index(old)] = new

    def render(self) -> str:
        """The file's text with the changes made so far."""
        buffer = io.StringIO()
        self._yaml.dump(self._data, buffer)
        return buffer.getvalue()

    def check(self) -> Protocol:
        """Validate the file as it would be written; return the protocol.

        Raises:
            ProtocolError: listing every problem, as ``protocol validate``.
        """
        try:
            data = yaml.safe_load(self.render())
        except yaml.YAMLError as exc:
            raise ProtocolError(str(self.path), [f"not valid YAML: {exc}"]) from exc
        return parse_protocol(data, origin=str(self.path))

    def write(self) -> str:
        """Replace the file with the changed text; return that text.

        Raises:
            ProtocolFileError: if the file changed on disk since it was read,
                or cannot be written.
            ProtocolError: if the result is not a valid protocol.
        """
        self.check()
        text = self.render()
        try:
            # Locked from the check to the replacement: of two writers that
            # read the same file, the second finds it changed and is refused.
            with file_lock(self.path):
                on_disk = self.path.read_text(encoding="utf-8")
                if sha256_text(on_disk) != self.sha256:
                    raise ProtocolFileError(
                        f"{self.path} changed on disk since it was read; "
                        "nothing was written"
                    )
                with atomic_write(self.path) as handle:
                    handle.write(text)
        except OSError as exc:
            raise ProtocolFileError(f"cannot write {self.path}: {exc}") from exc
        return text


def _round_trip(text: str) -> YAML:
    """A YAML reader and writer that keeps ``text``'s layout."""
    round_trip = YAML()
    round_trip.preserve_quotes = True
    round_trip.width = 4096  # never wrap a long line
    sequence, offset = _list_indent(text)
    round_trip.indent(mapping=2, sequence=sequence, offset=offset)
    return round_trip


def _list_indent(text: str) -> Tuple[int, int]:
    """How the file indents a list under its key, as ruamel counts it.

    ``(4, 2)`` for items two spaces in from their key, ``(2, 0)`` for items
    level with it. Read from the first list that follows a key.
    """
    key_indent: Optional[int] = None
    for line in text.splitlines():
        item = _LIST_ITEM.match(line)
        if item and key_indent is not None and len(item.group(1)) >= key_indent:
            offset = len(item.group(1)) - key_indent
            return offset + 2, offset
        key = _KEY_LINE.match(line)
        if key:
            key_indent = len(key.group(1))
        elif line.strip() and not line.lstrip().startswith("#"):
            key_indent = None
    return DEFAULT_INDENT


def _detach_trailing(block: CommentedSeq) -> Optional[Tuple[str, Any]]:
    """Take what follows the last item's own line: blank lines and comments.

    ruamel keeps the lines between a list and the next key (often the
    comment introducing that key) on the list's last item. Left there, a
    term added after it would land below that comment, and removing the
    item would delete it. Returns the text and the token it came from.
    """
    last = len(block) - 1
    token = (block.ca.items.get(last) or [None])[0] if last >= 0 else None
    if token is None:
        return None
    own_line, newline, rest = token.value.partition("\n")
    if not rest:
        return None
    if own_line:
        token.value = own_line + newline
    else:
        del block.ca.items[last]
    return rest, token


def _attach_trailing(block: CommentedSeq, trailing: Optional[Tuple[str, Any]]) -> None:
    """Put the detached lines back after the item that is now last."""
    if trailing is None or not len(block):
        return
    rest, template = trailing
    last = len(block) - 1
    own = (block.ca.items.get(last) or [None])[0]
    if own is not None:
        own.value = own.value.rstrip("\n") + "\n" + rest
        return
    token = copy.copy(template)
    token.value = "\n" + rest
    block.ca.items[last] = [token, None, None, None]
