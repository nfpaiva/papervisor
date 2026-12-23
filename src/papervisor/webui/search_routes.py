"""The search page of the web UI (#62).

- ``GET /search``: what each query returned (per source, in the corpus and
  at screening), the form to run the searches, the job while it runs, and
  the seed check;
- ``POST /search/run``: start the job: search, then merge, then seed check;
- ``POST /search/stop``: stop it after the request in flight;
- ``GET /search/job``: the job's state as a page fragment, which the page
  fetches every few seconds while the job runs.

The table is :func:`papervisor.searchstatus.search_status`, as printed by
``papervisor search-status``; the job calls the functions of ``papervisor
search``, ``dedupe`` and ``protocol check-seeds``
(:mod:`papervisor.webui.jobs`).
"""

import json
import os
from typing import Any, Dict, List, Mapping, Optional

from flask import Flask, flash, redirect, render_template, request, url_for

from ..protocol.model import PAID_SOURCES
from ..protocol.validation import ProtocolError
from ..search.http import SECRET_ENV
from ..searchstatus import search_status
from ..seedcheck.report import SEED_CHECK_JSON
from .forms import require_token
from .jobs import JobRunner, JobRunning
from .store import ReviewStore


def register_search_routes(app: Flask, store: ReviewStore, jobs: JobRunner) -> None:
    """Add the search routes for ``store``'s review."""

    @app.route("/search")
    def search() -> Any:
        """The table per query, the run form, the job and the seed check."""
        try:
            store.reload_protocol()
        except ProtocolError as exc:
            flash(f"The protocol file cannot be read as it is now: {exc}", "error")
        records = store.records() if store.has_corpus() else None
        return render_template(
            "webui/search.html",
            status=search_status(store.protocol, store.out_dir, records),
            job=jobs.job,
            keys=keys_set(os.environ),
            paid=PAID_SOURCES,
            seed_check=_seed_check(store),
            out_dir=store.out_dir,
            protocol_path=store.protocol_path,
        )

    @app.route("/search/job")
    def search_job() -> Any:
        """The job's state, for the page to refresh in place."""
        return render_template("webui/_job.html", job=jobs.job)

    @app.route("/search/run", methods=["POST"])
    def search_run() -> Any:
        """Start the job on the sources ticked."""
        require_token()
        sources = request.form.getlist("source")
        if not sources:
            flash("Tick at least one source to search.", "error")
            return redirect(url_for("search"))
        try:
            jobs.start(sources)
        except (JobRunning, ValueError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("search"))

    @app.route("/search/stop", methods=["POST"])
    def search_stop() -> Any:
        """Ask the running job to stop."""
        require_token()
        if jobs.stop():
            flash("Stopping after the request in flight.", "info")
        elif jobs.job is not None and jobs.job.running:
            flash(
                "The searches are done and their run is written: the merge and "
                "the seed check are finishing.",
                "info",
            )
        else:
            flash("No search is running.", "info")
        return redirect(url_for("search"))


def keys_set(env: Mapping[str, str]) -> Dict[str, bool]:
    """Which API keys and contact details the server has: never their values."""
    return {name: bool(str(env.get(name, "")).strip()) for name in SECRET_ENV}


def _seed_check(store: ReviewStore) -> Optional[Dict[str, Any]]:
    """The latest seed check report, with the papers not found first read."""
    path = store.out_dir / SEED_CHECK_JSON
    if not path.is_file():
        return None
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if not isinstance(report, dict):
        return None
    papers: List[Dict[str, Any]] = list(report.get("papers") or [])
    report["labels"] = [
        f"{column.get('query_id')}/{column.get('source')}"
        for column in report.get("columns") or []
    ]
    report["missed"] = [paper for paper in papers if not paper.get("found")]
    return report
