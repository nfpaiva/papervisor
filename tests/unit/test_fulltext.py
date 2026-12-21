"""Full texts (#41, part 2): locating, downloading, uploading, extracting."""

import argparse
import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import requests
import yaml

from papervisor.cli import main
from papervisor.fulltext import (
    EXTRACTED,
    NOT_FOUND,
    NOT_RETRIEVED,
    RETRIEVED,
    Fetcher,
    FulltextError,
    Locator,
    NotAPDF,
    Retriever,
    PAGE_BREAK,
    extract_text,
    file_stem,
    join_pages,
    resolve_inside,
    select,
    split_pages,
    with_pdf,
)
from papervisor.fulltext.commands import run_fulltext_command
from papervisor.search.http import SearchError
from papervisor.webui import ReviewStore, create_app


def make_pdf(*texts: str) -> bytes:
    """A PDF with a page per text (one blank page if none; empty = blank)."""
    texts = texts or ("",)
    first_page = 3
    kids = " ".join(f"{first_page + 2 * i} 0 R" for i in range(len(texts)))
    font = first_page + 2 * len(texts)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids.encode(), len(texts)),
    ]
    for number, text in enumerate(texts):
        content = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode() if text else b""
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] "
            b"/Contents %d 0 R /Resources << /Font << /F1 %d 0 R >> >> >>"
            % (first_page + 2 * number + 1, font)
        )
        objects.append(
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    out += b"startxref\n%d\n%%%%EOF\n" % xref
    return out


PDF = make_pdf("Call routing with reinforcement learning")
BLANK = make_pdf()


# --- fakes --------------------------------------------------------------------


class FakeDownload:
    """A streamed response."""

    def __init__(self, body: bytes, status: int = 200, kind: str = "") -> None:
        self.status_code = status
        self.headers = {"content-type": kind or "application/pdf"}
        self.body = body

    def __enter__(self) -> "FakeDownload":
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def iter_content(self, size: int) -> Iterator[bytes]:
        for start in range(0, len(self.body), size):
            yield self.body[start : start + size]


class FakeWeb:
    """URL -> (body, status, content type); anything else is a 404."""

    def __init__(self, pages: Optional[Dict[str, Tuple[bytes, int, str]]] = None):
        self.pages = pages or {}
        self.requested: List[str] = []

    def get(self, url: str, **kwargs: Any) -> FakeDownload:
        self.requested.append(url)
        if url == "https://down.example/x.pdf":
            raise requests.ConnectionError(f"failed: {url}?api_key=SECRET")
        body, status, kind = self.pages.get(url, (b"Not found", 404, "text/html"))
        return FakeDownload(body, status, kind)


class FakeApiResponse:
    """A JSON answer from a lookup API."""

    def __init__(self, data: Any, status: int = 200) -> None:
        self.status_code = status
        self.data = data

    def json(self) -> Any:
        return self.data


class FakeApis:
    """The lookup client: URL prefix -> JSON, or an exception."""

    def __init__(self, answers: Optional[Dict[str, Any]] = None) -> None:
        self.answers = answers or {}
        self.calls: List[Tuple[str, Dict[str, Any], Dict[str, str]]] = []

    def get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        not_found_ok: bool = False,
    ) -> FakeApiResponse:
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        for prefix, answer in self.answers.items():
            if url.startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return FakeApiResponse(answer)
        return FakeApiResponse({}, 404)


def fetcher(web: FakeWeb) -> Fetcher:
    """A fetcher that never waits."""
    return Fetcher(session=web, min_interval=0, sleep=lambda s: None)


def write_review(tmp_path: Path, records: List[Dict[str, Any]]) -> Tuple[Path, Path]:
    """A protocol and a corpus; return (protocol path, out dir)."""
    protocol = tmp_path / "protocol.yaml"
    protocol.write_text(
        yaml.safe_dump(
            {
                "id": "demo",
                "version": "1",
                "sources": ["openalex"],
                "blocks": {"a": ["call center"]},
                "queries": {"q1": {"blocks": ["a"]}},
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    lines = "".join(json.dumps(r) + "\n" for r in records)
    (out / "corpus.jsonl").write_text(lines, encoding="utf-8")
    return protocol, out


def record(
    n: int, decision: Optional[str] = "include", **fields: Any
) -> Dict[str, Any]:
    """Corpus record ``n``, decided at title/abstract."""
    return {
        "record_id": f"doi:10.1000/{n}",
        "doi": f"10.1000/{n}",
        "title": f"Paper {n}",
        "year": 2020,
        "found_by": [{"source": "openalex", "query_id": "q1", "run": "r1"}],
        "snowball": [],
        "aliases": [],
        "screen_decision": decision,
        "screen_stage": "title_abstract" if decision else None,
        **fields,
    }


def corpus(out: Path) -> Dict[str, Dict[str, Any]]:
    """corpus.jsonl by record id."""
    lines = (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
    return {r["record_id"]: r for r in map(json.loads, lines)}


# --- files --------------------------------------------------------------------


def test_file_stems_are_safe_readable_and_unique() -> None:
    """Ids with slashes and colons give distinct, portable file names."""
    first = file_stem("doi:10.1000/ABC.1")
    assert first.startswith("doi_10.1000_abc.1-") and "/" not in first
    assert first == file_stem("doi:10.1000/ABC.1")
    assert first != file_stem("doi:10.1000/abc.1")  # ids differ: names differ
    assert file_stem("t:" + "x" * 300).startswith("t_" + "x" * 50)
    assert len(file_stem("t:" + "x" * 300)) < 80


def test_paths_from_the_corpus_stay_in_the_fulltext_folder(tmp_path: Path) -> None:
    """A path another tool wrote cannot lead out of {out}/fulltext."""
    (tmp_path / "fulltext").mkdir()
    (tmp_path / "fulltext" / "a.pdf").write_bytes(PDF)
    (tmp_path / "corpus.jsonl").write_text("{}")
    assert resolve_inside(tmp_path, "fulltext/a.pdf") == tmp_path / "fulltext" / "a.pdf"
    for bad in ("corpus.jsonl", "fulltext/../corpus.jsonl", "/etc/passwd", None, ""):
        assert resolve_inside(tmp_path, bad) is None, bad
    assert resolve_inside(tmp_path, "fulltext/missing.pdf") is None


# --- locating -----------------------------------------------------------------


def test_candidates_cheapest_first_and_lookups_only_when_needed() -> None:
    """oa link, arXiv, OpenAlex, Semantic Scholar, then the landing page."""
    apis = FakeApis(
        {
            "https://api.openalex.org/": {
                "best_oa_location": {"pdf_url": "https://oa.example/best.pdf"},
                "locations": [{"pdf_url": None}, {"pdf_url": "https://oa.example/2"}],
            },
            "https://api.semanticscholar.org/": {
                "openAccessPdf": {"url": "https://s2.example/p.pdf"}
            },
        }
    )
    env = {"OPENALEX_API_KEY": "k1", "SEMANTIC_SCHOLAR_API_KEY": "k2"}
    item = record(
        1,
        oa_pdf_url="https://oa.example/best.pdf",
        source_ids={"arxiv": "2101.00001"},
        url="https://publisher.example/article/1",
    )
    candidates = Locator(env, apis).candidates(item)
    assert next(candidates) == "https://oa.example/best.pdf"
    assert next(candidates) == "https://arxiv.org/pdf/2101.00001"
    assert apis.calls == []  # nothing looked up while cheaper links remain
    assert list(candidates) == [
        "https://oa.example/2",
        "https://s2.example/p.pdf",
        "https://publisher.example/article/1",
    ]
    openalex, s2 = apis.calls
    assert openalex[0] == "https://api.openalex.org/works/doi:10.1000/1"
    assert openalex[1]["api_key"] == "k1" and s2[2] == {"x-api-key": "k2"}


def test_unpaywall_only_with_a_contact_and_failures_are_noted() -> None:
    """Unpaywall needs a real address; a failed lookup is a note, not a stop."""
    item = record(1)
    apis = FakeApis({"https://api.unpaywall.org/": {}})
    assert list(Locator({}, apis).candidates(item)) == []
    assert not any("unpaywall" in call[0] for call in apis.calls)
    apis = FakeApis(
        {
            "https://api.openalex.org/": SearchError("HTTP 500: boom"),
            "https://api.unpaywall.org/": {
                "best_oa_location": {"url_for_pdf": "https://up.example/a.pdf"},
                "oa_locations": [{"url_for_pdf": "https://up.example/a.pdf"}],
            },
        }
    )
    notes: List[str] = []
    env = {"PAPERVISOR_CONTACT_EMAIL": "me@x.org"}
    found = list(Locator(env, apis, notes).candidates(item))
    assert found == ["https://up.example/a.pdf"]
    assert notes == ["OpenAlex: HTTP 500: boom"]
    unpaywall = next(call for call in apis.calls if "unpaywall" in call[0])
    assert unpaywall[1] == {"email": "me@x.org"}


def test_a_hal_landing_page_is_tried_as_its_document_first() -> None:
    """HAL serves a record's PDF at /document under its landing page."""
    for landing in (
        "https://hal.archives-ouvertes.fr/hal-03753170",
        "https://hal.science/hal-03926082/",
        "https://inria.hal.science/hal-01234567",
    ):
        item = record(1, oa_pdf_url=landing)
        found = list(Locator({}, FakeApis()).candidates(item))
        assert found == [landing.rstrip("/") + "/document", landing], landing
    done = record(1, oa_pdf_url="https://hal.science/hal-03926082/document")
    assert list(Locator({}, FakeApis()).candidates(done)) == [done["oa_pdf_url"]]


def test_arxiv_doi_is_not_looked_up_but_gives_the_arxiv_pdf() -> None:
    """arXiv's own DOI leads straight to arXiv, without DOI lookups."""
    apis = FakeApis()
    item = record(1, doi="10.48550/arXiv.2101.00002")
    assert list(Locator({}, apis).candidates(item)) == [
        "https://arxiv.org/pdf/2101.00002"
    ]
    assert apis.calls == []


# --- fetching and extracting ----------------------------------------------------


def test_fetch_accepts_only_pdfs_under_the_size_cap() -> None:
    """Landing pages, errors and oversized files are refused with a reason."""
    web = FakeWeb(
        {
            "https://a.example/ok": (b"\n " + PDF, 200, "application/octet-stream"),
            "https://a.example/page": (b"<html>login</html>", 200, "text/html"),
            "https://a.example/big": (PDF + b"0" * 2048, 200, "application/pdf"),
        }
    )
    get = fetcher(web)
    assert get.pdf("https://a.example/ok").lstrip().startswith(b"%PDF-")
    with pytest.raises(NotAPDF, match=r"not a PDF \(text/html\)"):
        get.pdf("https://a.example/page")
    with pytest.raises(NotAPDF, match="HTTP 404"):
        get.pdf("https://a.example/missing")
    get.max_bytes = len(PDF) + 100
    with pytest.raises(NotAPDF, match="larger than"):
        get.pdf("https://a.example/big")


def test_a_download_that_drags_on_is_stopped() -> None:
    """A server trickling bytes cannot hold a run or a browser tab for ever."""
    ticks = iter(range(0, 10_000, 50))  # each look at the clock: 50 s later
    slow = PDF + b"0" * (5 * 64 * 1024)
    web = FakeWeb({"https://slow.example/a.pdf": (slow, 200, "application/pdf")})
    get = Fetcher(session=web, min_interval=0, clock=lambda: float(next(ticks)))
    with pytest.raises(NotAPDF, match="took longer than 120 s"):
        get.pdf("https://slow.example/a.pdf")
    assert (
        fetcher(FakeWeb({"https://a.example/ok": (slow, 200, "")})).pdf(
            "https://a.example/ok"
        )
        == slow
    )  # the real clock: the same file in time is fine


class LocalServer:
    """A real HTTP server on localhost, sending a body in a chosen way."""

    def __init__(self, send: Any) -> None:
        import http.server

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (the stdlib's name)
                try:
                    send(self)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client stopped reading

            def log_message(self, *_: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/a.pdf"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def __enter__(self) -> "LocalServer":
        return self

    def __exit__(self, *_: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


def local_fetcher(**kwargs: Any) -> Fetcher:
    """A fetcher with a real session that ignores proxy settings."""
    session = requests.Session()
    session.trust_env = False
    return Fetcher(session=session, min_interval=0, **kwargs)


def test_a_trickling_server_is_stopped_without_waiting_for_a_whole_chunk() -> None:
    """A byte now and then (never 30 s apart) cannot outlast the limit."""

    def trickle(handler: Any) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/pdf")
        handler.end_headers()
        handler.wfile.write(b"%PDF-1.4\n")
        for _ in range(100):  # 5 s in all, far less than one 64 KiB chunk
            handler.wfile.write(b"0")
            handler.wfile.flush()
            time.sleep(0.05)

    with LocalServer(trickle) as server:
        started = time.monotonic()
        with pytest.raises(NotAPDF, match="took longer than"):
            local_fetcher(max_seconds=0.5).pdf(server.url)
        assert time.monotonic() - started < 2.5


@pytest.mark.parametrize("framing", ["length", "chunked", "gzip"])
def test_a_real_download_arrives_whole(framing: str) -> None:
    """Reading as the body arrives keeps every byte, however it is framed."""
    import gzip

    body = PDF + b"%" * (200 * 1024)

    def send(handler: Any) -> None:
        payload = gzip.compress(body) if framing == "gzip" else body
        handler.send_response(200)
        handler.send_header("Content-Type", "application/pdf")
        if framing == "gzip":
            handler.send_header("Content-Encoding", "gzip")
        if framing == "chunked":
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            for start in range(0, len(payload), 50_000):
                piece = payload[start : start + 50_000]
                handler.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
            handler.wfile.write(b"0\r\n\r\n")
            return
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    with LocalServer(send) as server:
        assert local_fetcher().pdf(server.url) == body


@pytest.mark.parametrize("fault", ["cut short", "bad chunk", "stalls"])
def test_a_broken_download_is_a_failed_link(fault: str) -> None:
    """Errors reading the body end this link only, so the next is tried."""

    def send(handler: Any) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/pdf")
        if fault == "bad chunk":
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            handler.wfile.write(b"%x\r\n%s\r\nnot-a-length\r\n" % (len(PDF), PDF))
        elif fault == "cut short":
            handler.send_header("Content-Length", str(len(PDF) + 10_000))
            handler.end_headers()
            handler.wfile.write(PDF)  # then the connection closes
        else:
            handler.send_header("Content-Length", str(len(PDF) + 10_000))
            handler.end_headers()
            handler.wfile.write(PDF)
            handler.wfile.flush()
            time.sleep(2)  # longer than the read timeout
        handler.close_connection = True

    with LocalServer(send) as server:
        with pytest.raises(NotAPDF, match=r"the download broke off \(\w+\)"):
            local_fetcher(timeout=0.3).pdf(server.url)


def test_fetches_are_spaced() -> None:
    """Two downloads in a row wait for the interval."""
    waits: List[float] = []
    now = [0.0]

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    get = Fetcher(
        session=FakeWeb({"https://a.example/ok": (PDF, 200, "")}),
        min_interval=1.0,
        sleep=sleep,
        clock=lambda: now[0],
    )
    get.pdf("https://a.example/ok")
    now[0] += 0.4
    get.pdf("https://a.example/ok")
    assert waits == [pytest.approx(0.6)]


def test_threads_sharing_a_fetcher_take_turns() -> None:
    """The web UI's requests share one Fetcher: no two take the same slot."""
    now = [0.0]

    def clock() -> float:
        time.sleep(0.001)  # let the other threads in
        return now[0]

    def sleep(seconds: float) -> None:
        time.sleep(0.001)
        now[0] += seconds  # only waiting moves this clock

    get = Fetcher(
        session=FakeWeb({"https://a.example/ok": (PDF, 200, "")}),
        min_interval=1.0,
        sleep=sleep,
        clock=clock,
    )
    start = threading.Barrier(4)

    def download() -> None:
        start.wait()
        get.pdf("https://a.example/ok")

    threads = [threading.Thread(target=download) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert now[0] == pytest.approx(3.0)  # each after the first waited its second


def test_text_is_extracted(tmp_path: Path) -> None:
    """The text and page count of a PDF; an unreadable file is an error."""
    path = tmp_path / "a.pdf"
    path.write_bytes(PDF)
    text, pages = extract_text(path)
    assert "reinforcement learning" in text and pages == 1
    path.write_bytes(b"%PDF-1.4 truncated")
    with pytest.raises(ValueError, match="could not read the PDF"):
        extract_text(path)


def test_pages_are_marked_in_the_text(tmp_path: Path) -> None:
    """A page break between two pages: each passage can be traced to its page."""
    path = tmp_path / "a.pdf"
    path.write_bytes(make_pdf("Methods here", "", "Results there"))
    text, pages = extract_text(path)
    assert pages == 3 and text.count(PAGE_BREAK) == 2
    found = split_pages(text)
    assert "Methods here" in found[0] and found[1] == ""
    assert "Results there" in found[2]
    path.write_bytes(make_pdf())
    text, pages = extract_text(path)
    assert pages == 1 and not text.strip()


def test_page_breaks_are_only_between_pages() -> None:
    """A form feed in a page's own text is no break; old texts are one page."""
    text = join_pages(["one\fstill one\n\n", "two"])
    assert text == "one\nstill one\n" + PAGE_BREAK + "two"
    assert split_pages(text) == ["one\nstill one", "two"]
    assert split_pages("no breaks\n\nat all") == ["no breaks\n\nat all"]


# --- retrieving a record ----------------------------------------------------------


def retriever(out: Path, web: FakeWeb, apis: Optional[FakeApis] = None) -> Retriever:
    """A retriever over fakes, with no keys."""
    return Retriever(out, "demo", {}, Locator({}, apis or FakeApis()), fetcher(web))


def test_fetch_tries_links_until_a_pdf_and_records_it(tmp_path: Path) -> None:
    """Files saved under the record's stem, fields set, PRISMA recomputed."""
    item = record(
        1,
        oa_pdf_url="https://oa.example/landing",
        url="https://publisher.example/a.pdf",
    )
    _, out = write_review(tmp_path, [item])
    web = FakeWeb({"https://publisher.example/a.pdf": (PDF, 200, "")})
    outcome = retriever(out, web).fetch(item)
    assert outcome.status == EXTRACTED and outcome.pages == 1
    assert outcome.tried == [
        "https://oa.example/landing",
        "https://publisher.example/a.pdf",
    ]
    saved = corpus(out)["doi:10.1000/1"]
    stem = file_stem("doi:10.1000/1")
    assert saved["fulltext_status"] == EXTRACTED
    assert saved["fulltext_path"] == f"fulltext/{stem}.pdf"
    assert saved["fulltext_text_path"] == f"fulltext/{stem}.txt"
    assert saved["fulltext_source"] == "https://publisher.example/a.pdf"
    assert saved["fulltext_error"] is None and saved["fulltext_at"]
    assert saved["fulltext_pages"] == 1
    assert (out / saved["fulltext_path"]).read_bytes() == PDF
    assert "reinforcement" in (out / saved["fulltext_text_path"]).read_text()
    prisma = json.loads((out / "prisma.json").read_text())
    assert prisma["eligibility"]["reports_not_retrieved"] == 0


def test_no_link_is_not_found_and_failed_links_are_not_retrieved(
    tmp_path: Path,
) -> None:
    """Both leave PRISMA's flow; errors name the links but not their secrets."""
    bare, linked = record(1), record(2, oa_pdf_url="https://down.example/x.pdf")
    _, out = write_review(tmp_path, [bare, linked])
    get = retriever(out, FakeWeb())
    assert get.fetch(bare).status == NOT_FOUND
    failed = get.fetch(linked)
    assert failed.status == NOT_RETRIEVED
    assert failed.error == "https://down.example/x.pdf: ConnectionError"
    saved = corpus(out)
    assert saved["doi:10.1000/1"]["fulltext_status"] == NOT_FOUND
    assert "SECRET" not in (out / "corpus.jsonl").read_text()
    prisma = json.loads((out / "prisma.json").read_text())
    assert prisma["eligibility"]["reports_not_retrieved"] == 2


def test_a_failed_retry_keeps_the_pdf_already_there(tmp_path: Path) -> None:
    """Looking again and finding nothing does not lose the earlier PDF."""
    item = record(1, url="https://publisher.example/a.pdf")
    _, out = write_review(tmp_path, [item])
    retriever(out, FakeWeb({item["url"]: (PDF, 200, "")})).fetch(item)
    kept = corpus(out)["doi:10.1000/1"]
    outcome = retriever(out, FakeWeb()).fetch(kept)
    assert outcome.status == NOT_RETRIEVED
    assert corpus(out)["doi:10.1000/1"]["fulltext_status"] == EXTRACTED


def test_a_failed_fetch_keeps_an_upload_made_meanwhile(tmp_path: Path) -> None:
    """The failure is judged on the record as it is when written, not as read."""
    item = record(1, url="https://down.example/a.pdf")
    _, out = write_review(tmp_path, [item])
    retriever(out, FakeWeb()).from_upload(item, PDF)  # while the fetch runs
    outcome = retriever(out, FakeWeb()).fetch(item)  # item: read before upload
    assert outcome.status == NOT_RETRIEVED
    saved = corpus(out)["doi:10.1000/1"]
    assert saved["fulltext_status"] == EXTRACTED
    assert saved["fulltext_source"] == "upload" and saved["fulltext_error"] is None


def test_an_unreadable_pdf_is_skipped_and_never_replaces_a_good_one(
    tmp_path: Path,
) -> None:
    """The next link is tried; with none left, the earlier PDF and text stay."""
    broken = b"%PDF-1.4 truncated"
    item = record(
        1, oa_pdf_url="https://oa.example/b.pdf", url="https://pub.example/a.pdf"
    )
    _, out = write_review(tmp_path, [item])
    web = FakeWeb(
        {
            "https://oa.example/b.pdf": (broken, 200, ""),
            "https://pub.example/a.pdf": (PDF, 200, ""),
        }
    )
    outcome = retriever(out, web).fetch(item)
    assert outcome.status == EXTRACTED
    assert outcome.source == "https://pub.example/a.pdf"
    saved = corpus(out)["doi:10.1000/1"]
    only_broken = FakeWeb({"https://pub.example/a.pdf": (broken, 200, "")})
    failed = retriever(out, only_broken).fetch(record(1, url=item["url"]))
    assert failed.status == NOT_RETRIEVED and "unreadable PDF" in (failed.error or "")
    with pytest.raises(FulltextError, match="unreadable PDF"):
        retriever(out, FakeWeb()).from_upload(item, broken)
    assert corpus(out)["doi:10.1000/1"] == saved
    assert (out / saved["fulltext_path"]).read_bytes() == PDF
    assert "reinforcement" in (out / saved["fulltext_text_path"]).read_text()
    assert not list((out / "fulltext").glob(".staged-*"))


def test_a_scan_replaces_the_text_of_an_earlier_pdf(tmp_path: Path) -> None:
    """The PDF and its text always go together: no stale text is left."""
    item = record(1)
    _, out = write_review(tmp_path, [item])
    get = retriever(out, FakeWeb())
    first = get.from_upload(item, PDF)
    text = out / corpus(out)["doi:10.1000/1"]["fulltext_text_path"]
    assert first.status == EXTRACTED and text.exists()
    assert get.from_upload(item, BLANK).status == RETRIEVED
    saved = corpus(out)["doi:10.1000/1"]
    assert saved["fulltext_text_path"] is None and not text.exists()
    assert (out / saved["fulltext_path"]).read_bytes() == BLANK
    assert not list((out / "fulltext").glob(".staged-*"))


def test_a_failed_save_puts_the_earlier_pdf_and_text_back(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """If the corpus cannot be written, the files go back to match it."""
    item = record(1)
    _, out = write_review(tmp_path, [item])
    get = retriever(out, FakeWeb())
    get.from_upload(item, PDF)
    saved = corpus(out)["doi:10.1000/1"]

    def disk_full(*_: Any) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr("papervisor.dedupe.corpus.atomic_write", disk_full)
    with pytest.raises(OSError, match="No space"):
        get.from_upload(item, BLANK)
    assert corpus(out)["doi:10.1000/1"] == saved
    assert (out / saved["fulltext_path"]).read_bytes() == PDF
    assert "reinforcement" in (out / saved["fulltext_text_path"]).read_text()
    assert not list((out / "fulltext").glob(".staged-*"))


def test_a_pdf_being_replaced_can_always_be_read(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The web UI never finds the published PDF or text missing mid-save."""
    item = record(1)
    _, out = write_review(tmp_path, [item])
    get = retriever(out, FakeWeb())
    get.from_upload(item, PDF)
    saved = corpus(out)["doi:10.1000/1"]
    published = [out / saved["fulltext_path"], out / saved["fulltext_text_path"]]
    seen: List[bool] = []
    real_replace = os.replace

    def watched(src: Any, dst: Any) -> None:
        seen.append(all(path.exists() for path in published))
        real_replace(src, dst)
        seen.append(all(path.exists() for path in published))

    monkeypatch.setattr(os, "replace", watched)
    other = make_pdf("Workforce scheduling for contact centres")
    assert get.from_upload(item, other).status == EXTRACTED
    assert seen and all(seen)
    assert published[0].read_bytes() == other
    assert "Workforce" in published[1].read_text()
    assert not list((out / "fulltext").glob(".staged-*"))


def old_extraction(out: Path, item: Dict[str, Any], pdf: bytes) -> Dict[str, Any]:
    """Record ``item`` as extracted before pages were marked; return it."""
    get = retriever(out, FakeWeb())
    get.from_upload(item, pdf, source="https://publisher.example/a.pdf")
    saved = corpus(out)[item["record_id"]]
    text = out / saved["fulltext_text_path"]
    text.write_text(text.read_text().replace(PAGE_BREAK, "\n"), encoding="utf-8")
    del saved["fulltext_pages"]
    records = {**corpus(out), item["record_id"]: saved}.values()
    lines = "".join(json.dumps(r) + "\n" for r in records)
    (out / "corpus.jsonl").write_text(lines, encoding="utf-8")
    return saved


def test_reextract_marks_the_pages_of_an_old_text(tmp_path: Path) -> None:
    """The text is extracted again from the PDF there; nothing is downloaded."""
    pdf = make_pdf("Page one", "Page two")
    _, out = write_review(tmp_path, [record(1)])
    old = old_extraction(out, record(1), pdf)
    web = FakeWeb()
    outcome = retriever(out, web).reextract(old)
    assert outcome.status == EXTRACTED and outcome.pages == 2
    assert web.requested == []
    saved = corpus(out)["doi:10.1000/1"]
    assert saved["fulltext_pages"] == 2
    assert saved["fulltext_source"] == "https://publisher.example/a.pdf"
    assert (out / saved["fulltext_path"]).read_bytes() == pdf
    pages = split_pages((out / saved["fulltext_text_path"]).read_text())
    assert ["Page one" in pages[0], "Page two" in pages[1]] == [True, True]
    assert not list((out / "fulltext").glob(".staged-*"))


def test_reextract_reads_the_pdf_there_now(tmp_path: Path) -> None:
    """A record read before an upload gets the uploaded PDF's text."""
    _, out = write_review(tmp_path, [record(1)])
    stale = old_extraction(out, record(1), make_pdf("Old"))
    get = retriever(out, FakeWeb())
    get.from_upload(stale, make_pdf("New one", "New two"))
    outcome = get.reextract(stale)  # stale: read before the upload
    saved = corpus(out)["doi:10.1000/1"]
    assert outcome.pages == 2 and saved["fulltext_source"] == "upload"
    assert "New two" in split_pages((out / saved["fulltext_text_path"]).read_text())[1]


def test_reextract_leaves_a_pdf_replaced_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If an upload changes the PDF while its text is extracted, nothing changes."""
    _, out = write_review(tmp_path, [record(1), record(2)])
    old = old_extraction(out, record(1), make_pdf("Old"))
    get = retriever(out, FakeWeb())
    stage = Retriever._stage

    def upload_meanwhile(self: Retriever, content: bytes, source: Any) -> Any:
        staged = stage(self, content, source)
        monkeypatch.setattr(Retriever, "_stage", stage)
        get.from_upload(old, PDF)  # in the web UI, after the PDF was read
        return staged

    monkeypatch.setattr(Retriever, "_stage", upload_meanwhile)
    with pytest.raises(FulltextError, match="changed meanwhile"):
        get.reextract(old)
    after_upload = corpus(out)["doi:10.1000/1"]
    assert after_upload["fulltext_source"] == "upload"
    assert (out / after_upload["fulltext_path"]).read_bytes() == PDF
    assert "reinforcement" in (out / after_upload["fulltext_text_path"]).read_text()
    assert not list((out / "fulltext").glob(".staged-*"))
    with pytest.raises(FulltextError, match="no PDF"):
        get.reextract(record(2))


def test_an_upload_over_the_size_cap_is_refused(tmp_path: Path) -> None:
    """Uploads have the same cap as downloads."""
    item = record(1)
    _, out = write_review(tmp_path, [item])
    get = retriever(out, FakeWeb())
    get.fetcher.max_bytes = len(PDF) - 1
    with pytest.raises(FulltextError, match="larger than"):
        get.from_upload(item, PDF)
    assert "fulltext_status" not in corpus(out)["doi:10.1000/1"]


def test_lookup_notes_hide_keys_and_contact_even_url_encoded() -> None:
    """An error that echoes the request URL does not reveal what was sent."""
    echoed = "HTTP 500 for https://api.example/x?email=me%40x.org&api_key=k%2Bey%2F1"
    apis = FakeApis(
        {
            "https://api.openalex.org/": SearchError(echoed),
            "https://api.semanticscholar.org/": SearchError("key k+ey/1 refused"),
        }
    )
    env = {"OPENALEX_API_KEY": "k+ey/1", "PAPERVISOR_CONTACT_EMAIL": "me@x.org"}
    locator = Locator(env, apis)
    list(locator.candidates(record(1)))
    notes = " ".join(locator.notes)
    assert "OpenAlex" in notes and "Semantic Scholar" in notes
    for secret in ("me%40x.org", "me@x.org", "k%2Bey%2F1", "k+ey/1"):
        assert secret not in notes


def test_each_lookup_service_has_its_own_client() -> None:
    """One service's rate limit or Retry-After does not hold up the others."""
    clients = list(Locator({}).clients.values())
    assert len(clients) == 3 and len({id(c) for c in clients}) == 3
    shared = FakeApis()
    assert all(c is shared for c in Locator({}, shared).clients.values())


def test_uploads_and_links_must_be_pdfs(tmp_path: Path) -> None:
    """A scan without text is kept as 'retrieved'; non-PDFs are refused."""
    item = record(1)
    _, out = write_review(tmp_path, [item])
    get = retriever(out, FakeWeb({"https://a.example/page": (b"<html>", 200, "")}))
    with pytest.raises(FulltextError, match="not a PDF"):
        get.from_upload(item, b"<html>")
    with pytest.raises(FulltextError, match="https://a.example/page: not a PDF"):
        get.from_url(item, "https://a.example/page")
    with pytest.raises(FulltextError, match="http:// or https://"):
        get.from_url(item, "file:///etc/passwd")
    assert "fulltext_status" not in corpus(out)["doi:10.1000/1"]
    scan = get.from_upload(item, BLANK)
    assert scan.status == RETRIEVED and "no text" in (scan.error or "")
    saved = corpus(out)["doi:10.1000/1"]
    assert saved["fulltext_source"] == "upload" and saved["fulltext_text_path"] is None


def test_select_sought_records_without_a_pdf(tmp_path: Path) -> None:
    """Sought = included or borderline at title/abstract; ids may be aliases."""
    (tmp_path / "fulltext").mkdir()
    (tmp_path / "fulltext" / "a.pdf").write_bytes(PDF)
    records = [
        record(1),
        record(2, "borderline"),
        record(3, "exclude"),
        record(4, None),
        record(5, fulltext_path="fulltext/a.pdf", fulltext_status=EXTRACTED),
        record(6, fulltext_status=NOT_FOUND),
        record(7, None, aliases=["t:old7"]),
    ]
    ids = lambda chosen: [r["record_id"][-1] for r in chosen]  # noqa: E731
    assert ids(select(records, out_dir=tmp_path)) == ["1", "2"]
    assert ids(select(records, retry=True, out_dir=tmp_path)) == ["1", "2", "6"]
    assert ids(select(records, "all", out_dir=tmp_path)) == ["1", "2", "3", "4", "7"]
    assert ids(select(records, record_ids=["t:old7", "doi:10.1000/5"])) == ["7", "5"]
    assert ids(select(records, record_ids=["t:old7", "doi:10.1000/7"])) == ["7"]
    with pytest.raises(FulltextError, match="doi:nope"):
        select(records, record_ids=["doi:nope"])


# --- the command ------------------------------------------------------------------


def test_cli_fetches_sought_records(tmp_path: Path, capsys: Any) -> None:
    """Each record is reported; a summary counts the statuses."""
    item = record(1, url="https://publisher.example/a.pdf")
    protocol, out = write_review(tmp_path, [item, record(2), record(3, "exclude")])
    web = FakeWeb({item["url"]: (PDF, 200, "")})
    args = argparse.Namespace(
        protocol=str(protocol),
        out=str(out),
        select="sought",
        record=[],
        retry=False,
        reextract=False,
        dry_run=False,
    )
    code = run_fulltext_command(args, lambda o, pid: retriever(o, web))
    printed = capsys.readouterr().out
    assert code == 0
    assert "2 record(s) to fetch" in printed
    assert "Done: 1 extracted, 1 not_found." in printed
    assert corpus(out)["doi:10.1000/1"]["fulltext_status"] == EXTRACTED


def test_cli_fails_when_an_attempt_fails(tmp_path: Path, capsys: Any) -> None:
    """Scripts can tell: a record that errors makes the exit code nonzero."""

    class Gone(Retriever):
        def fetch(self, record: Any) -> Any:
            raise FulltextError("record_id 'doi:10.1000/1' is not in the corpus")

    protocol, out = write_review(tmp_path, [record(1)])
    args = argparse.Namespace(
        protocol=str(protocol),
        out=str(out),
        select="sought",
        record=[],
        retry=False,
        reextract=False,
        dry_run=False,
    )
    make = lambda o, pid: Gone(o, pid, {}, Locator({}, FakeApis()))  # noqa: E731
    assert run_fulltext_command(args, make) == 1
    assert "Done: 1 error." in capsys.readouterr().out


def test_cli_dry_run_lists_and_downloads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """`papervisor fulltext --dry-run` names the records and stops."""
    protocol, out = write_review(tmp_path, [record(1), record(2, "exclude")])
    argv = ["papervisor", "fulltext", "--protocol", str(protocol), "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv + ["--dry-run"])
    with pytest.raises(SystemExit) as exited:
        main()
    printed = capsys.readouterr().out
    assert exited.value.code == 0
    assert "1 record(s)" in printed and "doi:10.1000/1  Paper 1" in printed
    assert not (out / "fulltext").exists()
    monkeypatch.setattr(sys, "argv", argv + ["--record", "doi:nope"])
    with pytest.raises(SystemExit) as exited:
        main()
    assert exited.value.code == 1 and "doi:nope" in capsys.readouterr().err


def test_cli_reextract_takes_the_records_with_a_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """`--reextract` extracts every PDF there again, or the named ones."""
    protocol, out = write_review(tmp_path, [record(1)])
    old_extraction(out, record(1), make_pdf("A", "B"))
    records = list(corpus(out).values()) + [record(2), record(3, "exclude")]
    (out / "corpus.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
    )
    assert [r["record_id"] for r in with_pdf(records, out)] == ["doi:10.1000/1"]
    with pytest.raises(FulltextError, match="no PDF to extract: doi:10.1000/2"):
        with_pdf(records, out, ["doi:10.1000/2"])
    argv = ["papervisor", "fulltext", "--protocol", str(protocol), "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv + ["--reextract", "--dry-run"])
    with pytest.raises(SystemExit) as exited:
        main()
    printed = capsys.readouterr().out
    assert exited.value.code == 0 and "1 PDF(s) to extract again" in printed
    assert "Nothing was changed (dry run)." in printed
    assert "fulltext_pages" not in corpus(out)["doi:10.1000/1"]
    monkeypatch.setattr(sys, "argv", argv + ["--reextract"])
    with pytest.raises(SystemExit) as exited:
        main()
    printed = capsys.readouterr().out
    assert exited.value.code == 0 and "Done: 1 extracted." in printed
    assert "upload a file" not in printed
    assert corpus(out)["doi:10.1000/1"]["fulltext_pages"] == 2


# --- the web UI -------------------------------------------------------------------


def web_app(tmp_path: Path, records: List[Dict[str, Any]], web: FakeWeb) -> Any:
    """A test client whose full-text actions use the fakes."""
    protocol, out = write_review(tmp_path, records)
    store = ReviewStore(protocol, out)
    app = create_app(store, retriever=retriever(out, web))
    app.config["TESTING"] = True
    return app.test_client(), out


def form(client: Any, record_id: str) -> Dict[str, str]:
    """The token and id every full-text form sends."""
    html = client.get("/record", query_string={"id": record_id}).get_data(True)
    token = html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    return {"csrf_token": token, "id": record_id}


def test_web_upload_opens_full_text_screening(tmp_path: Path) -> None:
    """An uploaded PDF is saved, extracted and served; full text opens."""
    client, out = web_app(tmp_path, [record(1)], FakeWeb())
    page = client.get("/record?id=doi:10.1000/1").get_data(True)
    assert "not fetched yet" in page and page.count('name="stage"') == 1
    data = {**form(client, "doi:10.1000/1"), "pdf": (io.BytesIO(PDF), "a.pdf")}
    response = client.post(
        "/fulltext/upload", data=data, content_type="multipart/form-data"
    )
    assert response.status_code == 302
    page = client.get(response.headers["Location"]).get_data(True)
    assert "Full text saved" in page and "PDF and text" in page
    assert page.count('name="stage"') == 2  # full-text decisions open
    pdf = client.get("/fulltext/pdf?id=doi:10.1000/1")
    assert pdf.status_code == 200 and pdf.data == PDF
    assert pdf.mimetype == "application/pdf"
    text = client.get("/fulltext/text?id=doi:10.1000/1")
    assert b"reinforcement learning" in text.data
    assert text.headers["Content-Type"] == "text/plain; charset=utf-8"
    assert corpus(out)["doi:10.1000/1"]["fulltext_pages"] == 1
    assert "text extracted (1 page)." in page  # not "1 pages" (#89)


def test_web_fetch_and_link_report_what_happened(tmp_path: Path) -> None:
    """Find-and-download and download-from-link say what they did."""
    web = FakeWeb({"https://given.example/p.pdf": (PDF, 200, "")})
    client, out = web_app(tmp_path, [record(1)], web)
    missing = client.post("/fulltext/fetch", data=form(client, "doi:10.1000/1"))
    page = client.get(missing.headers["Location"]).get_data(True)
    assert "No PDF found (0 links tried)" in page
    assert corpus(out)["doi:10.1000/1"]["fulltext_status"] == NOT_FOUND
    bad = {**form(client, "doi:10.1000/1"), "url": "https://given.example/nope"}
    page = client.get(client.post("/fulltext/url", data=bad).headers["Location"])
    assert "Not saved: https://given.example/nope: HTTP 404" in page.get_data(True)
    good = {**form(client, "doi:10.1000/1"), "url": "https://given.example/p.pdf"}
    client.post("/fulltext/url", data=good)
    saved = corpus(out)["doi:10.1000/1"]
    assert saved["fulltext_status"] == EXTRACTED
    assert saved["fulltext_source"] == "https://given.example/p.pdf"


def test_web_full_text_refuses_bad_requests(tmp_path: Path) -> None:
    """No token, no file, or a corpus path out of the folder: nothing served."""
    escaping = record(2, fulltext_path="../corpus.jsonl", fulltext_text_path="x")
    client, out = web_app(tmp_path, [record(1), escaping], FakeWeb())
    forged = client.post("/fulltext/fetch", data={"id": "doi:10.1000/1"})
    assert forged.status_code == 400
    empty = client.post(
        "/fulltext/upload",
        data=form(client, "doi:10.1000/1"),
        content_type="multipart/form-data",
    )
    assert "Choose a PDF" in client.get(empty.headers["Location"]).get_data(True)
    assert client.get("/fulltext/pdf?id=doi:10.1000/2").status_code == 404
    assert client.get("/fulltext/text?id=doi:10.1000/1").status_code == 404
    assert client.get("/fulltext/pdf?id=doi:nope").status_code == 404


def test_the_tutorial_stand_in_pdf_extracts(tmp_path: Path) -> None:
    """examples/fulltext/stand-in.pdf, for the tutorial's upload step (#88)."""
    from papervisor.fulltext.fetch import extract_text

    stand_in = Path(__file__).resolve().parents[2] / "examples/fulltext/stand-in.pdf"
    text, pages = extract_text(stand_in)
    assert pages == 2
    assert "not the text of any real paper" in text
    assert "machine learning to route incoming calls" in text
