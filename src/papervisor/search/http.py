"""HTTP access for connectors: spacing between requests, retries, backoff."""

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional

import requests

from .. import __version__

USER_AGENT = f"papervisor/{__version__}"
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
SECRET_PARAMS = frozenset({"api_key", "mailto"})
SECRET_HEADERS = frozenset({"x-api-key", "authorization"})


class SearchError(RuntimeError):
    """A source could not be queried; the message says why."""


@dataclass
class PoliteClient:
    """GET requests that respect a source's rate limit and retry transient errors.

    Requests are at least ``min_interval`` seconds apart. HTTP 429 and 5xx
    responses, timeouts and connection errors are retried up to
    ``max_retries`` times, waiting ``Retry-After`` when the server sends it,
    otherwise ``backoff * 2**attempt`` seconds (at most ``max_backoff``).
    A ``Retry-After`` longer than ``max_retry_after`` (a quota that resets
    hours later) ends the attempts at once instead of stalling the run.
    Error messages never contain API keys or contact details.
    ``sleep`` and ``clock`` are injectable so tests never wait.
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
    _last_request: Optional[float] = field(default=None, init=False, repr=False)

    def get(
        self,
        url: str,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Any:
        """Return the successful response, or raise SearchError."""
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
                self._back_off(attempt, None)
                continue
            if response.status_code not in RETRY_STATUSES:
                return self._checked(response, secrets)
            last_problem = f"HTTP {response.status_code}"
            self._back_off(attempt, response.headers)
        raise SearchError(
            f"gave up after {self.max_retries + 1} attempts: {last_problem}"
        )

    def _wait_for_slot(self) -> None:
        """Sleep until ``min_interval`` has passed since the previous request."""
        now = self.clock()
        if self._last_request is not None:
            remaining = self.min_interval - (now - self._last_request)
            if remaining > 0:
                self.sleep(remaining)
                now = self.clock()
        self._last_request = now

    def _back_off(self, attempt: int, headers: Optional[Mapping[str, str]]) -> None:
        """Wait before the next attempt, unless no attempt is left."""
        if attempt >= self.max_retries:
            return
        requested = _retry_after(headers)
        if requested is None:
            self.sleep(min(self.backoff * 2**attempt, self.max_backoff))
        elif requested > self.max_retry_after:
            raise SearchError(
                f"server asked to wait {requested:.0f} s before retrying "
                "(usage limit reached?); try again later or set an API key"
            )
        else:
            self.sleep(requested)

    @staticmethod
    def _checked(response: Any, secrets: "frozenset[str]") -> Any:
        """Raise SearchError for a non-retryable error status."""
        if response.status_code >= 400:
            body = redact(_short_body(response), secrets)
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


def _retry_after(headers: Optional[Mapping[str, str]]) -> Optional[float]:
    """Return the ``Retry-After`` delay in seconds, if given as a number."""
    if not headers:
        return None
    value: Dict[str, str] = {k.lower(): v for k, v in headers.items()}
    try:
        return max(float(value.get("retry-after", "")), 0.0)
    except ValueError:
        return None


def _short_body(response: Any, limit: int = 300) -> str:
    """Return the start of a response body for an error message."""
    text = getattr(response, "text", "") or ""
    return " ".join(text.split())[:limit]
