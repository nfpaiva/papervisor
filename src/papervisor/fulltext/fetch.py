"""Downloading a PDF, and extracting its text.

A download is accepted only if the body starts like a PDF (``%PDF-``,
after any leading whitespace), stays under ``MAX_PDF_BYTES`` and arrives
within ``MAX_DOWNLOAD_SECONDS``; landing pages, login walls, oversized files
and downloads that drag on are refused with a reason.
"""

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, List, Optional, Tuple

import requests
from urllib3.exceptions import HTTPError as StreamError

from .. import __version__

MAX_PDF_BYTES = 100 * 1024 * 1024
TIMEOUT_SECONDS = 30  # to connect, and between two pieces of the body
MAX_DOWNLOAD_SECONDS = 120  # the whole body: a server sending a trickle stops
CHUNK = 64 * 1024
PAGE_BREAK = "\f"  # between two pages of an extracted text, as pdftotext does
HEADERS = {
    "User-Agent": f"papervisor/{__version__}",
    "Accept": "application/pdf,*/*;q=0.8",
}


class NotAPDF(ValueError):
    """A URL did not give a PDF; the message says what it gave."""


def looks_like_pdf(content: bytes) -> bool:
    """Whether bytes start like a PDF file."""
    return content.lstrip()[:5] == b"%PDF-"


@dataclass
class Fetcher:
    """Downloads PDFs, at most one request every ``min_interval`` seconds."""

    session: Any = field(default_factory=requests.Session)
    min_interval: float = 1.0
    max_bytes: int = MAX_PDF_BYTES
    max_seconds: float = MAX_DOWNLOAD_SECONDS
    timeout: float = TIMEOUT_SECONDS
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    _last: Optional[float] = field(default=None, init=False, repr=False)
    _turn: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )

    def pdf(self, url: str) -> bytes:
        """The PDF at ``url``; raise NotAPDF or requests.RequestException.

        The time limit is checked after every read of the socket, and a read
        waits at most ``timeout``: however slowly a server sends, the
        download ends at most that long after ``max_seconds``.
        """
        self._wait()
        started = self.clock()
        with self.session.get(
            url, headers=HEADERS, timeout=self.timeout, stream=True
        ) as response:
            if response.status_code != 200:
                raise NotAPDF(f"HTTP {response.status_code}")
            chunks, size = [], 0
            for chunk in _arriving(response):
                size += len(chunk)
                if size > self.max_bytes:
                    raise NotAPDF(f"larger than {self.max_bytes // 2**20} MB")
                if self.clock() - started > self.max_seconds:
                    raise NotAPDF(f"took longer than {self.max_seconds:.0f} s")
                chunks.append(chunk)
        content = b"".join(chunks)
        if not looks_like_pdf(content):
            kind = response.headers.get("content-type", "unknown type")
            raise NotAPDF(f"not a PDF ({kind.split(';')[0]})")
        return content

    def _wait(self) -> None:
        """Keep requests ``min_interval`` apart, across threads too.

        The web UI shares one Fetcher between requests: each waits its turn
        under the lock, so two never take the same slot.
        """
        with self._turn:
            now = self.clock()
            if self._last is not None and now - self._last < self.min_interval:
                self.sleep(self.min_interval - (now - self._last))
            self._last = self.clock()


def _arriving(response: Any) -> Iterator[bytes]:
    """The body in the pieces it arrives in, without waiting to fill one.

    ``iter_content`` reads until it has a whole ``CHUNK``, which a server
    sending a byte now and then can take days to give; urllib3's ``read1``
    returns whatever one read of the socket brought.
    """
    read1 = getattr(getattr(response, "raw", None), "read1", None)
    if read1 is None:  # urllib3 before 2.3: whole chunks only
        yield from response.iter_content(CHUNK)
        return
    while True:
        try:
            piece = read1(CHUNK, decode_content=True)
        except (StreamError, OSError) as exc:  # requests would have wrapped these
            # e.g. ReadTimeoutError, or ProtocolError for a body cut short;
            # only the type: urllib3's messages can name the host and port
            raise NotAPDF(f"the download broke off ({type(exc).__name__})") from None
        if not piece:
            return
        yield piece


def extract_text(pdf: Path) -> Tuple[str, int]:
    """The text of a PDF and its page count; raise ValueError if unreadable.

    Pages are separated by ``PAGE_BREAK``, so a passage can be traced to
    its page (see :func:`split_pages`).
    """
    from PyPDF2 import PdfReader

    try:
        reader = PdfReader(str(pdf))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:  # PyPDF2 raises many unrelated exception types
        raise ValueError(f"could not read the PDF: {exc}") from exc
    return join_pages(pages), len(pages)


def join_pages(pages: Iterable[str]) -> str:
    """One text from the pages' texts, a ``PAGE_BREAK`` between two.

    A form feed inside a page's own text becomes a line break, so every
    ``PAGE_BREAK`` in the result is a real page boundary. The break starts
    a line of its own, so the text still reads as lines in a browser.
    """
    return ("\n" + PAGE_BREAK).join(
        page.replace(PAGE_BREAK, "\n").rstrip("\n") for page in pages
    )


def split_pages(text: str) -> List[str]:
    """The pages of an extracted text: the first is page 1.

    A text extracted before page breaks were kept comes back as one page.
    """
    return [page.rstrip("\n") for page in text.split(PAGE_BREAK)]
