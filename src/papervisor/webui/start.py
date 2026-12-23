"""The start page: choose a review, or start a new one (#64).

``papervisor web`` without ``--protocol`` serves a folder of reviews. A
folder counts as a review when it holds a ``protocol.yaml``; the list is
read from the folders each time, and nothing about it is kept anywhere.

- ``GET /start``: the reviews, and the form for a new one;
- ``POST /start/open``: make a review the one the server shows;
- ``POST /start/new``: create a review's folder and starter protocol
  (:func:`papervisor.protocol.starter.new_review`), and open its Protocol
  page.

One review is shown at a time. Every other address is answered by that
review's own app, the same as ``papervisor web --protocol ... --out ...``
builds, so its pages and addresses do not change. A review opened earlier
keeps its app, so a search started in it runs on while another is shown.
"""

import os
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from flask import Flask, flash, redirect, render_template, request

from ..dedupe.corpus import CORPUS_JSONL, read_jsonl
from ..protocol.loader import load_protocol
from ..protocol.model import GSCHOLAR_POP, PAID_SOURCES, SUPPORTED_SOURCES
from ..protocol.starter import PROTOCOL_YAML, new_review
from .app import guard_hosts, make_app
from .commands import DEFAULT_REVIEWS_DIR, ENV_REVIEWS_DIR
from .forms import form_token, require_token
from .store import current_decision

START = "/start"
# Ticked on the form: the sources searched without a file to import or a
# paid plan.
DEFAULT_SOURCES = tuple(
    s for s in SUPPORTED_SOURCES if s != GSCHOLAR_POP and s not in PAID_SOURCES
)
AppFactory = Callable[..., Flask]


def reviews_dir(given: Optional[str] = None) -> Path:
    """The folder of reviews: ``given``, else the environment's, else ~/reviews."""
    chosen = given or os.environ.get(ENV_REVIEWS_DIR) or DEFAULT_REVIEWS_DIR
    return Path(chosen).expanduser()


@dataclass
class ReviewRow:
    """One review in the list, or why its protocol cannot be read."""

    name: str
    title: str = ""
    version: str = ""
    records: Optional[int] = None
    to_screen: Optional[int] = None
    error: str = ""
    shown: bool = False


def list_reviews(root: Path) -> List[ReviewRow]:
    """The reviews under ``root``: its folders holding a protocol.yaml."""
    if not root.is_dir():
        return []
    rows = []
    for folder in sorted(root.iterdir(), key=lambda path: path.name.lower()):
        if (folder / PROTOCOL_YAML).is_file():
            rows.append(_row(folder))
    return rows


def _row(folder: Path) -> ReviewRow:
    """One review's title, version and counts."""
    row = ReviewRow(name=folder.name)
    try:
        protocol = load_protocol(folder / PROTOCOL_YAML)
    except (ValueError, OSError) as exc:
        row.error = str(exc)
        return row
    row.title, row.version = protocol.title or protocol.id, protocol.version
    if (folder / CORPUS_JSONL).is_file():
        decided = [current_decision(r) for r in read_jsonl(folder / CORPUS_JSONL)]
        row.records = len(decided)
        row.to_screen = sum(decision is None for decision in decided)
    return row


class Launcher:
    """Serves the start page and, for every other address, the review shown.

    ``app`` is what to serve: the start page's Flask app, which hands every
    address but its own to the review shown. ``build`` makes a review's app
    (replaced in tests).
    """

    def __init__(
        self,
        root: Path,
        reviewer: Optional[str] = None,
        allowed_hosts: Iterable[str] = (),
        show_llm: bool = False,
        build: AppFactory = make_app,
    ) -> None:
        """Serve the reviews under ``root``; none is shown at first."""
        self.root = Path(root)
        self.reviewer, self.show_llm = reviewer, show_llm
        self.allowed_hosts = list(allowed_hosts)
        self.build = build
        # One key for every app, so they read the same session cookie.
        self.secret = os.environ.get("PAPERVISOR_SECRET_KEY") or secrets.token_hex(32)
        self.apps: Dict[str, Flask] = {}
        self.shown: Optional[str] = None
        self._opening = threading.Lock()
        self.app = _start_app(self)
        self._start_page = self.app.wsgi_app
        self.app.wsgi_app = self._dispatch  # type: ignore[method-assign]

    def _dispatch(self, environ: Dict[str, Any], start_response: Any) -> Any:
        """Answer one request: the start page's, or the shown review's."""
        path = str(environ.get("PATH_INFO") or "")
        if path == START or path.startswith(START + "/"):
            return self._start_page(environ, start_response)
        app = self.apps.get(self.shown or "")
        if app is None:  # no review shown yet: to the list
            start_response("302 Found", [("Location", START), ("Content-Length", "0")])
            return [b""]
        return app.wsgi_app(environ, start_response)

    def open(self, name: str) -> None:
        """Show the review in the folder ``name``.

        Raises:
            ValueError: if no review has that name, or its protocol cannot
                be read.
        """
        if name not in {row.name for row in list_reviews(self.root)}:
            raise ValueError(f"no review named {name!r} in {self.root}")
        with self._opening:
            if name not in self.apps:
                folder = self.root / name
                app = self.build(
                    folder / PROTOCOL_YAML,
                    folder,
                    self.reviewer,
                    self.allowed_hosts,
                    self.show_llm,
                    start_url=START,
                )
                app.config["SECRET_KEY"] = self.secret
                self.apps[name] = app
            self.shown = name


def _start_app(launcher: Launcher) -> Flask:
    """The app behind ``/start``."""
    app = Flask(__name__)
    app.config["SECRET_KEY"] = launcher.secret
    app.config["LAUNCHER"] = launcher
    guard_hosts(app, launcher.allowed_hosts)

    def page(form: Optional[Dict[str, Any]] = None, status: int = 200) -> Any:
        """The list and the form, with what was typed after a refusal."""
        rows = list_reviews(launcher.root)
        for row in rows:
            row.shown = row.name == launcher.shown
        html = render_template(
            "webui/start.html",
            rows=rows,
            root=launcher.root,
            sources=SUPPORTED_SOURCES,
            form=form or {"id": "", "title": "", "sources": DEFAULT_SOURCES},
            token=form_token(),
            shown=launcher.shown,
        )
        return html, status

    @app.route(START)
    def start() -> Any:
        """The reviews, and the form for a new one."""
        return page()

    @app.route(START + "/open", methods=["POST"])
    def start_open() -> Any:
        """Show one of the reviews listed."""
        require_token()
        try:
            launcher.open(request.form.get("name", ""))
        except (ValueError, OSError) as exc:
            flash(f"Not opened: {exc}", "error")
            return redirect(START)
        return redirect("/")

    @app.route(START + "/new", methods=["POST"])
    def start_new() -> Any:
        """Create a review and open its Protocol page."""
        require_token()
        review_id = request.form.get("id", "").strip()
        title = request.form.get("title", "").strip()
        sources = tuple(request.form.getlist("sources"))
        try:
            new_review(launcher.root, review_id, title, sources)
            launcher.open(review_id)
        except (ValueError, OSError) as exc:
            flash(f"Not created: {exc}", "error")
            return page({"id": review_id, "title": title, "sources": sources}, 400)
        flash(
            f"Created {launcher.root / review_id}. This is a starter protocol: "
            "replace its block and its research question with your own, then "
            "run the searches on the Search page.",
            "info",
        )
        return redirect("/protocol")

    return app
