"""The start page (#64): the reviews of a folder, and starting a new one."""

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml
from papervisor.cli import main
from papervisor.protocol import load_protocol
from papervisor.protocol.starter import STARTER_TERM, NewReviewError, new_review
from papervisor.webui import ReviewStore, create_app
from papervisor.webui.jobs import JobRunner
from papervisor.webui.start import Launcher, list_reviews, reviews_dir

from .test_search_status import FakeSource, paper
from .test_webui_search import NoLookup

TITLES = {
    ("openalex", "q1"): [paper(1), paper(2)],
    ("arxiv", "q1"): [paper(1)],
}


class Site:
    """A folder of reviews served by a launcher, and a browser on it.

    Reviews opened search fake sources, in the calling thread.
    """

    def __init__(self, tmp_path: Path, **options: Any) -> None:
        self.root = tmp_path / "reviews"
        self.built: List[Path] = []
        self.launcher = Launcher(self.root, build=self.build, **options)
        self.client = self.launcher.app.test_client()

    def build(
        self,
        protocol_path: Path,
        out_dir: Path,
        reviewer: Optional[str],
        allowed_hosts: Any,
        show_llm: bool,
        start_url: Optional[str] = None,
    ) -> Any:
        """A review's app, as ``make_app`` builds it, over fake sources."""
        self.built.append(out_dir)
        store = ReviewStore(protocol_path, out_dir, reviewer)
        jobs = JobRunner(
            store,
            connector_for=lambda source: FakeSource(source, TITLES),
            lookup_for=lambda env: NoLookup(),
            background=False,
        )
        return create_app(
            store, allowed_hosts, show_llm=show_llm, jobs=jobs, start_url=start_url
        )

    def page(self, url: str = "/start") -> str:
        """The HTML of a page."""
        response = self.client.get(url)
        assert response.status_code == 200, response.get_data(True)
        return response.get_data(True)

    def post(self, url: str, page: str = "/start", **data: Any) -> Any:
        """Post a form with the token of ``page``."""
        found = re.search(r'name="csrf_token" value="([0-9a-f]+)"', self.page(page))
        assert found
        return self.client.post(url, data={"csrf_token": found.group(1), **data})

    def new(self, review_id: str, title: str = "A review", **data: Any) -> Any:
        """Fill in the "New review" form."""
        data.setdefault("sources", ["openalex", "arxiv"])
        return self.post("/start/new", id=review_id, title=title, **data)


def write_review(root: Path, name: str, **protocol: Any) -> Path:
    """A review folder written by hand, as before the start page."""
    data: Dict[str, Any] = {
        "id": name,
        "version": "2.3",
        "title": f"Review {name}",
        "sources": ["openalex"],
        "blocks": {"a": ["call center"]},
        "queries": {"q1": {"blocks": ["a"]}},
        **protocol,
    }
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "protocol.yaml").write_text(yaml.safe_dump(data), "utf-8")
    return folder


# --- a new review's folder and protocol ---------------------------------------


def test_a_new_review_is_a_folder_with_a_protocol_that_loads(tmp_path: Path) -> None:
    """The folder is named by the id; the starter is valid and says so."""
    root = tmp_path / "not" / "there" / "yet"
    path = new_review(root, "call_routing", ' AI: "routing"  & more ', ["arxiv"])
    assert path == root / "call_routing" / "protocol.yaml"
    protocol = load_protocol(path)
    assert (protocol.id, protocol.version) == ("call_routing", "0.1")
    assert protocol.title == 'AI: "routing" & more'
    assert protocol.sources == ("arxiv",)
    assert protocol.blocks == {"topic": (STARTER_TERM,)}
    assert list(protocol.queries) == ["q1"]
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize(
    "review_id, title, sources, message",
    [
        ("..", "T", ["openalex"], "must start with a letter or digit"),
        ("a/b", "T", ["openalex"], "must start with a letter or digit"),
        ("../elsewhere", "T", ["openalex"], "must start with a letter or digit"),
        ("", "T", ["openalex"], "must start with a letter or digit"),
        ("ok", "   ", ["openalex"], "needs a title"),
        ("ok", "T", [], "at least one source"),
        ("ok", "T", ["openalex", "scopus"], "at least one source among openalex"),
        ("taken", "T", ["openalex"], "exists already"),
    ],
)
def test_what_cannot_be_a_review_is_refused_and_nothing_is_created(
    tmp_path: Path, review_id: str, title: str, sources: List[str], message: str
) -> None:
    """A bad id, title or source, or a folder that exists: nothing is written."""
    root = tmp_path / "reviews"
    (root / "taken").mkdir(parents=True)
    with pytest.raises(NewReviewError, match=message):
        new_review(root, review_id, title, sources)
    assert [path.name for path in root.iterdir()] == ["taken"]
    assert list((root / "taken").iterdir()) == []
    assert [path.name for path in tmp_path.iterdir()] == ["reviews"]


def test_an_id_that_resolves_outside_the_folder_is_refused(tmp_path: Path) -> None:
    """A link named like a review that leads elsewhere is not followed."""
    root, elsewhere = tmp_path / "reviews", tmp_path / "elsewhere"
    root.mkdir()
    (root / "linked").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(NewReviewError, match="would leave"):
        new_review(root, "linked", "T", ["openalex"])
    assert not elsewhere.exists()


# --- the list -----------------------------------------------------------------


def test_the_reviews_are_the_folders_with_a_protocol(tmp_path: Path) -> None:
    """Title, version, records and how many are left to screen; a protocol
    that cannot be read is listed with why."""
    root = tmp_path / "reviews"
    assert list_reviews(root) == []
    screened = write_review(root, "b_screened")
    records = [
        {"record_id": "r1", "title": "One"},
        {
            "record_id": "r2",
            "title": "Two",
            "screening_history": [{"stage": "title_abstract", "decision": "exclude"}],
        },
    ]
    lines = "".join(json.dumps(r) + "\n" for r in records)
    (screened / "corpus.jsonl").write_text(lines, "utf-8")
    write_review(root, "A_new")
    (root / "notes").mkdir()
    (root / "stray.txt").write_text("x", "utf-8")
    broken = write_review(root, "c_broken")
    (broken / "protocol.yaml").write_text("id: [", "utf-8")
    first, second, third = list_reviews(root)
    assert (first.name, first.title, first.version) == ("A_new", "Review A_new", "2.3")
    assert (first.records, first.to_screen) == (None, None)
    assert (second.name, second.records, second.to_screen) == ("b_screened", 2, 1)
    assert third.name == "c_broken" and third.error and not third.title


def test_the_folder_is_the_one_given_else_the_environment_s(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--reviews-dir, then PAPERVISOR_REVIEWS_DIR, then ~/reviews."""
    monkeypatch.delenv("PAPERVISOR_REVIEWS_DIR", raising=False)
    assert reviews_dir() == Path.home() / "reviews"
    monkeypatch.setenv("PAPERVISOR_REVIEWS_DIR", str(tmp_path / "env"))
    assert reviews_dir() == tmp_path / "env"
    assert reviews_dir(str(tmp_path / "given")) == tmp_path / "given"


# --- the start page -----------------------------------------------------------


def test_with_no_review_shown_every_address_leads_to_the_start_page(
    tmp_path: Path,
) -> None:
    """Nothing to show yet: the list (empty) and the form."""
    site = Site(tmp_path)
    for url in ("/", "/records", "/protocol"):
        response = site.client.get(url)
        assert (response.status_code, response.headers["Location"]) == (302, "/start")
    html = site.page()
    assert "No review in" in html and 'id="new-review"' in html
    assert not site.root.exists()  # looking creates nothing


def test_a_review_is_created_searched_and_screened_in_the_browser(
    tmp_path: Path,
) -> None:
    """From the form to a decision, without writing a file by hand."""
    site = Site(tmp_path, reviewer="ada")
    response = site.new("call_routing", "Call routing with AI")
    assert (response.status_code, response.headers["Location"]) == (302, "/protocol")
    html = site.page("/protocol")
    assert "This is a starter protocol" in html and STARTER_TERM in html
    assert '<a href="/start">All reviews</a>' in html
    assert "Call routing with AI" in html
    folder = site.root / "call_routing"
    assert load_protocol(folder / "protocol.yaml").title == "Call routing with AI"
    # Search, merge and seed check, from the Search page.
    run = site.post("/search/run", page="/search", source=["openalex", "arxiv"])
    assert run.status_code == 302
    assert "corpus 0 → 2 records" in site.page("/search")
    # Screen one of the two records.
    record_id = json.loads(
        (folder / "corpus.jsonl").read_text("utf-8").splitlines()[0]
    )["record_id"]
    decided = site.post(
        "/decide",
        page=f"/record?id={record_id}",
        id=record_id,
        stage="title_abstract",
        decision="include",
    )
    assert decided.status_code == 302
    html = site.page()
    assert "<code>call_routing</code>" in html and "shown now" in html
    assert '<td class="num">2</td>' in html and '<td class="num">1</td>' in html
    assert '<a href="/">Back to call_routing</a>' in html


def test_a_refused_review_keeps_what_was_typed(tmp_path: Path) -> None:
    """The reason is shown, the form is as it was, and nothing is opened."""
    site = Site(tmp_path)
    write_review(site.root, "taken")
    response = site.new("taken", "My <title>", sources=["arxiv"])
    html = response.get_data(True)
    assert response.status_code == 400
    assert "Not created:" in html and "exists already" in html
    assert 'name="id" value="taken"' in html
    assert 'name="title" value="My &lt;title&gt;"' in html
    assert 'value="arxiv" checked' in html and 'value="openalex" checked' not in html
    assert site.launcher.shown is None and site.built == []


def test_opening_another_review_switches_and_the_first_keeps_its_app(
    tmp_path: Path,
) -> None:
    """One review is shown at a time; coming back does not rebuild it."""
    site = Site(tmp_path)
    write_review(site.root, "first")
    write_review(site.root, "second")
    assert site.post("/start/open", name="first").headers["Location"] == "/"
    assert "Review first" in site.page("/protocol")
    first_app = site.launcher.apps["first"]
    site.post("/start/open", name="second")
    assert "Review second" in site.page("/protocol")
    site.post("/start/open", name="first")
    assert "Review first" in site.page("/protocol")
    assert site.launcher.apps["first"] is first_app
    assert [path.name for path in site.built] == ["first", "second"]


def test_only_a_listed_review_with_a_readable_protocol_opens(tmp_path: Path) -> None:
    """A name that is not a review, or a broken protocol, is refused."""
    site = Site(tmp_path)
    write_review(site.root, "good")
    broken = write_review(site.root, "broken")
    (broken / "protocol.yaml").write_text("id: [", "utf-8")
    (site.root / "notes").mkdir()
    for name in ("../good", "notes", "nope", "broken", ""):
        response = site.post("/start/open", name=name)
        assert response.headers["Location"] == "/start"
        assert "Not opened:" in site.page()
        assert site.launcher.shown is None
    html = site.page()
    # The broken one is listed with the reason, and has no button.
    assert html.count('<button type="submit">Open</button>') == 1


def test_posts_need_the_form_token_and_a_known_host(tmp_path: Path) -> None:
    """As on a review's pages: no token, no change; no unknown host names."""
    site = Site(tmp_path, allowed_hosts=["review.lan"])
    write_review(site.root, "good")
    data = {"id": "x", "title": "T", "sources": ["openalex"]}
    assert site.client.post("/start/new", data=data).status_code == 400
    assert site.client.post("/start/open", data={"name": "good"}).status_code == 400
    assert not (site.root / "x").exists() and site.launcher.shown is None
    assert (
        site.client.get("/start", headers={"Host": "evil.example"}).status_code == 400
    )
    assert site.client.get("/start", headers={"Host": "review.lan"}).status_code == 200
    site.post("/start/open", name="good")
    assert site.client.get("/", headers={"Host": "evil.example"}).status_code == 400
    assert site.client.get("/", headers={"Host": "review.lan"}).status_code == 200


def test_one_review_served_as_before_has_no_start_page(tmp_path: Path) -> None:
    """--protocol and --out: no link to a list, and no /start."""
    folder = write_review(tmp_path, "single")
    app = create_app(ReviewStore(folder / "protocol.yaml", folder))
    client = app.test_client()
    assert "All reviews" not in client.get("/protocol").get_data(True)
    assert client.get("/start").status_code == 404


# --- the command --------------------------------------------------------------


def run_web(monkeypatch: pytest.MonkeyPatch, *argv: str) -> Dict[str, Any]:
    """Run ``papervisor web``; what it served, and its exit code."""
    served: Dict[str, Any] = {}
    monkeypatch.setattr(
        "flask.Flask.run", lambda self, **kwargs: served.update(kwargs, app=self)
    )
    monkeypatch.setattr(sys, "argv", ["papervisor", "web", *argv])
    with pytest.raises(SystemExit) as exited:
        main()
    served["code"] = exited.value.code
    return served


def test_cli_web_without_a_protocol_serves_the_start_page(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """The folder is --reviews-dir, else the environment's."""
    write_review(tmp_path / "given", "one")
    served = run_web(monkeypatch, "--reviews-dir", str(tmp_path / "given"))
    assert (served["code"], served["host"], served["port"]) == (0, "127.0.0.1", 5000)
    assert f"Serving the reviews of {tmp_path / 'given'}" in capsys.readouterr().out
    html = served["app"].test_client().get("/start").get_data(True)
    assert "<code>one</code>" in html
    monkeypatch.setenv("PAPERVISOR_REVIEWS_DIR", str(tmp_path / "env"))
    launcher = run_web(monkeypatch, "--reviewer", "ada")["app"].config["LAUNCHER"]
    assert launcher.root == tmp_path / "env" and launcher.reviewer == "ada"


@pytest.mark.parametrize(
    "argv",
    [
        ["--protocol", "p.yaml"],
        ["--out", "out"],
        ["--protocol", "p.yaml", "--out", "out", "--reviews-dir", "r"],
    ],
)
def test_cli_web_wants_one_review_or_the_folder_of_reviews(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, argv: List[str]
) -> None:
    """Half of --protocol and --out, or both ways at once, is an error."""
    served = run_web(monkeypatch, *argv)
    assert served["code"] == 1 and "app" not in served
    assert "give --protocol and --out" in capsys.readouterr().err


def test_cli_web_refuses_a_file_as_the_folder_of_reviews(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """--reviews-dir must be a folder, or not exist yet."""
    (tmp_path / "file").write_text("x", "utf-8")
    served = run_web(monkeypatch, "--reviews-dir", str(tmp_path / "file"))
    assert served["code"] == 1 and "is not a folder" in capsys.readouterr().err
