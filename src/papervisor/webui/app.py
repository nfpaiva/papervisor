"""The web UI for one review: ``papervisor web --protocol ... --out ...``.

Pages (a record is named by its ``record_id`` in the query string, since
ids hold ``:`` and ``/``; an old id from ``aliases`` redirects to the
current one):

- ``/``: the review, its counts and the PRISMA flow;
- ``/records?show=&q=&page=``: the records, filtered by decision and text;
- ``/record?id=``: one record, its decisions and history, its full text,
  and the form to decide at title/abstract or (once its full text is there)
  full text;
- ``/records?show=disagree``: records where the person and the LLM
  (``papervisor screen``) fall on different sides of a stage.

Screening is blind by default (#49): a stage's LLM answer shows on the
record page only once the person has decided at that stage, so it cannot
sway the decision; ``show_llm`` shows it at once.
- ``/fulltext/...``: getting and serving full texts (see
  :mod:`.fulltext_routes`).
- ``/records?found_query=&found_source=&found_run=&only=1``: the records a
  query, a source or a run found, or those only that query found; combines
  with the above;
- ``/search``: what each query returned, and running the searches, the
  merge and the seed check as a background job (see :mod:`.search_routes`);
- ``/protocol``: edit the protocol, with a preview before anything is
  written (see :mod:`.protocol_routes`).
- ``/reviews``, ``/review``: the search reviews, to decide their suggestions
  and apply them to the protocol (see :mod:`.review_routes`).

Started without a protocol, ``papervisor web`` serves a folder of reviews:
``/start`` lists them and starts new ones, and the review chosen there is
served by this same app (see :mod:`.start`).

Forms post a per-session token, so another
web page cannot post one through the browser. Requests naming any host but
this computer (or one allowed with ``--allow-host``) are refused, so a page
whose domain is pointed at 127.0.0.1 (DNS rebinding) cannot read the corpus.
"""

import math
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from ..corpus.prisma import render_prisma
from ..corpus.screening import (
    DECISIONS,
    EXCLUDE,
    FULL_TEXT,
    INCLUDE,
    STAGES,
    TITLE_ABSTRACT,
    current_decisions,
)
from ..fulltext.fetch import MAX_PDF_BYTES
from ..fulltext.files import resolve_inside
from ..fulltext.runner import Retriever
from ..protocol.model import Criteria
from .forms import form_token, require_token
from .fulltext_routes import register_fulltext_routes
from .jobs import JobRunner
from .protocol_routes import CountFactory, register_protocol_routes
from .review_routes import register_review_routes
from .search_routes import register_search_routes
from .store import (
    FILTERS,
    Decision,
    Found,
    DecisionsError,
    ReviewStore,
    current_decision,
    disagreeing_stages,
    disagrees,
    llm_answer,
    person_decision,
    stages_open,
)

PAGE_SIZE = 50
STAGE_LABELS = {TITLE_ABSTRACT: "Title/abstract", FULL_TEXT: "Full text"}
FILTER_LABELS = {
    "all": "All",
    "to_screen": "To screen",
    "include": "Included",
    "exclude": "Excluded",
    "borderline": "Borderline",
    "disagree": "Person and LLM disagree",
}
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Listening addresses, not names: never accepted as a Host header.
ANY_ADDRESS = frozenset({"", "0.0.0.0", "::"})  # nosec B104


def create_app(
    store: ReviewStore,
    allowed_hosts: Iterable[str] = (),
    retriever: Optional[Retriever] = None,
    show_llm: bool = False,
    count_factory: Optional[CountFactory] = None,
    jobs: Optional[JobRunner] = None,
    start_url: Optional[str] = None,
) -> Flask:
    """Build the Flask app serving ``store``'s review.

    Only requests for this computer's names, or for ``allowed_hosts``, are
    served. ``retriever`` gets full texts (by default with the environment's
    API keys and contact address, as ``papervisor fulltext``). ``show_llm``
    shows the LLM's answers before the person decides (not blind). ``jobs``
    runs the searches started from the search page (by default as
    ``papervisor search`` does). ``count_factory`` gives the function the
    protocol page counts a term with (by default on OpenAlex, as
    ``protocol count-terms``). ``start_url`` is the page listing the other
    reviews, when the server has one: every page then links to it.
    """
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get(
        "PAPERVISOR_SECRET_KEY"
    ) or secrets.token_hex(32)
    app.config["STORE"] = store
    app.config["MAX_CONTENT_LENGTH"] = MAX_PDF_BYTES + 2**20  # a PDF and a form
    register_fulltext_routes(
        app,
        store,
        retriever or Retriever(store.out_dir, store.protocol.id, os.environ),
    )

    register_review_routes(app, store)
    register_protocol_routes(app, store, count_factory)
    register_search_routes(app, store, jobs or JobRunner(store))
    guard_hosts(app, allowed_hosts)
    app.add_template_filter(when)

    @app.context_processor
    def common() -> Dict[str, Any]:
        """Values every page uses."""
        return {
            "protocol": store.protocol,
            "stage_labels": STAGE_LABELS,
            "filter_labels": FILTER_LABELS,
            "token": form_token(),
            "decision_of": current_decision,
            "criteria": store.protocol.criteria,
            "start_url": start_url,
        }

    @app.route("/")
    def overview() -> Any:
        """The review's counts and PRISMA flow."""
        if not store.has_corpus():
            return render_template(
                "webui/no_corpus.html",
                out_dir=store.out_dir,
                protocol_path=store.protocol_path,
            )
        summary = store.summary()  # every number from the same read
        return render_template(
            "webui/overview.html",
            total=summary["total"],
            counts=summary["counts"],
            prisma_text=render_prisma(summary["prisma"]),
            out_dir=store.out_dir,
            reviewer=store.reviewer,
            llm_screened=summary["llm_screened"],
            agreement=summary["agreement"],
        )

    @app.route("/records")
    def records() -> Any:
        """A page of records, filtered by decision and text."""
        show = request.args.get("show", "all")
        if show not in FILTERS:
            show = "all"
        query = request.args.get("q", "").strip()
        found = Found(
            query=request.args.get("found_query", "").strip(),
            source=request.args.get("found_source", "").strip(),
            only=request.args.get("only") == "1",
            run=request.args.get("found_run", "").strip(),
        )
        listed = store.listed(show, query, found)
        pages = max(1, math.ceil(len(listed) / PAGE_SIZE))
        page = min(max(_int(request.args.get("page"), 1), 1), pages)
        start = (page - 1) * PAGE_SIZE
        return render_template(
            "webui/records.html",
            records=listed[start : start + PAGE_SIZE],
            matching=len(listed),
            show=show,
            query=query,
            found=found,
            link=_records_link(show, query, found),
            sources=store.sources_found(),
            page=page,
            pages=pages,
            llm_screened=show == "disagree" or store.llm_screened(),
            disagreeing_stages=disagreeing_stages,
            llm_answer=llm_answer,
            person_decision=person_decision,
        )

    @app.route("/record")
    def record() -> Any:
        """One record: metadata, decisions, history and the decision form."""
        record_id = request.args.get("id", "")
        found = store.find(record_id)
        if found is None:
            abort(404, f"No record {record_id!r} in the corpus.")
        if found["record_id"] != record_id:  # an alias: show the current id
            return redirect(url_for("record", id=found["record_id"]))
        next_record = store.next_to_screen(record_id)
        return render_template(
            "webui/record.html",
            record=found,
            decisions=current_decisions(found),
            history=list(reversed(found.get("screening_history") or [])),
            stages=stages_open(found, store.out_dir),
            has_pdf=resolve_inside(store.out_dir, found.get("fulltext_path")),
            has_text=resolve_inside(store.out_dir, found.get("fulltext_text_path")),
            all_stages=STAGES,
            choices=DECISIONS,
            next_record=next_record,
            llm=_llm_answers(found, show_llm),
        )

    @app.route("/decide", methods=["POST"])
    def decide() -> Any:
        """Record a decision from the form, then show the record or the next."""
        require_token()
        record_id = request.form.get("id", "")
        found = store.find(record_id)
        if found is None:
            abort(404, f"No record {record_id!r} in the corpus.")
        stage = request.form.get("stage", "")
        if stage not in stages_open(found, store.out_dir):
            abort(400, f"No decision can be made at stage {stage!r} yet.")
        decision = Decision(
            record_id=found["record_id"],
            stage=stage,
            decision=request.form.get("decision", ""),
            criterion=request.form.get("criterion", ""),
            reason=request.form.get("reason", ""),
        )
        try:
            result = store.decide(decision)
        except DecisionsError as exc:
            for problem in exc.problems:
                flash(problem, "error")
            return redirect(url_for("record", id=found["record_id"]))
        label = f"{_short_title(found)} ({STAGE_LABELS[stage]}: {decision.decision})"
        warnings = criterion_warnings(decision, store.protocol.criteria)
        if result.applied:
            flash(f"Saved: {label}.", "success")
        else:
            flash(f"Already recorded: {label}.", "info")
        for warning in warnings:
            flash(warning, "error")
        if warnings:  # stay, so the slip can be put right at once
            return redirect(url_for("record", id=found["record_id"]))
        return redirect(_next_target(store, found["record_id"], stage))

    @app.errorhandler(400)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error(exc: Any) -> Any:
        """A plain page for bad requests and unknown records."""
        return (
            render_template("webui/error.html", message=exc.description),
            exc.code,
        )

    return app


def guard_hosts(app: Flask, allowed_hosts: Iterable[str]) -> None:
    """Make ``app`` answer only this computer's names and ``allowed_hosts``."""
    hosts = LOCAL_HOSTS | {_hostname(h) for h in allowed_hosts} - ANY_ADDRESS

    @app.before_request
    def known_host() -> None:
        """Refuse a request for a host name this server does not answer to."""
        if _hostname(request.host) not in hosts:
            abort(400, "Unknown host: open the review at http://127.0.0.1.")


def criterion_warnings(decision: Decision, criteria: Optional[Criteria]) -> List[str]:
    """What looks like a slip in a decision's criterion (#86).

    An exclusion without a criterion is counted by PRISMA as "(no
    criterion)"; an exclusion naming an inclusion criterion, or the other
    way round, is most likely the wrong code. Neither is refused.
    """
    code = decision.criterion.strip()
    include = list(criteria.include) if criteria else []
    exclude = list(criteria.exclude) if criteria else []
    if decision.decision == EXCLUDE and not code:
        hint = f" Decide again with one of {', '.join(exclude)}." if exclude else ""
        return [
            "Saved without a criterion: PRISMA counts this exclusion as "
            f"'(no criterion)'.{hint}"
        ]
    if decision.decision == EXCLUDE and code in include:
        return [f"{code} is an inclusion criterion, but the record was excluded."]
    if decision.decision == INCLUDE and code in exclude:
        return [f"{code} is an exclusion criterion, but the record was included."]
    return []


def _records_link(show: str, query: str, found: Found) -> Any:
    """Build links to the records list that keep the filters in force.

    The function returned takes the filters to change: ``link(show="x")``,
    ``link(found_query="")``, ``link(page=2)``.
    """
    current: Dict[str, Any] = {
        "show": show,
        "q": query,
        "found_query": found.query,
        "found_source": found.source,
        "found_run": found.run,
        "only": "1" if found.only and found.query else "",
    }

    def link(**changes: Any) -> str:
        """The list's address with ``changes`` made to the filters."""
        values = {**current, **changes}
        if not values["found_query"]:
            values["only"] = ""
        return url_for("records", **{k: v for k, v in values.items() if v})

    return link


def _llm_answers(record: Dict[str, Any], show_llm: bool) -> Dict[str, Any]:
    """Per stage with an LLM answer: the answer, and whether it may be shown.

    Blind screening: hidden until the person has decided at that stage,
    unless ``show_llm``.
    """
    answers = {}
    for stage in STAGES:
        answer = llm_answer(record, stage)
        if answer is not None:
            answers[stage] = {
                "answer": answer,
                "shown": show_llm or person_decision(record, stage) is not None,
                "disagrees": disagrees(record, stage),
            }
    return answers


def _next_target(store: ReviewStore, record_id: str, stage: str) -> str:
    """Where to go after a decision: the next record awaiting one, if asked."""
    if request.form.get("then") == "next":
        following = store.next_to_screen(record_id, stage)
        if following is not None:
            return url_for("record", id=following["record_id"])
        flash(_none_left(store, stage), "info")
    return url_for("record", id=record_id)


def _none_left(store: ReviewStore, stage: str) -> str:
    """Say nothing is left to decide at ``stage``, and what still waits."""
    if stage != FULL_TEXT:
        return "No records left to screen."
    waiting = store.waiting_for_full_text()
    if not waiting:
        return "No full-text decisions left to screen."
    needs = "record still needs its" if waiting == 1 else "records still need their"
    return f"No full-text decisions left to screen; {waiting} {needs} full text."


def _short_title(record: Dict[str, Any], limit: int = 80) -> str:
    """The record's title, cut to ``limit`` characters, in quotes; else its id."""
    title = " ".join(str(record.get("title") or "").split())
    if not title:
        return str(record["record_id"])
    return f"“{title if len(title) <= limit else title[: limit - 1] + '…'}”"


def when(value: Any) -> str:
    """A stored time as ``2026-12-20 14:36 UTC``; text that is not one, as is."""
    text = str(value or "")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return text
    if "T" not in text and " " not in text:  # a date alone stays a date
        return text
    if moment.tzinfo is None:
        return moment.strftime("%Y-%m-%d %H:%M")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _int(value: Optional[str], default: int) -> int:
    """A whole number from a query parameter, or ``default``."""
    try:
        return int(value or "")
    except ValueError:
        return default


def _hostname(host: str) -> str:
    """The name in a Host header or address: no port, no IPv6 brackets."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    if host.count(":") == 1:  # name:port (a bare IPv6 address has more)
        return host.split(":", 1)[0]
    return host


def make_app(
    protocol_path: Path,
    out_dir: Path,
    reviewer: Optional[str] = None,
    allowed_hosts: Iterable[str] = (),
    show_llm: bool = False,
    start_url: Optional[str] = None,
) -> Flask:
    """Build the app for the review of ``protocol_path`` in ``out_dir``."""
    store = ReviewStore(protocol_path, out_dir, reviewer)
    return create_app(store, allowed_hosts, show_llm=show_llm, start_url=start_url)
