"""The protocol page of the web UI (#63).

- ``GET /protocol``: the protocol as a form: research questions, criteria,
  filters, blocks, queries, seeds;
- ``POST /protocol/preview``: what the edited form would change in the
  file, in words and line by line; nothing is written. An invalid edit
  comes back with the validator's problems next to what they concern;
- ``POST /protocol/save``: write the change shown; a change to the search
  takes a new version and a reason, which go to the change log;
- ``POST /protocol/queries``: the exact query each source would receive for
  the form as edited, which the page fetches while you type;
- ``POST /protocol/count``: count a block's terms on OpenAlex, on demand.

The page plans and writes with :func:`papervisor.protocol.edit.plan_edit`
and ``apply_edit``, as ``papervisor protocol edit`` does, and counts with
the function behind ``papervisor protocol count-terms``.
"""

import difflib
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from flask import Flask, flash, redirect, render_template, request, url_for

from ..corpus.screening import current_decisions
from ..protocol.changelog import read_changes
from ..protocol.edit import EditError, EditPlan, FileChanged, apply_edit, plan_edit
from ..protocol.model import SUPPORTED_SOURCES, Protocol
from ..protocol.queries import SourceQuery, build_source_queries
from ..protocol.validation import ProtocolError
from ..protocol.writer import ProtocolFile, ProtocolFileError
from ..searchreview.counts import (
    BlockTermCount,
    CountFn,
    count_block_terms,
    openalex_count,
)
from .forms import TOKEN, require_token
from .protocol_form import FormState, duplicates, from_data, from_form, to_changes
from .store import ReviewStore

# Where a validator's problem is shown: by the first part of its location.
SECTIONS = {
    "title": "title",
    "research_questions": "questions",
    "criteria": "criteria",
    "sources": "filters",
    "year_from": "filters",
    "year_to": "filters",
    "language": "filters",
    "max_results_per_query": "filters",
    "max_results_per_source": "filters",
    "blocks": "blocks",
    "queries": "queries",
    "seeds": "seeds",
    "validation": "seeds",
}
KEPT_TEXTS = 16
NOT_POSTED_AGAIN = frozenset({TOKEN, "version", "reason"})
CountFactory = Callable[[], CountFn]


@dataclass
class _Memory:
    """What the page keeps between requests, in the server's memory.

    ``texts`` are the last protocol texts shown, by hash: when the file
    changes on disk under an edit, the page can show what changed.
    ``counts`` are the latest OpenAlex counts asked for, per block, of the
    file with hash ``counted_sha256``: a saved change makes them stale, and
    they are no longer shown.
    """

    texts: Dict[str, str] = field(default_factory=dict)
    counts: Dict[str, List[BlockTermCount]] = field(default_factory=dict)
    counted_sha256: str = ""

    def counts_for(self, sha256: str) -> Dict[str, List[BlockTermCount]]:
        """The counts made of the file with this hash; none of another."""
        return self.counts if sha256 == self.counted_sha256 else {}

    def keep_counts(self, sha256: str, block: str, rows: List[BlockTermCount]) -> None:
        """Keep a block's counts; those of an earlier file are dropped."""
        if sha256 != self.counted_sha256:
            self.counts, self.counted_sha256 = {}, sha256
        self.counts[block] = rows

    def remember(self, document: ProtocolFile) -> None:
        """Keep a text shown, and forget the oldest beyond a few."""
        self.texts[document.sha256] = document.text
        for sha256 in list(self.texts)[:-KEPT_TEXTS]:
            del self.texts[sha256]


def register_protocol_routes(
    app: Flask, store: ReviewStore, count_factory: Optional[CountFactory] = None
) -> None:
    """Add the protocol routes for ``store``'s review.

    ``count_factory`` gives the function that counts a query on OpenAlex
    (by default the one ``protocol review --count`` uses).
    """
    memory = _Memory()

    def show(
        state: FormState, problems: Optional[List[str]] = None, status: int = 200
    ) -> Any:
        """The page for ``state``, with the validator's problems placed."""
        changes, log_error = _log(store)
        return (
            render_template(
                "webui/protocol.html",
                state=state,
                placed=_place(problems or [], state),
                problems=problems,  # all of them, for the queries fragment
                supported=SUPPORTED_SOURCES,
                generated=_generated(store.protocol),
                counts=memory.counts_for(state.sha256),
                under=_under_criteria(store),
                changes=changes,
                log_error=log_error,
                protocol_path=store.protocol_path,
            ),
            status,
        )

    def planned() -> Tuple[FormState, EditPlan]:
        """The plan for the posted form.

        Raises:
            EditError: as :func:`plan_edit`; ``state`` is on the error.
        """
        state = from_form(request.form)
        twice = duplicates(state)
        if twice:
            raise _with_state(EditError("some names are given twice", twice), state)
        try:
            data = ProtocolFile.read(store.protocol_path).data()
            changes, renames = to_changes(state, data)
            return state, plan_edit(
                store.protocol_path, changes, renames, state.sha256 or None
            )
        except ProtocolFileError as exc:
            raise _with_state(EditError(str(exc)), state) from exc
        except EditError as exc:
            raise _with_state(exc, state) from exc

    def refused(error: EditError) -> Any:
        """The page for an edit that cannot be planned or written."""
        state: FormState = getattr(error, "state")
        if isinstance(error, FileChanged):
            return _conflict(error, state, store, memory), 409
        if error.problems:
            flash("The protocol would not be valid; nothing was written.", "error")
            return show(state, error.problems, 422)
        flash(str(error), "error")
        return show(state, status=422)

    @app.route("/protocol")
    def protocol_page() -> Any:
        """The protocol as a form."""
        try:
            document = ProtocolFile.read(store.protocol_path)
            store.reload_protocol()
        except (ProtocolFileError, ProtocolError) as exc:
            return render_template("webui/protocol_unreadable.html", error=str(exc))
        memory.remember(document)
        return show(from_data(document.data(), document.sha256))

    @app.route("/protocol/preview", methods=["POST"])
    def protocol_preview() -> Any:
        """What the edit would change; nothing is written."""
        require_token()
        try:
            _, plan = planned()
        except EditError as exc:
            return refused(exc)
        return _preview(plan)

    @app.route("/protocol/save", methods=["POST"])
    def protocol_save() -> Any:
        """Write the change that was previewed."""
        require_token()
        try:
            _, plan = planned()
        except EditError as exc:
            return refused(exc)
        try:
            edited = apply_edit(
                plan,
                store.out_dir,
                version=request.form.get("version"),
                reason=request.form.get("reason", ""),
                by="protocol page",
            )
        except FileChanged as exc:
            return refused(_with_state(exc, from_form(request.form)))
        except EditError as exc:
            flash(str(exc), "error")
            return _preview(plan), 422
        store.reload_protocol()
        flash(f"Wrote {edited.path.name} (version {edited.version}).", "info")
        if plan.search_changed:
            flash("The search changed: run the searches again.", "info")
        return redirect(url_for("protocol_page"))

    @app.route("/protocol/queries", methods=["POST"])
    def protocol_queries() -> Any:
        """The queries each source would receive for the form as edited."""
        require_token()
        try:
            _, plan = planned()
        except EditError as exc:
            if not exc.problems and not isinstance(exc, FileChanged):
                return render_template(  # nothing changed: the queries as saved
                    "webui/_queries.html", generated=_generated(store.protocol)
                )
            return render_template(
                "webui/_queries.html", problems=exc.problems or [str(exc)]
            )
        return render_template(
            "webui/_queries.html", generated=_generated(plan.after), edited=True
        )

    @app.route("/protocol/count", methods=["POST"])
    def protocol_count() -> Any:
        """Count the terms of one saved block on OpenAlex.

        The page's script asks for the counts alone and shows them in
        place, so an edit under way is kept; without the script the page
        is loaded again, as saved.
        """
        require_token()
        block = request.form.get("block", "")
        in_place = request.headers.get("X-Requested-With") == "fetch"
        error = ""
        try:
            document = ProtocolFile.read(store.protocol_path)
            store.reload_protocol()
            count = (count_factory or openalex_count)()
            rows = count_block_terms(store.protocol, block, count, os.environ)
            memory.keep_counts(document.sha256, block, rows)
        except ValueError as exc:
            error = str(exc)
        if in_place:
            return render_template(
                "webui/_counts.html", rows=memory.counts.get(block), error=error
            )
        if error:
            flash(error, "error")
        return redirect(url_for("protocol_page") + f"#block-{block}")


def _with_state(error: EditError, state: FormState) -> EditError:
    """Keep the posted form on an error, for the page that reports it."""
    setattr(error, "state", state)
    return error


def _preview(plan: EditPlan) -> Any:
    """The preview page of a plan, carrying the form to post it again."""
    posted = [
        (name, value)
        for name, value in request.form.items(multi=True)
        if name not in NOT_POSTED_AGAIN
    ]
    return render_template(
        "webui/protocol_preview.html",
        plan=plan,
        posted=posted,
        generated=_generated(plan.after),
        version=request.form.get("version") or plan.suggested_version,
        reason=request.form.get("reason", ""),
    )


def _conflict(
    error: FileChanged, state: FormState, store: ReviewStore, memory: _Memory
) -> Any:
    """The page for a file that changed on disk under the edit: both versions."""
    loaded = memory.texts.get(state.sha256)
    yours = None
    if loaded is not None:
        try:
            document = ProtocolFile(store.protocol_path, loaded)
            changes, renames = to_changes(state, document.data())
            for old, new in renames.items():
                document.rename_block(old, new)
            document.apply(changes)
            yours = _diff(
                loaded, document.render(), "as you opened it", "with your edit"
            )
        except (ProtocolFileError, ValueError):
            yours = None
    return render_template(
        "webui/protocol_conflict.html",
        message=str(error),
        on_disk=(
            _diff(loaded, error.text, "as you opened it", "as it is now")
            if loaded is not None
            else None
        ),
        now=error.text,
        yours=yours,
    )


def _diff(before: str, after: str, was: str, now: str) -> str:
    """A unified diff of two texts of the protocol file."""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), was, now
    )
    return "".join(lines)


def _generated(protocol: Protocol) -> List[Tuple[str, List[SourceQuery]]]:
    """Per query, the exact query each source receives."""
    grouped: Dict[str, List[SourceQuery]] = {}
    for query in build_source_queries(protocol):
        grouped.setdefault(query.query_id, []).append(query)
    return list(grouped.items())


def _place(problems: List[str], state: FormState) -> Dict[str, List[str]]:
    """Each problem under the section it concerns; block and query rows get theirs."""
    placed: Dict[str, List[str]] = {}
    rows: Mapping[str, Any] = {
        **{f"blocks.{row.name}": row for row in state.blocks if row.name},
        **{f"queries.{row.id}": row for row in state.queries if row.id},
    }
    for problem in problems:
        where = problem.split(":", 1)[0]
        row = next(
            (rows[key] for key in rows if where == key or where.startswith(key + ".")),
            None,
        )
        if row is not None:
            row.problems.append(problem)
            continue
        key = where.replace("[", ".").split(".", 1)[0]
        placed.setdefault(SECTIONS.get(key, "general"), []).append(problem)
    return placed


def _under_criteria(store: ReviewStore) -> Dict[str, Any]:
    """How many decisions and LLM answers were made under the criteria as saved."""
    criteria = store.protocol.criteria
    if not criteria or not store.has_corpus():
        return {
            "version": criteria.version if criteria else None,
            "decisions": 0,
            "llm": 0,
        }
    version = criteria.version
    decisions = llm = 0
    for record in store.records():
        decisions += sum(
            decision.get("criteria_version") == version
            for decision in current_decisions(record).values()
        )
        answers = record.get("llm_screen")
        llm += sum(
            isinstance(answer, dict) and answer.get("criteria_version") == version
            for answer in (answers.values() if isinstance(answers, dict) else [])
        )
    return {"version": version, "decisions": decisions, "llm": llm}


def _log(store: ReviewStore) -> Tuple[List[Any], str]:
    """The change log, newest first, and why it cannot be read if so."""
    try:
        return list(reversed(read_changes(store.out_dir))), ""
    except ValueError as exc:
        return [], str(exc)
