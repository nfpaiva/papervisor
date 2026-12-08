"""HTTP access for connectors: spacing between requests, retries, backoff."""

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional

import requests

from .. import __version__

USER_AGENT = f"papervisor/{__version__}"
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


class SearchError(RuntimeError):
    """A source could not be queried; the message says why."""


@dataclass
class PoliteClient:
    """GET requests that respect a source's rate limit and retry transient errors.

    Requests are at least ``min_interval`` seconds apart. HTTP 429 and 5xx
    responses, timeouts and connection errors are retried up to
    ``max_retries`` times, waiting ``Retry-After`` when the server sends it,
    otherwise ``backoff * 2**attempt`` seconds (at most ``max_backoff``).
    ``sleep`` and ``clock`` are injectable so tests never wait.
    """

    min_interval: float
    session: Any = field(default_factory=requests.Session)
    max_retries: int = 5
    backoff: float = 2.0
    max_backoff: float = 60.0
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
        last_problem = ""
        for attempt in range(self.max_retries + 1):
            self._wait_for_slot()
            try:
                response = self.session.get(
                    url, params=params, headers=merged, timeout=self.timeout
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_problem = f"{type(exc).__name__}: {exc}"
                self._back_off(attempt, None)
                continue
            if response.status_code not in RETRY_STATUSES:
                return self._checked(response)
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
        delay = _retry_after(headers) or self.backoff * 2**attempt
        self.sleep(min(delay, self.max_backoff))

    @staticmethod
    def _checked(response: Any) -> Any:
        """Raise SearchError for a non-retryable error status."""
        if response.status_code >= 400:
            raise SearchError(f"HTTP {response.status_code}: {_short_body(response)}")
        return response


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
