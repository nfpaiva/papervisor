"""PoliteClient: request spacing, retries and backoff, without real waits."""

from typing import Any, Dict, List, Optional

import pytest
import requests

from papervisor.search.http import USER_AGENT, PoliteClient, SearchError


class FakeResponse:
    """Just enough of requests.Response for the client."""

    def __init__(
        self, status: int, headers: Optional[Dict[str, str]] = None, text: str = ""
    ) -> None:
        self.status_code = status
        self.headers = headers or {}
        self.text = text


class FakeSession:
    """Returns (or raises) the scripted outcomes in order, recording calls."""

    def __init__(self, outcomes: List[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: List[Dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append({"url": url, **kwargs})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeTime:
    """A clock that only moves when the client sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: List[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


def make_client(
    outcomes: List[Any], **kwargs: Any
) -> "tuple[PoliteClient, FakeSession, FakeTime]":
    """Build a client wired to a fake session and fake time."""
    session, fake_time = FakeSession(outcomes), FakeTime()
    client = PoliteClient(
        session=session, sleep=fake_time.sleep, clock=fake_time.clock, **kwargs
    )
    return client, session, fake_time


def test_requests_are_spaced_by_min_interval() -> None:
    """A second request waits out the rest of the interval."""
    client, session, fake_time = make_client(
        [FakeResponse(200), FakeResponse(200)], min_interval=3.0
    )
    client.get("https://x")
    fake_time.now += 1.0
    client.get("https://x")
    assert fake_time.sleeps == [pytest.approx(2.0)]
    assert session.calls[0]["headers"]["User-Agent"] == USER_AGENT


def test_429_honours_retry_after_then_succeeds() -> None:
    """Retry-After (seconds) is used instead of the computed backoff."""
    client, session, fake_time = make_client(
        [FakeResponse(429, {"Retry-After": "7"}), FakeResponse(200)], min_interval=0
    )
    assert client.get("https://x").status_code == 200
    assert fake_time.sleeps == [7.0]
    assert len(session.calls) == 2


def test_server_errors_back_off_exponentially() -> None:
    """5xx responses wait backoff * 2**attempt, capped at max_backoff."""
    outcomes = [FakeResponse(503)] * 4 + [FakeResponse(200)]
    client, _, fake_time = make_client(
        outcomes, min_interval=0, backoff=2.0, max_backoff=10.0
    )
    client.get("https://x")
    assert fake_time.sleeps == [2.0, 4.0, 8.0, 10.0]


def test_connection_errors_are_retried() -> None:
    """Timeouts and connection errors count as transient."""
    client, session, _ = make_client(
        [
            requests.ConnectionError("reset"),
            requests.Timeout("slow"),
            FakeResponse(200),
        ],
        min_interval=0,
    )
    assert client.get("https://x").status_code == 200
    assert len(session.calls) == 3


def test_gives_up_after_max_retries() -> None:
    """After max_retries retries the last problem is reported."""
    client, session, fake_time = make_client(
        [FakeResponse(429)] * 3, min_interval=0, max_retries=2
    )
    with pytest.raises(SearchError, match="gave up after 3 attempts: HTTP 429"):
        client.get("https://x")
    assert len(session.calls) == 3
    assert len(fake_time.sleeps) == 2  # no pointless wait after the last attempt


def test_client_errors_are_not_retried() -> None:
    """A 4xx other than 429 fails at once with the start of the body."""
    client, session, _ = make_client(
        [FakeResponse(400, text="bad   query syntax")], min_interval=0
    )
    with pytest.raises(SearchError, match="HTTP 400: bad query syntax"):
        client.get("https://x")
    assert len(session.calls) == 1
