"""Error type and shared helpers for protocol validation."""

import re

SLUG_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
SLUG_HINT = (
    "must start with a letter or digit and use only letters, digits, '_', '.', '-'"
)


class ProtocolError(ValueError):
    """A protocol file could not be read or is invalid.

    ``errors`` lists every problem found, each prefixed with where it is
    (e.g. ``queries.q1.blocks[0]``), so all of them can be fixed in one pass.
    """

    def __init__(self, origin: str, errors: list[str]):
        """Build the error for the file ``origin`` from a list of problems."""
        self.origin = origin
        self.errors = list(errors)
        details = "\n".join(f"  - {error}" for error in self.errors)
        super().__init__(f"Invalid protocol {origin}:\n{details}")


class ErrorCollector:
    """Accumulates validation problems instead of stopping at the first one."""

    def __init__(self) -> None:
        """Start with no problems."""
        self.items: list[str] = []

    def add(self, where: str, message: str) -> None:
        """Record a problem found at ``where``."""
        self.items.append(f"{where}: {message}")

    def raise_if_any(self, origin: str) -> None:
        """Raise a ProtocolError listing every recorded problem, if any."""
        if self.items:
            raise ProtocolError(origin, self.items)
