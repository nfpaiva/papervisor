"""The protocol page of the web UI (#63): edit, preview, save."""

import re
import shutil
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from werkzeug.datastructures import MultiDict

from papervisor.dedupe.corpus import write_corpus
from papervisor.protocol import load_protocol
from papervisor.protocol.changelog import CHANGES_FILE, read_changes
from papervisor.protocol.queries import SourceQuery
from papervisor.webui import ReviewStore, create_app

from .test_protocol_edit import EXAMPLE

Fields = List[Tuple[str, str]]


class _Form(HTMLParser):
    """Reads the fields a browser would post from the protocol form."""

    def __init__(self) -> None:
        super().__init__()
        self.fields: Fields = []
        self.area: Optional[List[str]] = None

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        given = dict(attrs)
        if tag == "textarea":
            self.area = [given["name"], ""]
        if tag != "input" or not given.get("name"):
            return
        if given.get("type") == "checkbox" and "checked" not in given:
            return
        self.fields.append((given["name"], given.get("value") or ""))

    def handle_data(self, data: str) -> None:
        if self.area is not None:
            self.area[1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "textarea" and self.area is not None:
            self.fields.append((self.area[0], self.area[1]))
            self.area = None


def posted(html: str, form_id: str = "protocol-form") -> Fields:
    """The fields of one form of a page, as a browser would post them."""
    start = html.index(f'id="{form_id}"')
    parser = _Form()
    parser.feed(html[html.rindex("<form", 0, start) : html.index("</form>", start)])
    return parser.fields


class Page:
    """A review of a copy of the example protocol, and its protocol page."""

    def __init__(self, tmp_path: Path) -> None:
        self.out = tmp_path / "out"
        self.path = Path(shutil.copy(EXAMPLE, tmp_path / "protocol.yaml"))
        self.counted: List[SourceQuery] = []

        def count(query: SourceQuery) -> int:
            self.counted.append(query)
            return 1234

        app = create_app(
            ReviewStore(self.path, self.out, "ada"), count_factory=lambda: count
        )
        app.config["TESTING"] = True
        self.client = app.test_client()

    def html(self, url: str = "/protocol") -> str:
        """A page's HTML."""
        response = self.client.get(url)
        assert response.status_code == 200, response.get_data(True)
        return response.get_data(True)

    def form(self, **changes: Any) -> Fields:
        """The page's form, with some fields set (a list: a multiple choice)."""
        fields = [f for f in posted(self.html()) if f[0] not in changes]
        for name, value in changes.items():
            values = value if isinstance(value, list) else [value]
            fields += [(name, str(item)) for item in values]
        return fields

    def post(self, url: str, fields: Fields, **more: str) -> Any:
        """Post fields to a route of the page."""
        return self.client.post(url, data=MultiDict([*fields, *more.items()]))

    def text(self) -> str:
        """The protocol file now."""
        return self.path.read_text("utf-8")


def flashes(html: str) -> List[str]:
    """The messages a page shows."""
    return [m.strip() for m in re.findall(r'<div class="flash[^>]*>([^<]*)', html)]


def confirm(page: Page, preview_html: str, **more: str) -> Any:
    """Post the confirmation form of a preview page."""
    start = preview_html.index('action="/protocol/save"')
    parser = _Form()
    parser.feed(preview_html[start - 30 : preview_html.index("</form>", start)])
    fields = [f for f in parser.fields if f[0] not in more]
    return page.post("/protocol/save", fields, **more)


def test_the_page_shows_every_field_and_an_unedited_form_changes_nothing(
    tmp_path: Path,
) -> None:
    """Each section is there; posting the form as shown is refused as a no-op."""
    page = Page(tmp_path)
    html = page.html()
    for heading in ("Research questions", "Criteria", "Filters", "Blocks", "Queries"):
        assert f"<h2>{heading}</h2>" in html
    fields = dict(posted(html))
    assert fields["title"] == "AI for real-time decisions in contact centers"
    assert fields["rq_code_0"] == "RQ1" and fields["ec_code_2"] == "EC3"
    assert (fields["year_from"], fields["language"]) == ("2015", "en")
    assert fields["block_terms_0"].split("\n")[:2] == ["call center", "contact center"]
    assert fields["query_pop_0"] == "pop/q1.csv" and fields["query_max_1"] == "1000"
    assert fields["seeds"].splitlines()[2].endswith("reinforcement learning | 2022")
    assert "used by q1, q2" in html and "No version has been logged yet" in html
    assert ">Protocol</a>" in html
    response = page.post("/protocol/preview", posted(html))
    assert response.status_code == 422
    assert flashes(response.get_data(True)) == [
        "nothing to change: the protocol already reads this way"
    ]
    assert page.text() == EXAMPLE.read_text("utf-8")


def test_every_section_can_be_edited_and_saved(tmp_path: Path) -> None:
    """One edit per section: previewed, then written with a version and a reason."""
    page = Page(tmp_path)
    fields = page.form(
        title="A new title",
        rq_code_2="RQ3",
        rq_text_2="A third question?",
        ic_text_0="Reworded inclusion",
        ec_code_3="EC4",
        ec_text_3="Not in English",
        source=["openalex", "arxiv"],
        year_to="2026",
        language="",
        block_terms_0="call center\ncontact center\nhelp desk",
        block_name_3="channel",
        block_terms_3="chat\nvoice",
        query_id_2="q3",
        query_title_2="By channel",
        query_blocks_2=["0", "3"],
        query_rq_2="RQ3",
        query_max_1="",
        seeds="10.1007/978-3-030-04726-9_19\nA new seed | 2021",
        validation="10.1000/known.paper",
    )
    preview = page.post("/protocol/preview", fields)
    html = preview.get_data(True)
    assert preview.status_code == 200 and "Nothing has been written yet" in html
    for line in (
        "sources: openalex, semantic_scholar, arxiv, gscholar_pop → openalex, arxiv",
        "block &#39;setting&#39;: added help desk; removed customer service center",
        "block &#39;channel&#39; added: chat, voice",
        "query &#39;q3&#39; added: setting AND channel",
        "include criterion IC1 reworded",
        "research question RQ3 added",
    ):
        assert f"<li>{line}</li>" in html
    assert "criteria_version</code> goes from c-618c2867 to" in html
    assert 'name="version" id="version" value="1.1"' in html
    assert page.text() == EXAMPLE.read_text("utf-8")
    refused = confirm(page, html)
    assert refused.status_code == 422
    assert "a new version needs a one-line reason" in refused.get_data(True)
    assert page.text() == EXAMPLE.read_text("utf-8")
    saved = confirm(page, html, version="2.0", reason="wider, by channel")
    assert saved.status_code == 302
    protocol = load_protocol(page.path)  # passes 'protocol validate'
    assert (protocol.version, protocol.title) == ("2.0", "A new title")
    assert protocol.sources == ("openalex", "arxiv")
    assert (protocol.year_to, protocol.language) == (2026, None)
    assert protocol.blocks["setting"] == ("call center", "contact center", "help desk")
    assert protocol.queries["q3"].blocks == ("setting", "channel")
    assert (
        protocol.queries["q3"].rq == ("RQ3",)
        and protocol.queries["q2"].max_results is None
    )
    assert protocol.criteria.exclude["EC4"] == "Not in English"
    assert [seed.title for seed in protocol.seeds] == [None, "A new seed"]
    assert protocol.validation[0].doi == "10.1000/known.paper"
    text = page.text()
    for comment in ("# Blocks are named lists of synonyms.", "# Known publications to"):
        assert comment in text
    (change,) = read_changes(page.out)
    assert (change.version, change.reason, change.by) == (
        "2.0",
        "wider, by channel",
        "protocol page",
    )
    html = page.html()
    assert "Wrote protocol.yaml (version 2.0)." in flashes(html)
    assert "<td>1.0 → 2.0</td>" in html and "wider, by channel" in html
    assert "version 2.0" in html


def test_a_change_that_leaves_the_search_alone_needs_no_version(tmp_path: Path) -> None:
    """A title or a criterion is written as it is, without a log line."""
    page = Page(tmp_path)
    preview = page.post("/protocol/preview", page.form(title="Only the title"))
    html = preview.get_data(True)
    assert (
        'name="version"' not in html
        and "<li>title: &#39;Only the title&#39;</li>" in html
    )
    assert confirm(page, html).status_code == 302
    protocol = load_protocol(page.path)
    assert (protocol.version, protocol.title) == ("1.0", "Only the title")
    assert not (page.out / CHANGES_FILE).exists()


def test_an_invalid_edit_is_not_saved_and_says_where(tmp_path: Path) -> None:
    """The validator's problems sit in the block, the query or the section."""
    page = Page(tmp_path)
    fields = page.form(
        block_terms_1="", year_from="soon", query_blocks_1=[], query_rq_0="RQ9"
    )
    for url in ("/protocol/preview", "/protocol/save"):
        response = page.post(url, fields)
        html = response.get_data(True)
        assert response.status_code == 422
        assert "The protocol would not be valid; nothing was written." in flashes(html)
        block = html[
            html.index('id="block-ai_methods"') : html.index('id="block-decisions"')
        ]
        assert "<li>blocks.ai_methods: " in block
        assert (
            "<li>year_from: "
            in html[html.index("<h2>Filters") : html.index("<h2>Blocks")]
        )
        queries = html[html.index("<h2>Queries") :]
        assert "<li>queries.q2: needs exactly one of" in queries
        assert (
            "<li>queries.q1.rq: &#39;RQ9&#39; is not in research_questions" in queries
        )
        assert 'name="year_from" value="soon"' in html  # the edit is kept on the page
    assert page.text() == EXAMPLE.read_text("utf-8")


def test_renaming_a_block_renames_it_in_its_queries(tmp_path: Path) -> None:
    """The queries follow; the search itself does not change."""
    page = Page(tmp_path)
    preview = page.post("/protocol/preview", page.form(block_name_0="place"))
    html = preview.get_data(True)
    assert "<li>block &#39;setting&#39; renamed to &#39;place&#39;</li>" in html
    assert 'name="version"' not in html  # every source receives the same query
    assert confirm(page, html).status_code == 302
    protocol = load_protocol(page.path)
    assert list(protocol.blocks) == ["place", "ai_methods", "decisions"]
    assert protocol.queries["q1"].blocks == ("place", "ai_methods", "decisions")
    assert protocol.queries["q2"].blocks == ("place", "ai_methods")
    assert "used by q1, q2" in page.html()


def test_removing_a_block_and_a_query(tmp_path: Path) -> None:
    """A block in use cannot go; with its query's tick gone it can."""
    page = Page(tmp_path)
    response = page.post("/protocol/preview", page.form(block_remove_2="1"))
    assert response.status_code == 200  # its tick in q1 goes with it
    assert "<li>block &#39;decisions&#39; removed</li>" in response.get_data(True)
    html = page.post(
        "/protocol/preview", page.form(query_remove_1="1", block_remove_2="1")
    ).get_data(True)
    assert "<li>query &#39;q2&#39; removed</li>" in html
    assert confirm(page, html, reason="one query").status_code == 302
    protocol = load_protocol(page.path)
    assert list(protocol.queries) == ["q1"] and "decisions" not in protocol.blocks
    assert protocol.queries["q1"].blocks == ("setting", "ai_methods")


def test_a_file_changed_on_disk_is_not_overwritten(tmp_path: Path) -> None:
    """Saving is refused and the page shows both versions."""
    page = Page(tmp_path)
    fields = page.form(year_to="2026")
    preview = page.post("/protocol/preview", fields).get_data(True)
    by_hand = page.text().replace("year_from: 2015", "year_from: 2010")
    page.path.write_text(by_hand, "utf-8")
    for response in (
        page.post("/protocol/preview", fields),
        confirm(page, preview, reason="wider"),
    ):
        html = response.get_data(True)
        assert response.status_code == 409
        assert "changed on disk since it was read; nothing was written" in html
        assert "-year_from: 2015" in html and "+year_from: 2010" in html
        assert "<h2>Your edit</h2>" in html and "+year_to: 2026" in html
    assert page.text() == by_hand
    assert 'name="year_from" value="2010"' in page.html()


def test_the_queries_follow_the_form_as_it_is_edited(tmp_path: Path) -> None:
    """The fragment the page fetches: as saved, as edited, or the problems."""
    page = Page(tmp_path)
    assert "<code>(&#34;call center&#34; OR &#34;contact center&#34;" in page.html()
    saved = page.post("/protocol/queries", page.form()).get_data(True)
    assert "As edited" not in saved and "&#34;customer service center&#34;" in saved
    edited = page.post(
        "/protocol/queries", page.form(block_terms_0="help desk")
    ).get_data(True)
    assert "As edited, not saved yet." in edited and "<html" not in edited
    assert "<code>&#34;help desk&#34; AND (" in edited
    broken = page.post("/protocol/queries", page.form(block_terms_0="")).get_data(True)
    assert "cannot be shown" in broken and "blocks.setting: " in broken
    assert page.text() == EXAMPLE.read_text("utf-8")


def test_a_raw_query_is_edited_as_text(tmp_path: Path) -> None:
    """One exact string per source, instead of blocks."""
    page = Page(tmp_path)
    raw = {
        f"query_raw_2__{source}": f"{source} string"
        for source in ("openalex", "semantic_scholar", "arxiv", "gscholar_pop")
    }
    html = page.post("/protocol/preview", page.form(query_id_2="q3", **raw)).get_data(
        True
    )
    assert "<li>query &#39;q3&#39; added: raw strings</li>" in html
    assert confirm(page, html, reason="a raw query").status_code == 302
    assert load_protocol(page.path).queries["q3"].raw["arxiv"] == "arxiv string"
    html = page.html()
    assert 'name="query_raw_2__arxiv" value="arxiv string"' in html
    fields = page.form(query_raw_2__arxiv="all:changed")
    html = page.post("/protocol/preview", fields).get_data(True)
    assert "<li>query &#39;q3&#39;: changed raw</li>" in html


def test_terms_are_counted_only_when_asked(tmp_path: Path) -> None:
    """Opening and editing send nothing; the button counts one saved block."""
    page = Page(tmp_path)
    html = page.html()
    page.post("/protocol/preview", page.form(year_to="2026"))
    assert page.counted == [] and "on OpenAlex</td>" not in html
    fields = posted(html, "count-form")
    response = page.post("/protocol/count", fields, block="setting")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/protocol#block-setting")
    assert [q.query for q in page.counted] == [
        '"call center"',
        '"contact center"',
        '"customer service center"',
    ]
    html = page.html()
    assert html.count("1,234 on OpenAlex") == 3
    page.post("/protocol/count", fields, block="nope")
    assert "the protocol has no block &#39;nope&#39;" in flashes(page.html())


def test_the_criteria_say_how_much_was_decided_under_them(tmp_path: Path) -> None:
    """Decisions and LLM answers made under the criteria as saved."""
    page = Page(tmp_path)
    version = load_protocol(page.path).criteria.version
    entry = {"stage": "title_abstract", "decision": "include"}
    write_corpus(
        page.out,
        [
            {
                "record_id": "t:1",
                "title": "One",
                "screening_history": [{**entry, "criteria_version": version}],
                "llm_screen": {"title_abstract": {"criteria_version": version}},
            },
            {
                "record_id": "t:2",
                "title": "Two",
                "screening_history": [{**entry, "criteria_version": "c-old"}],
                "llm_screen": {"title_abstract": {"criteria_version": version}},
            },
        ],
    )
    assert (
        f"(now {version}): 1 decision and 2 LLM answers were made under the current one"
        in page.html()
    )


def test_a_post_needs_the_form_token(tmp_path: Path) -> None:
    """Another site cannot change the protocol or send its terms."""
    page = Page(tmp_path)
    fields = [f for f in page.form(year_to="2026") if f[0] != "csrf_token"]
    for url in (
        "/protocol/preview",
        "/protocol/save",
        "/protocol/queries",
        "/protocol/count",
    ):
        assert page.post(url, fields).status_code == 400
    assert page.counted == [] and page.text() == EXAMPLE.read_text("utf-8")


def test_a_file_that_cannot_be_edited_says_why(tmp_path: Path) -> None:
    """A protocol broken by hand: the page explains, and saves nothing."""
    page = Page(tmp_path)
    page.path.write_text(page.text() + "unknown_key: 1\n", "utf-8")
    html = page.html()
    assert "cannot be edited here as it is now" in html and "unknown key" in html


@pytest.mark.parametrize(
    "line", ["Only a title", "10.1000/a.b", "10.1000/a.b | A title | 2020"]
)
def test_a_seed_line_reads_back_as_it_was_written(line: str) -> None:
    """A DOI, a title, or the parts around the bars."""
    from papervisor.webui.protocol_form import seed_items, seed_line

    (item,) = seed_items(line, [])
    assert seed_line(item) == line
    kept: Dict[str, Any] = {"doi": "10.1000/a.b"}
    assert seed_items("10.1000/a.b", [kept]) == [kept]  # stays a mapping


# --- after review -------------------------------------------------------------


def test_a_name_given_twice_is_refused_where_it_is(tmp_path: Path) -> None:
    """A second row with a code, block or query of the same name replaces nothing."""
    page = Page(tmp_path)
    fields = page.form(
        rq_code_2="RQ1",
        rq_text_2="Another first question?",
        ec_code_3="EC1",
        ec_text_3="Again",
        block_name_3="setting",
        block_terms_3="other",
        query_id_2="q1",
        query_blocks_2=["0"],
    )
    response = page.post("/protocol/preview", fields)
    html = response.get_data(True)
    assert response.status_code == 422
    for problem in (
        "research_questions: &#39;RQ1&#39; is given twice",
        "criteria.exclude: &#39;EC1&#39; is given twice",
        "blocks.setting: there are 2 with this name",
        "queries.q1: there are 2 with this name",
    ):
        assert f"<li>{problem}</li>" in html
    assert 'value="Another first question?"' in html  # the edit is kept
    assert page.text() == EXAMPLE.read_text("utf-8")


def test_seed_parts_keep_their_place_and_a_bad_year_is_refused(tmp_path: Path) -> None:
    """``DOI | title | year`` by position; a year that is no number is a problem."""
    from papervisor.webui.protocol_form import seed_items, seed_line

    assert seed_items("10.1000/a.b | 1984 | ", []) == [
        {"doi": "10.1000/a.b", "title": "1984"}
    ]
    assert seed_items("10.1000/a.b | | 2020", []) == [
        {"doi": "10.1000/a.b", "year": 2020}
    ]
    assert seed_items("A title | 2020", []) == [{"title": "A title", "year": 2020}]
    assert seed_line({"doi": "10.1000/a.b", "year": 2020}) == "10.1000/a.b |  | 2020"
    assert seed_line({"doi": "10.1000/a.b"}) == "10.1000/a.b"
    page = Page(tmp_path)
    response = page.post("/protocol/preview", page.form(seeds="A title | soon"))
    assert response.status_code == 422
    assert "<li>seeds[0].year: " in response.get_data(True)


def test_an_invalid_edit_shows_its_problems_not_the_saved_queries(
    tmp_path: Path,
) -> None:
    """The fragment in the page gets every problem, wherever it is placed."""
    page = Page(tmp_path)
    html = page.post("/protocol/preview", page.form(block_terms_0="")).get_data(True)
    fragment = html[html.index('id="generated"') : html.index("<h2>Seeds")]
    assert "cannot be shown" in fragment and "<li>blocks.setting: " in fragment
    assert "<code>" not in fragment


def test_counts_are_shown_in_place_and_dropped_once_the_file_changes(
    tmp_path: Path,
) -> None:
    """The script's request gets the counts alone; a saved change hides them."""
    page = Page(tmp_path)
    fields = posted(page.html(), "count-form")
    response = page.client.post(
        "/protocol/count",
        data=MultiDict([*fields, ("block", "setting")]),
        headers={"X-Requested-With": "fetch"},
    )
    fragment = response.get_data(True)
    assert response.status_code == 200 and "<html" not in fragment
    assert fragment.count("1,234 on OpenAlex") == 3
    missing = page.client.post(
        "/protocol/count",
        data=MultiDict([*fields, ("block", "nope")]),
        headers={"X-Requested-With": "fetch"},
    ).get_data(True)
    assert "the protocol has no block" in missing
    assert page.html().count("1,234 on OpenAlex") == 3
    preview = page.post("/protocol/preview", page.form(block_terms_0="help desk"))
    assert confirm(page, preview.get_data(True), reason="narrower").status_code == 302
    assert "on OpenAlex</td>" not in page.html()  # counts of the file as it was


def test_a_change_log_that_cannot_be_read_is_reported(tmp_path: Path) -> None:
    """The page says so, and a new version is not saved over it."""
    page = Page(tmp_path)
    page.out.mkdir()
    (page.out / CHANGES_FILE).write_text("not: a list\n", "utf-8")
    html = page.html()
    assert (
        "The change log cannot be read" in html and "must be a list of changes" in html
    )
    assert "No version has been logged yet" not in html
    preview = page.post("/protocol/preview", page.form(year_to="2026")).get_data(True)
    refused = confirm(page, preview, reason="wider")
    assert refused.status_code == 422
    assert "Nothing was written" in refused.get_data(True)
    assert page.text() == EXAMPLE.read_text("utf-8")


def test_a_new_block_can_be_ticked_in_the_edit_that_adds_it(tmp_path: Path) -> None:
    """Every query offers the new block's row before it has a name."""
    page = Page(tmp_path)
    html = page.html()
    assert html.count('<span class="muted">the new block</span>') == 3
    assert 'name="query_blocks_0" value="3"' in html
    assert "asked === revision" in html  # a late answer does not replace a newer one
