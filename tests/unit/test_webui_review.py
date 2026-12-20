"""The search review pages of the web UI (#61): decide, preview, apply."""

import json
import re
from pathlib import Path
from typing import Any, Dict, Tuple

from flask.testing import FlaskClient

from papervisor.protocol import build_source_queries, load_protocol
from papervisor.searchreview import load_decisions
from papervisor.searchreview.apply import PROTOCOL_COPY
from papervisor.webui import ReviewStore, create_app

from .test_search_review_apply import Reviewed

NAME = "search_review_2026-12-14"


def app_for(tmp_path: Path) -> Tuple[FlaskClient, Reviewed]:
    """A test client on a reviewed copy of the example protocol."""
    reviewed = Reviewed(tmp_path)
    app = create_app(ReviewStore(reviewed.protocol, reviewed.out, "ada"))
    app.config["TESTING"] = True
    return app.test_client(), reviewed


def page(client: FlaskClient, url: str, **query: Any) -> str:
    """The HTML of a page."""
    response = client.get(url, query_string=query)
    assert response.status_code == 200, response.get_data(True)
    return response.get_data(True)


def token(html: str) -> str:
    """The form token on a page."""
    found = re.search(r'name="csrf_token" value="([0-9a-f]+)"', html)
    assert found, "no form on the page"
    return found.group(1)


def save(client: FlaskClient, then: str = "save", **fields: Any) -> Any:
    """Post the decisions form of the review."""
    html = page(client, "/review", name=NAME)
    data: Dict[str, Any] = {"csrf_token": token(html), "name": NAME, "then": then}
    data.update({key.replace("_", "-"): value for key, value in fields.items()})
    return client.post("/review/save", data=data)


def test_the_list_shows_each_review_and_its_decisions(tmp_path: Path) -> None:
    """Newest first, with the counts and whether it was applied."""
    client, _ = app_for(tmp_path)
    html = page(client, "/reviews")
    assert f'href="/review?name={NAME}"' in html
    assert "0 accepted, 0 partly, 0 rejected, 4 pending" in html
    assert "not applied" in html
    assert ">Search review</a>" in page(client, "/")


def test_without_reviews_the_list_says_how_to_ask_for_one(tmp_path: Path) -> None:
    """An empty folder shows the command, not an error."""
    client, reviewed = app_for(tmp_path)
    reviewed.decisions.unlink()
    html = page(client, "/reviews")
    assert "No search review in" in html and "papervisor protocol review" in html
    assert client.get("/review", query_string={"name": NAME}).status_code == 404
    assert (
        client.get("/review", query_string={"name": "../protocol"}).status_code == 404
    )


def test_a_card_per_suggestion_with_a_checkbox_per_term(tmp_path: Path) -> None:
    """Terms are ticked while pending; 'other' has accept and reject only."""
    client, _ = app_for(tmp_path)
    html = page(client, "/review", name=NAME)
    assert html.count('class="card" id="S') == 4
    assert (
        len(re.findall(r'name="term-S1" value="[^"]+" id="[^"]+" checked', html)) == 3
    )
    assert "Add to block <code>setting</code>" in html
    assert "Remove from block <code>ai_methods</code>" in html
    assert "(already in the block)" in html  # Contact Center
    assert 'name="term-S3"' not in html
    assert "papervisor cannot apply this suggestion" in html
    assert 'name="change-S3"' in html and 'name="change-S1"' not in html
    assert "Because." in html


def test_counts_show_per_term_and_query(tmp_path: Path) -> None:
    """With counts in the run, each term's row shows the extra per query."""
    client, reviewed = app_for(tmp_path)
    run_json = reviewed.run_dir / "run.json"
    run = json.loads(run_json.read_text("utf-8"))
    rows = [
        {"query_id": "q1", "term": "call centre", "base": 100, "with_term": 130},
        {"query_id": "q2", "term": "call centre", "base": 40, "with_term": None},
    ]
    for row in rows:
        row["extra"] = None if row["with_term"] is None else 30
    run["counts"] = {"S1": {"rows": rows, "notes": ["'Contact Center' not counted"]}}
    run_json.write_text(json.dumps(run), "utf-8")
    html = page(client, "/review", name=NAME)
    assert "<th>q1</th><th>q2</th>" in html
    assert '<strong>+30</strong> <span class="muted">100 → 130</span>' in html
    assert "<td>?</td>" in html and "not counted</span>" in html
    assert "&#39;Contact Center&#39; not counted" in html


def test_a_suggested_query_shows_its_count(tmp_path: Path) -> None:
    """A suggestion papervisor cannot apply still shows what was counted."""
    client, reviewed = app_for(tmp_path)
    run_json = reviewed.run_dir / "run.json"
    run = json.loads(run_json.read_text("utf-8"))
    counted = {"rows": [], "notes": ["new query: far above"], "new_query": 340000}
    run["counts"] = {"S3": counted}
    run_json.write_text(json.dumps(run), "utf-8")
    html = page(client, "/review", name=NAME)
    assert "As a new query, on OpenAlex: <strong>340,000</strong> results." in html
    assert "new query: far above" in html


def test_saving_writes_the_decisions_and_not_the_protocol(tmp_path: Path) -> None:
    """Some terms of one, all of another, a note and a change made by hand."""
    client, reviewed = app_for(tmp_path)
    before = reviewed.protocol.read_text("utf-8")
    fields: Dict[str, Any] = {
        "decision_S1": "accepted",
        "term_S1": ["call centre", "help desk"],
        "note_S1": "British spelling",
        "decision_S2": "rejected",
        "term_S2": ["optimization"],
        "decision_S3": "accepted",
        "change_S3": "added q3",
    }
    response = save(client, **fields)
    assert response.status_code == 302 and response.location.endswith(
        f"/review?name={NAME}"
    )
    file = load_decisions(reviewed.decisions)
    assert file.entries["S1"].decision == "partial"
    assert file.entries["S1"].accepted_terms == ["call centre", "help desk"]
    assert file.entries["S1"].note == "British spelling"
    assert file.entries["S2"].decision == "rejected"
    assert file.entries["S3"].applied_change == "added q3"
    assert file.entries["S4"].decision == "pending"
    assert reviewed.protocol.read_text("utf-8") == before
    html = page(client, "/review", name=NAME)
    assert (
        "Decisions saved: 1 accepted, 1 partly accepted, 1 rejected, 1 pending." in html
    )
    assert "partly accepted</span>" in html
    assert re.search(r'name="term-S1" value="Contact Center" id="[^"]+"\s+>', html)


def test_a_post_needs_the_form_token(tmp_path: Path) -> None:
    """Another site cannot post decisions or apply them."""
    client, reviewed = app_for(tmp_path)
    data = {"name": NAME, "decision-S1": "accepted", "csrf_token": "wrong"}
    assert client.post("/review/save", data=data).status_code == 400
    assert client.post("/review/apply", data=data).status_code == 400
    assert load_decisions(reviewed.decisions).entries["S1"].decision == "pending"


def test_the_preview_shows_the_change_and_writes_nothing(tmp_path: Path) -> None:
    """Blocks before and after, the new version, the pending ones."""
    client, reviewed = app_for(tmp_path)
    before = reviewed.protocol.read_text("utf-8")
    response = save(
        client, then="preview", decision_S1="accepted", term_S1=["call centre"]
    )
    assert response.location.endswith(f"/review/apply?name={NAME}")
    html = page(client, "/review/apply", name=NAME)
    assert "Nothing has been written yet" in html
    assert '<div class="added">+ call centre</div>' in html
    assert 'name="version" id="version" value="1.1"' in html
    assert "Still pending: S2, S3, S4." in html
    assert "+    - call centre" in html
    assert reviewed.protocol.read_text("utf-8") == before


def test_a_preview_with_nothing_to_apply_goes_back_with_the_reason(
    tmp_path: Path,
) -> None:
    """Nothing accepted: no preview, the review page says why."""
    client, _ = app_for(tmp_path)
    response = client.get("/review/apply", query_string={"name": NAME})
    assert response.status_code == 302
    assert "nothing to apply" in page(client, "/review", name=NAME)


def confirm(client: FlaskClient, **changes: Any) -> Any:
    """Confirm the preview as shown, with ``changes`` to the posted form."""
    html = page(client, "/review/apply", name=NAME)
    plan = re.search(r'name="plan" value="([0-9a-f]+)"', html)
    assert plan
    data = {
        "csrf_token": token(html),
        "name": NAME,
        "plan": plan.group(1),
        "version": "1.1",
    }
    return client.post("/review/apply", data={**data, **changes})


def test_confirming_writes_the_protocol_with_the_version_given(
    tmp_path: Path,
) -> None:
    """The protocol, its copy and the decisions; the page then says applied."""
    client, reviewed = app_for(tmp_path)
    save(client, decision_S1="accepted", term_S1=["call centre"])
    response = confirm(client, version="1.5")
    assert response.status_code == 302
    protocol = load_protocol(reviewed.protocol)
    assert protocol.version == "1.5" and "call centre" in protocol.blocks["setting"]
    assert "# Blocks are named lists of synonyms." in reviewed.protocol.read_text(
        "utf-8"
    )
    assert (reviewed.run_dir / PROTOCOL_COPY).is_file()
    html = page(client, "/review", name=NAME)
    assert "Protocol written as version 1.5." in html
    assert "the protocol went from version 1.0 to 1.5" in html
    assert "preview the change" not in html
    assert re.search(
        r'name="term-S1" value="call centre" id="[^"]+" checked disabled', html
    )
    listing = page(client, "/reviews")
    assert "</code>, version 1.5." in listing  # the server uses the new protocol
    assert "applied: version 1.0 → 1.5" in listing
    again = client.get("/review/apply", query_string={"name": NAME})
    assert again.status_code == 302
    assert "already applied" in page(client, "/review", name=NAME)


def test_a_confirmation_of_another_change_is_shown_again(tmp_path: Path) -> None:
    """Decisions changed after the preview: nothing is written."""
    client, reviewed = app_for(tmp_path)
    save(client, decision_S1="accepted", term_S1=["call centre"])
    before = reviewed.protocol.read_text("utf-8")
    response = confirm(client, plan="0" * 64)
    assert response.status_code == 200
    html = response.get_data(True)
    assert "changed since the preview" in html and "Nothing has been written" in html
    assert reviewed.protocol.read_text("utf-8") == before


def test_a_protocol_changed_since_the_review_cannot_be_applied(
    tmp_path: Path,
) -> None:
    """The page says what changed and offers no preview."""
    client, reviewed = app_for(tmp_path)
    text = reviewed.protocol.read_text("utf-8")
    reviewed.protocol.write_text(text.replace('"1.0"', '"1.4"'), "utf-8")
    html = page(client, "/review", name=NAME)
    assert "The protocol changed since this review was made" in html
    assert "version 1.0 at the review, 1.4 now" in html
    assert "preview the change" not in html
    save(client, decision_S1="accepted")
    assert client.get("/review/apply", query_string={"name": NAME}).status_code == 302


def test_searches_edited_since_their_last_run_are_flagged(tmp_path: Path) -> None:
    """After applying, the pages say the queries no longer match their runs."""
    client, reviewed = app_for(tmp_path)
    queries = build_source_queries(load_protocol(reviewed.protocol), ["openalex"])
    run_dir = reviewed.out / "runs" / "20261201T000000Z"
    run_dir.mkdir(parents=True)
    run = {
        "run_id": run_dir.name,
        "protocol": {"id": "contact_center_ai"},
        "queries": [{**q.to_dict(), "status": "ok", "records": 0} for q in queries],
    }
    (run_dir / "run.json").write_text(json.dumps(run), "utf-8")
    assert "edited since" not in page(client, "/reviews")
    save(client, decision_S1="accepted", term_S1=["call centre"])
    confirm(client)
    html = page(client, "/review", name=NAME)
    assert "2 of the 2 searches run so far" in html and "papervisor search" in html
    assert "edited since" in page(client, "/reviews")
