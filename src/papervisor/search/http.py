"""HTTP access for connectors: spacing between requests, retries, backoff."""

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterator, Mapping, Optional
from urllib.parse import quote, quote_plus

import requests

from .. import __version__

USER_AGENT = f"papervisor/{__version__}"
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
SECRET_PARAMS = frozenset({"api_key", "mailto", "email"})  # email: Unpaywall
SECRET_HEADERS = frozenset({"x-api-key", "authorization"})
# A failed body may come in any of these; UTF-8 also covers ASCII and Latin-1
# for the plain-ASCII keys and addresses sources use.
BODY_ENCODINGS = ("utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")
SECRET_ENV = (
    "OPENALEX_API_KEY",
    "SEMANTIC_SCHOLAR_API_KEY",
    "SERPAPI_API_KEY",
    "PAPERVISOR_CONTACT_EMAIL",
)


class SearchError(RuntimeError):
    """A source could not be queried; the message says why.

    When a response arrived but could not be used (malformed JSON or XML,
    an unexpected shape, arXiv's error entry), ``raw``, ``raw_ext`` and
    ``request`` hold it, so the run can keep it as evidence. ``request``
    follows ``Page.request``: no API keys or contact details.
    """

    def __init__(
        self,
        message: str,
        raw: Optional[bytes] = None,
        raw_ext: str = "",
        request: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Keep the message and, when there is one, the unusable response."""
        super().__init__(message)
        self.raw = raw
        self.raw_ext = raw_ext
        self.request: Dict[str, Any] = dict(request or {})


@contextmanager
def reading(raw: bytes, raw_ext: str, request: Mapping[str, Any]) -> Iterator[None]:
    """Attach a received response to any failure to read it.

    A SearchError raised inside gets the response; malformed JSON or a body
    of an unexpected shape (a list where an object belongs, a missing key)
    becomes a SearchError carrying it, so one bad page fails its query
    instead of the whole run.
    """
    try:
        yield
    except SearchError as exc:
        if exc.raw is None:
            exc.raw, exc.raw_ext, exc.request = raw, raw_ext, dict(request)
        raise
    except (ValueError, TypeError, AttributeError, LookupError) as exc:
        raise SearchError(
            f"response could not be read ({type(exc).__name__}: {exc})",
            raw=raw,
            raw_ext=raw_ext,
            request=request,
        ) from exc


@dataclass
class PoliteClient:
    """GET requests that respect a source's rate limit and retry transient errors.

    Requests are at least ``min_interval`` seconds apart. HTTP 429 and 5xx
    responses, timeouts and connection errors are retried up to
    ``max_retries`` times, waiting ``Retry-After`` when the server sends it,
    otherwise ``backoff * 2**attempt`` seconds (at most ``max_backoff``).
    A wait is kept as the earliest time of the next request, so it also
    holds for the next ``get`` after the attempts ran out, and nothing waits
    when no request follows. A ``Retry-After`` longer than
    ``max_retry_after`` (a quota that resets hours later) ends the attempts
    at once instead of stalling the run, and later calls fail without a
    request until that time has passed.
    Error messages never contain API keys or contact details.
    ``on_retry``, when set, is called before each retry with what went wrong
    and the seconds to wait, so a long wait is not silent.
    ``sleep``, ``clock`` (monotonic) and ``wall_clock`` (Unix time, for
    HTTP-date ``Retry-After`` values) are injectable so tests never wait.
    """

    min_interval: float
    session: Any = field(default_factory=requests.Session)
    max_retries: int = 5
    backoff: float = 2.0
    max_backoff: float = 60.0
    max_retry_after: float = 300.0
    timeout: float = 60.0
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    wall_clock: Callable[[], float] = time.time
    on_retry: Optional[Callable[[str, float], None]] = None
    _last_request: Optional[float] = field(default=None, init=False, repr=False)
    _not_before: float = field(default=float("-inf"), init=False, repr=False)
    _blocked_until: float = field(default=float("-inf"), init=False, repr=False)
    _turn: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    _state: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )

    def get(
        self,
        url: str,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        not_found_ok: bool = False,
    ) -> Any:
        """Return the successful response, or raise SearchError.

        With ``not_found_ok``, an HTTP 404 is returned too (a lookup that
        found nothing), for the caller to check ``status_code``.
        """
        self._check_not_blocked()
        merged = {"User-Agent": USER_AGENT, **(headers or {})}
        secrets = _secrets(params, merged)
        last_problem = ""
        for attempt in range(self.max_retries + 1):
            self._wait_for_slot()
            try:
                response = self.session.get(
                    url, params=params, headers=merged, timeout=self.timeout
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                # The exception text can hold the full URL, key included.
                last_problem = type(exc).__name__
                self._retrying(attempt, last_problem, self._back_off(attempt, None))
                continue
            except requests.RequestException as exc:
                # e.g. InvalidHeader, whose text holds the header (the key).
                raise SearchError(
                    f"request not sent ({type(exc).__name__}): check the API key "
                    "and other settings for this source"
                ) from None
            if response.status_code == 404 and not_found_ok:
                return response
            if response.status_code not in RETRY_STATUSES:
                return self._checked(response, secrets)
            last_problem = f"HTTP {response.status_code}"
            delay = self._back_off(attempt, response.headers)
            self._retrying(attempt, last_problem, delay)
        raise SearchError(
            f"gave up after {self.max_retries + 1} attempts: {last_problem}"
        )

    def _retrying(self, attempt: int, problem: str, delay: float) -> None:
        """Tell ``on_retry`` about a retry; the last attempt has none."""
        if self.on_retry is not None and attempt < self.max_retries:
            self.on_retry(problem, delay)

    def _check_not_blocked(self) -> None:
        """Fail at once while a long server-requested wait is still running."""
        remaining = self._blocked_until - self.clock()
        if remaining > 0:
            raise SearchError(
                f"not retried: the server asked to wait {remaining:.0f} s more "
                "(usage limit reached?); try again later or set an API key"
            )

    def _wait_for_slot(self) -> None:
        """Sleep until the next request is allowed, then claim the slot.

        Threads sharing a client (the web UI's lookups) wait their turn under
        a lock, so two never claim the same slot. A wait is checked again on
        waking: another thread's answer may have asked for a longer pause
        (``Retry-After``) or blocked the client meanwhile.
        """
        with self._turn:
            while True:
                self._check_not_blocked()
                now = self.clock()
                target = self._not_before
                if self._last_request is not None:
                    target = max(target, self._last_request + self.min_interval)
                if target <= now:
                    break
                self.sleep(target - now)
            self._last_request = now

    def _back_off(self, attempt: int, headers: Optional[Mapping[str, str]]) -> float:
        """Set the earliest time of the next request after a failed attempt.

        Returns the wait asked for, in seconds.
        """
        requested = _retry_after(headers, self.wall_clock())
        delay: float
        if requested is None:
            delay = min(self.backoff * 2**attempt, self.max_backoff)
        elif requested > self.max_retry_after:
            with self._state:
                self._blocked_until = max(self._blocked_until, self.clock() + requested)
            raise SearchError(
                f"server asked to wait {requested:.0f} s before retrying "
                "(usage limit reached?); try again later or set an API key"
            )
        else:
            delay = requested
        with self._state:  # threads backing off at once keep the longest wait
            self._not_before = max(self._not_before, self.clock() + delay)
        return delay

    @staticmethod
    def _checked(response: Any, secrets: "frozenset[str]") -> Any:
        """Raise SearchError for a non-retryable error status."""
        if response.status_code >= 400:
            body = _short_body(response, secrets)
            raise SearchError(f"HTTP {response.status_code}: {body}")
        return response


def _secrets(
    params: Optional[Mapping[str, Any]], headers: Mapping[str, str]
) -> "frozenset[str]":
    """Return the secret values in a request: API keys and contact details."""
    values = [v for k, v in (params or {}).items() if k in SECRET_PARAMS]
    values += [v for k, v in headers.items() if k.lower() in SECRET_HEADERS]
    return frozenset(str(v) for v in values if v)


def redact(text: str, secrets: "frozenset[str]") -> str:
    """Replace every secret value in ``text`` with ``***``."""
    for secret in secrets:
        text = text.replace(secret, "***")
    return text


def required(data: Any, key: str, source: str) -> Any:
    """Return ``data[key]``, or raise SearchError if the body lacks it.

    Real answers always have their result list, empty or not; a JSON body
    without it is an error message (a proxy's or the source's), not a
    search that found nothing.
    """
    if not isinstance(data, Mapping) or key not in data:
        raise SearchError(f"{source} sent a response without {key!r}")
    return data[key]


def env_secrets(env: Mapping[str, str]) -> "frozenset[str]":
    """Return the configured API keys and contact details, as sent in URLs too."""
    values = {str(env.get(name, "")).strip() for name in SECRET_ENV} - {""}
    encoded = {f(v, safe="") for v in values for f in (quote, quote_plus)}
    return frozenset(values | encoded)


def redact_bytes(content: bytes, secrets: "frozenset[str]") -> bytes:
    """Replace every secret value in a raw body with ``***``.

    The body's encoding is unknown (it could not be read), so each secret is
    looked for as UTF-8, UTF-16 and UTF-32, and replaced in the same encoding.
    """
    for secret in secrets:
        for encoding in BODY_ENCODINGS:
            content = content.replace(secret.encode(encoding), "***".encode(encoding))
    return content


def redact_request(
    request: Mapping[str, Any], secrets: "frozenset[str]"
) -> Dict[str, Any]:
    """Return a request description with secret values (and keys) replaced."""
    return {
        key: redact(value, secrets) if isinstance(value, str) else value
        for key, value in request.items()
        if key not in SECRET_PARAMS
    }


def _retry_after(headers: Optional[Mapping[str, str]], now: float) -> Optional[float]:
    """Return the ``Retry-After`` delay in seconds: a number or an HTTP-date.

    ``now`` is the current Unix time, to turn a date into a delay.
    """
    if not headers:
        return None
    value = {k.lower(): v for k, v in headers.items()}.get("retry-after", "")
    value = value.strip()
    if not value:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:  # "-0000": HTTP-dates are always UTC
        when = when.replace(tzinfo=timezone.utc)
    return max(when.timestamp() - now, 0.0)


def _short_body(response: Any, secrets: "frozenset[str]", limit: int = 300) -> str:
    """Return the start of a response body, secrets redacted before cutting."""
    text = redact(getattr(response, "text", "") or "", secrets)
    return " ".join(text.split())[:limit]
