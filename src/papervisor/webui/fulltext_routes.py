"""Full-text pages and actions of the web UI.

- ``GET /fulltext/pdf?id=`` and ``/fulltext/text?id=``: the record's PDF
  and extracted text, served only from ``{out}/fulltext``;
- ``POST /fulltext/fetch``: find and download the PDF (as ``papervisor
  fulltext`` does), ``/fulltext/url``: download it from a link given,
  ``/fulltext/upload``: keep an uploaded file. Each then extracts the text
  and sets the record's full-text fields, which opens full-text screening.

Downloads run within the request: one record takes seconds, and the page
says what happened. Bulk downloads are ``papervisor fulltext``'s job.
"""

from typing import Any, Dict

from flask import Flask, abort, flash, redirect, request, send_file, url_for

from ..fulltext.files import FulltextError, resolve_inside
from ..fulltext.runner import Outcome, Retriever
from .forms import require_token
from .store import ReviewStore


def register_fulltext_routes(
    app: Flask, store: ReviewStore, retriever: Retriever
) -> None:
    """Add the full-text routes for ``store``'s review."""

    def posted_record() -> Dict[str, Any]:
        """The record a full-text form names, after checking the token."""
        require_token()
        record_id = request.form.get("id", "")
        found = store.find(record_id)
        if found is None:
            abort(404, f"No record {record_id!r} in the corpus.")
        return found

    def served(kind: str, mimetype: str) -> Any:
        """Send a record's PDF or text file, if it has one in the review."""
        record_id = request.args.get("id", "")
        found = store.find(record_id)
        if found is None:
            abort(404, f"No record {record_id!r} in the corpus.")
        path = resolve_inside(store.out_dir, found.get(f"fulltext_{kind}"))
        if path is None:
            abort(404, f"No full text file for {found['record_id']!r}.")
        return send_file(path, mimetype=mimetype, max_age=0)

    @app.route("/fulltext/pdf")
    def fulltext_pdf() -> Any:
        """The record's PDF."""
        return served("path", "application/pdf")

    @app.route("/fulltext/text")
    def fulltext_text() -> Any:
        """The record's extracted text."""
        return served("text_path", "text/plain")  # Flask adds charset=utf-8

    @app.route("/fulltext/fetch", methods=["POST"])
    def fulltext_fetch() -> Any:
        """Find and download the record's PDF."""
        found = posted_record()
        _report(retriever.fetch(found))
        return redirect(url_for("record", id=found["record_id"]))

    @app.route("/fulltext/url", methods=["POST"])
    def fulltext_url() -> Any:
        """Download the record's PDF from a link a person gave."""
        found = posted_record()
        try:
            _report(retriever.from_url(found, request.form.get("url", "")))
        except FulltextError as exc:
            flash(f"Not saved: {exc}", "error")
        return redirect(url_for("record", id=found["record_id"]))

    @app.route("/fulltext/upload", methods=["POST"])
    def fulltext_upload() -> Any:
        """Keep a PDF uploaded for the record."""
        found = posted_record()
        upload = request.files.get("pdf")
        if upload is None or not upload.filename:
            flash("Choose a PDF file to upload.", "error")
        else:
            try:
                # one byte over the cap is enough for from_upload to refuse it
                content = upload.read(retriever.fetcher.max_bytes + 1)
                _report(retriever.from_upload(found, content))
            except FulltextError as exc:
                flash(f"Not saved: {exc}", "error")
        return redirect(url_for("record", id=found["record_id"]))


def _report(outcome: Outcome) -> None:
    """Flash what a full-text attempt gave."""
    if outcome.status == "extracted":
        flash(
            "Full text saved and its text extracted "
            f"({outcome.pages} page{'' if outcome.pages == 1 else 's'}).",
            "success",
        )
    elif outcome.status == "retrieved":
        flash(f"PDF saved, but no text could be extracted: {outcome.error}", "info")
    else:
        tried = len(outcome.tried)
        flash(
            f"No PDF found ({tried} link{'' if tried == 1 else 's'} tried): "
            f"{outcome.error}. Give a link to the PDF or upload it.",
            "error",
        )
