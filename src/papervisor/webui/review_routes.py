"""The search review pages of the web UI (#61).

- ``GET /reviews``: the search reviews in the review folder, newest first;
- ``GET /review?name=``: one review, a card per suggestion, to decide each
  term, with a note;
- ``POST /review/save``: write the decisions file; the protocol is untouched;
- ``GET /review/apply?name=``: the change the decisions make to the
  protocol (each block before and after, the new version), to look at;
- ``POST /review/apply``: write it, once confirmed.

Deciding and applying call the same functions as the decisions file and
``papervisor protocol review-apply`` (:mod:`papervisor.searchreview.apply`).
Nothing is searched here.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import Flask, abort, flash, redirect, render_template, request, url_for

from ..identifiers import normalize_title
from ..protocol.validation import ProtocolError
from ..searchreview.apply import (
    ApplyError,
    ApplyPlan,
    apply_plan,
    plan_apply,
    stale_reasons,
)
from ..searchreview.decisions import (
    ACCEPTED,
    PARTIAL,
    PENDING,
    REJECTED,
    DecisionsError,
    DecisionsFile,
    DecisionSummary,
    Entry,
    find_decisions,
    load_decisions,
    review_name,
    summary_of,
)
from ..searchreview.schema import ADD_TERMS, HEADINGS, Suggestion
from ..seedcheck.results import latest_results
from .forms import require_token
from .store import ReviewStore

DECISION_LABELS = {
    PENDING: "pending",
    ACCEPTED: "accepted",
    PARTIAL: "partly accepted",
    REJECTED: "rejected",
}


@dataclass
class Listed:
    """One review in the list: its decisions counted, or why it cannot be read."""

    name: str
    decisions: Optional[DecisionsFile] = None
    summary: Optional[DecisionSummary] = None
    error: str = ""


@dataclass
class TermRow:
    """One term of a suggestion: whether it is taken, and its counts."""

    term: str
    taken: bool
    in_block: bool
    counts: Dict[str, Dict[str, Any]] = field(default_factory=dict)


@dataclass
class Card:
    """One suggestion as the page shows it."""

    suggestion: Suggestion
    entry: Entry
    can_apply: bool
    heading: str
    terms: List[TermRow] = field(default_factory=list)
    count_notes: List[str] = field(default_factory=list)

    @property
    def choice(self) -> str:
        """Which of pending, accepted and rejected the form shows as chosen."""
        return ACCEPTED if self.entry.decision == PARTIAL else self.entry.decision

    @property
    def queries(self) -> List[str]:
        """The queries the terms were counted on, in the order counted."""
        found: Dict[str, None] = {}
        for row in self.terms:
            found.update(dict.fromkeys(row.counts))
        return list(found)


def register_review_routes(app: Flask, store: ReviewStore) -> None:
    """Add the search review routes for ``store``'s review."""

    def named(name: str) -> DecisionsFile:
        """The decisions of the review called ``name``, among those found."""
        for path in find_decisions(store.out_dir):
            if review_name(path) == name:
                try:
                    return load_decisions(path)
                except DecisionsError as exc:
                    abort(400, str(exc))
        abort(404, f"No search review {name!r} in {store.out_dir / 'reviews'}.")

    @app.route("/reviews")
    def reviews() -> Any:
        """The search reviews of this review folder, newest first."""
        _reload(store)
        return render_template(
            "webui/reviews.html",
            reviews=[_listed(path) for path in find_decisions(store.out_dir)],
            out_dir=store.out_dir,
            protocol_path=store.protocol_path,
            edited=_edited_searches(store),
        )

    @app.route("/review")
    def review() -> Any:
        """One review: a card per suggestion, to decide."""
        decisions = named(request.args.get("name", ""))
        _reload(store)
        return render_template(
            "webui/review.html",
            name=review_name(decisions.path),
            decisions=decisions,
            summary=summary_of(decisions),
            cards=_cards(decisions, store),
            stale=_stale(decisions, store),
            edited=_edited_searches(store),
            labels=DECISION_LABELS,
        )

    @app.route("/review/save", methods=["POST"])
    def review_save() -> Any:
        """Write the decisions; the protocol is not touched."""
        require_token()
        decisions = named(request.form.get("name", ""))
        name = review_name(decisions.path)
        try:
            for suggestion_id in decisions.entries:
                _decide_from_form(decisions, suggestion_id)
        except DecisionsError as exc:
            abort(400, str(exc))
        decisions.save()
        summary = summary_of(decisions)
        flash(
            f"Decisions saved: {len(summary.accepted)} accepted, "
            f"{len(summary.partial)} partly accepted, {len(summary.rejected)} "
            f"rejected, {len(summary.pending)} pending. The protocol was not changed.",
            "success",
        )
        if request.form.get("then") == "preview":
            return redirect(url_for("review_apply", name=name))
        return redirect(url_for("review", name=name))

    @app.route("/review/apply", methods=["GET", "POST"])
    def review_apply() -> Any:
        """Show the change to the protocol; write it once confirmed."""
        posted = request.method == "POST"
        if posted:
            require_token()
        values = request.form if posted else request.args
        decisions = named(values.get("name", ""))
        name = review_name(decisions.path)
        try:
            plan = plan_apply(
                decisions.path, store.protocol_path, values.get("version") or None
            )
        except (ApplyError, DecisionsError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("review", name=name))
        if posted and values.get("plan") == plan.token:
            return _apply(plan, store, name)
        if posted:
            flash(
                "The protocol or the decisions changed since the preview. This is "
                "the change as it stands now; nothing was written.",
                "error",
            )
        return render_template(
            "webui/review_apply.html", name=name, plan=plan, labels=DECISION_LABELS
        )


def _apply(plan: ApplyPlan, store: ReviewStore, name: str) -> Any:
    """Write a confirmed plan and go back to the review."""
    try:
        applied = apply_plan(plan)
    except ApplyError as exc:
        flash(str(exc), "error")
        return redirect(url_for("review_apply", name=name))
    _reload(store)
    flash(
        f"Protocol written as version {applied.version}. The protocol as it was "
        f"is kept in {applied.copy}.",
        "success",
    )
    return redirect(url_for("review", name=name))


def _reload(store: ReviewStore) -> None:
    """Read the protocol again: it may have changed, here or in an editor."""
    try:
        store.reload_protocol()
    except ProtocolError as exc:
        flash(f"The protocol file cannot be read as it is now: {exc}", "error")


def _decide_from_form(decisions: DecisionsFile, suggestion_id: str) -> None:
    """Set one suggestion's decision from the posted form."""
    form = request.form
    decisions.decide(
        suggestion_id,
        form.get(f"decision-{suggestion_id}", PENDING),
        accepted_terms=form.getlist(f"term-{suggestion_id}"),
        note=form.get(f"note-{suggestion_id}", ""),
        applied_change=form.get(f"change-{suggestion_id}", ""),
    )


def _listed(path: Path) -> Listed:
    """One row of the list of reviews."""
    try:
        decisions = load_decisions(path)
    except DecisionsError as exc:
        return Listed(name=review_name(path), error=str(exc))
    return Listed(
        name=review_name(path), decisions=decisions, summary=summary_of(decisions)
    )


def _stale(decisions: DecisionsFile, store: ReviewStore) -> List[str]:
    """What changed in the protocol since a review not yet applied."""
    if decisions.applied is not None:
        return []
    return stale_reasons(decisions, store.protocol)


def _edited_searches(store: ReviewStore) -> Dict[str, int]:
    """How many searches were edited since their last run, of those run."""
    if not (store.out_dir / "runs").is_dir():
        return {"edited": 0, "run": 0}
    columns = latest_results(store.protocol, store.out_dir).columns
    run = [column for column in columns if column.was_run]
    return {"edited": sum(column.stale for column in run), "run": len(run)}


def _cards(decisions: DecisionsFile, store: ReviewStore) -> List[Card]:
    """A card per suggestion, in the review's order."""
    counts = decisions.run.get("counts") or {}
    cards = []
    for entry in decisions.entries.values():
        suggestion = decisions.suggestions.get(entry.id) or Suggestion(
            id=entry.id,
            heading="",
            priority="",
            target="",
            change=entry.change,
            reason="",
        )
        counted = counts.get(entry.id) or {}
        card = Card(
            suggestion=suggestion,
            entry=entry,
            can_apply=decisions.can_apply(entry.id),
            heading=HEADINGS.get(suggestion.heading, suggestion.heading),
            count_notes=[str(note) for note in counted.get("notes") or []],
        )
        if card.can_apply:
            card.terms = _term_rows(card, counted.get("rows") or [], store)
        cards.append(card)
    return cards


def _term_rows(
    card: Card, counted: List[Dict[str, Any]], store: ReviewStore
) -> List[TermRow]:
    """A row per term: ticked as decided (all of them while pending)."""
    block = store.protocol.blocks.get(card.suggestion.block, ())
    in_block = {normalize_title(term) for term in block}
    rows = []
    for term, decision in card.entry.terms.items():
        rows.append(
            TermRow(
                term=term,
                taken=decision in (ACCEPTED, PENDING),
                in_block=(normalize_title(term) in in_block)
                == (card.suggestion.action == ADD_TERMS),
                counts={
                    str(row.get("query_id")): row
                    for row in counted
                    if row.get("term") == term
                },
            )
        )
    return rows
