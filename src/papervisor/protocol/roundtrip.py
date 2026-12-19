"""Make a commented YAML tree equal plain data, changing only what differs (#63).

:func:`merge` takes a node read by ``ruamel.yaml`` (which carries the
file's comments, key order and quoting) and the plain value it should have.
What is already equal is left untouched, so its comments and quotes stay;
keys and items are removed or added where the two differ.

ruamel keeps the lines that follow a value (blank lines, and often the
comment introducing the *next* key) on the last scalar of that value. So
before an entry is appended or removed, those lines are detached, and put
back after whatever is last once the change is made: a new term lands
above the next key's comment, and removing a key does not remove it.
"""

import copy
from typing import Any, Dict, List, Optional, Tuple

from ruamel.yaml.comments import CommentedMap, CommentedSeq

# Lists written on one line, [a, b], when papervisor adds them.
FLOW_KEYS = frozenset({"sources", "rq", "blocks"})
_Slot = Tuple[Any, Any, int]
_Trailing = Tuple[str, Any]


def merge(node: Any, wanted: Any, key: Any = None) -> Any:
    """Return ``node`` changed to equal ``wanted``, or a new node if it cannot.

    ``key`` is the key ``node`` sits under, which decides how a new list is
    written. In a mapping of ``wanted``, a None value means "no such key".
    """
    if isinstance(node, CommentedMap) and isinstance(wanted, dict):
        _merge_map(node, wanted)
        return node
    if isinstance(node, CommentedSeq) and isinstance(wanted, list):
        _merge_seq(node, wanted, key)
        return node
    if _is_scalar(node) and _is_scalar(wanted) and _same(node, wanted):
        return node
    return fresh(wanted, key)


def fresh(value: Any, key: Any = None) -> Any:
    """Plain data as a new node, written the way protocol files are."""
    if isinstance(value, dict):
        node = CommentedMap()
        for name, item in value.items():
            if item is not None:
                node[name] = fresh(item, name)
        return node
    if isinstance(value, list):
        items = CommentedSeq(fresh(item) for item in value)
        if key in FLOW_KEYS and all(_is_scalar(item) for item in value):
            items.fa.set_flow_style()
        return items
    return value


def rename_key(node: CommentedMap, old: Any, new: Any) -> None:
    """Rename a key where it is, with its value and its comments."""
    position = list(node).index(old)
    comment = node.ca.items.pop(old, None)
    value = node.pop(old)
    node.insert(position, new, value)
    if comment is not None:
        node.ca.items[new] = comment


def delete_key(node: CommentedMap, key: Any) -> None:
    """Remove a key, leaving the lines after it to the key before it."""
    keys = list(node)
    position = keys.index(key)
    trailing = _detach(_slot_of(node, key))
    del node[key]
    node.ca.items.pop(key, None)
    if trailing is not None and position > 0:
        _attach(_slot_of(node, keys[position - 1]), trailing)


def _merge_map(node: CommentedMap, wanted: Dict[Any, Any]) -> None:
    """Make a mapping hold exactly the keys of ``wanted`` that are not None."""
    wanted = {name: value for name, value in wanted.items() if value is not None}
    for name in [name for name in node if name not in wanted]:
        delete_key(node, name)
    new = [name for name in wanted if name not in node]
    trailing = _detach(_last_slot(node)) if new else None
    for name, value in wanted.items():
        node[name] = (
            merge(node[name], value, name) if name in node else fresh(value, name)
        )
    if trailing is not None:
        _attach(_last_slot(node), trailing)


def _merge_seq(node: CommentedSeq, wanted: List[Any], key: Any) -> None:
    """Make a list hold exactly ``wanted``, in its order."""
    trailing = _detach(_last_slot(node))
    if all(_is_scalar(item) for item in [*node, *wanted]):
        _merge_scalars(node, wanted)
    else:
        for index, value in enumerate(wanted[: len(node)]):
            node[index] = merge(node[index], value)
        del node[len(wanted) :]
        node.extend(fresh(value) for value in wanted[len(node) :])
    if trailing is not None:
        _attach(_last_slot(node), trailing)


def _merge_scalars(node: CommentedSeq, wanted: List[Any]) -> None:
    """Keep the items wanted where they are, drop the others, add the new.

    If that does not give the order wanted (an item was moved), the list is
    filled again in that order.
    """
    for index in reversed(range(len(node))):
        if not any(_same(node[index], value) for value in wanted):
            del node[index]
    for value in wanted:
        if not any(_same(item, value) for item in node):
            node.append(value)
    if len(node) != len(wanted) or not all(map(_same, node, wanted)):
        del node[:]
        node.extend(wanted)


def _is_scalar(value: Any) -> bool:
    """Whether a value is neither a mapping nor a list."""
    return not isinstance(value, (dict, list))


def _same(node: Any, wanted: Any) -> bool:
    """Whether a scalar read from the file is the value wanted.

    Text is compared as the loader reads it (stripped); a number is never
    the same as its text, nor True the same as 1.
    """
    if isinstance(node, str) and isinstance(wanted, str):
        return node.strip() == wanted.strip()
    if isinstance(node, bool) or isinstance(wanted, bool):
        return isinstance(node, bool) and isinstance(wanted, bool) and node == wanted
    if isinstance(node, str) or isinstance(wanted, str):
        return False
    return bool(node == wanted)


def _block_style(value: Any) -> bool:
    """Whether a value is a non-empty mapping or list written over lines."""
    if not isinstance(value, (CommentedMap, CommentedSeq)) or not len(value):
        return False
    return not value.fa.flow_style()


def _slot_of(node: Any, key: Any) -> Optional[_Slot]:
    """Where the lines after entry ``key`` of ``node`` are kept."""
    value = node[key]
    if _block_style(value):
        return _last_slot(value)
    return (node, key, 2 if isinstance(node, CommentedMap) else 0)


def _last_slot(node: Any) -> Optional[_Slot]:
    """Where the lines after ``node``'s last line are kept."""
    if not _block_style(node):
        return None
    last = list(node)[-1] if isinstance(node, CommentedMap) else len(node) - 1
    return _slot_of(node, last)


def _detach(slot: Optional[_Slot]) -> Optional[_Trailing]:
    """Take what follows the slot's own line: blank lines and comments."""
    if slot is None:
        return None
    holder, key, index = slot
    tokens = holder.ca.items.get(key)
    token = tokens[index] if tokens else None
    if token is None:
        return None
    own_line, newline, rest = token.value.partition("\n")
    if not rest:
        return None
    if own_line:
        token.value = own_line + newline
    else:
        tokens[index] = None
        if not any(tokens):
            del holder.ca.items[key]
    return rest, token


def _attach(slot: Optional[_Slot], trailing: _Trailing) -> None:
    """Put detached lines back after the slot's own line."""
    if slot is None:
        return
    rest, template = trailing
    holder, key, index = slot
    tokens = holder.ca.items.setdefault(key, [None, None, None, None])
    if tokens[index] is not None:
        tokens[index].value = tokens[index].value.rstrip("\n") + "\n" + rest
        return
    token = copy.copy(template)
    token.value = "\n" + rest
    tokens[index] = token
