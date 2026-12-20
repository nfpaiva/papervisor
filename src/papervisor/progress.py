"""Progress events: what a long command is doing, as it does it (#65).

A runner that takes a ``progress`` callback calls it with a
:class:`ProgressEvent` at each step. The command line prints the event's
message to stderr (:func:`stderr_progress`), so results on stdout are
unchanged; the web UI reads the same events' ``kind`` and ``data``.
Messages never hold API keys or contact details.
"""

import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, TextIO

RUN_STARTED = "run_started"
QUERY_STARTED = "query_started"
QUERY_PAGE = "query_page"
QUERY_FINISHED = "query_finished"
RETRY = "retry"
REQUEST_SENT = "request_sent"
ANSWER_RECEIVED = "answer_received"
COUNT = "count"
LOOKUP = "lookup"
RUN_READ = "run_read"
STEP = "step"


@dataclass(frozen=True)
class ProgressEvent:
    """One step of a long command.

    ``kind`` names the step (the constants of this module), ``message`` is
    the line a person reads, and ``data`` holds the same facts for a
    program. A ``detail`` event is too frequent for a terminal (one per
    page of results): the command line leaves it out, a page can show it.
    """

    kind: str
    message: str
    data: Dict[str, Any] = field(default_factory=dict)
    detail: bool = False


ProgressFn = Callable[[ProgressEvent], None]


def emit(
    progress: Optional[ProgressFn],
    kind: str,
    message: str,
    detail: bool = False,
    **data: Any,
) -> None:
    """Send one event to ``progress``, if there is one."""
    if progress is not None:
        progress(ProgressEvent(kind=kind, message=message, data=data, detail=detail))


def stderr_progress(
    quiet: bool = False, stream: Optional[TextIO] = None
) -> Optional[ProgressFn]:
    """The command line's callback: one line per event on stderr.

    None when ``quiet``, so nothing is printed. ``stream`` (None: stderr as
    it is when the event arrives) is for tests.
    """
    if quiet:
        return None

    def show(event: ProgressEvent) -> None:
        """Print the event's line, unless it is a detail."""
        if not event.detail:
            print(event.message, file=stream or sys.stderr, flush=True)

    return show


def add_quiet_argument(parser: Any) -> None:
    """Add ``--quiet`` to a command that prints progress."""
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Do not print progress lines to stderr (results are unchanged)",
    )
