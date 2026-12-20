"""PoliteClient: request spacing, retries and backoff, without real waits."""

from typing import Any, Dict, List, Optional

import pytest
import requests

from papervisor.search.http import (
    USER_AGENT,
    PoliteClient,
    SearchError,
    env_secrets,
    redact_bytes,
)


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


def test_threads_sharing_a_client_take_turns() -> None:
    """The web UI's lookups share clients: none is sent while another waits."""
    import threading

    client, session, fake_time = make_client(
        [FakeResponse(200) for _ in range(3)], min_interval=1.0
    )
    client.get("https://x")  # the slot before: both threads must wait
    a_waiting, b_sent = threading.Event(), threading.Event()
    overlapped: List[bool] = []
    send = session.get

    def get(url: str, **kwargs: Any) -> Any:
        if threading.current_thread().name == "b":
            b_sent.set()
        return send(url, **kwargs)

    def sleep(seconds: float) -> None:
        if threading.current_thread().name == "a":
            a_waiting.set()
            overlapped.append(b_sent.wait(0.3))  # did b go out meanwhile?
        fake_time.sleep(seconds)

    session.get, client.sleep = get, sleep  # type: ignore[method-assign]
    a = threading.Thread(target=client.get, args=("https://x",), name="a")
    b = threading.Thread(target=client.get, args=("https://x",), name="b")
    a.start()
    assert a_waiting.wait(5)
    b.start()
    a.join()
    b.join()
    assert overlapped == [False] and len(session.calls) == 3
    assert fake_time.sleeps == [pytest.approx(1.0), pytest.approx(1.0)]


def test_a_waiting_thread_honours_a_retry_after_received_meanwhile() -> None:
    """A lookup told to wait 7 s holds back one already waiting its turn."""
    import threading

    answers = {"a": [FakeResponse(429, {"Retry-After": "7"}), FakeResponse(200)]}
    answers["b"] = [FakeResponse(200)]
    b_waiting = threading.Event()
    client, session, fake_time = make_client([], min_interval=1.0)
    sent: Dict[str, List[float]] = {"a": [], "b": []}

    def get(url: str, **kwargs: Any) -> Any:
        name = threading.current_thread().name
        if name == "a" and not sent["a"]:
            assert b_waiting.wait(5)  # the 429 arrives while b waits its turn
        sent[name].append(fake_time.now)
        return answers[name].pop(0)

    def sleep(seconds: float) -> None:
        if threading.current_thread().name == "b" and not b_waiting.is_set():
            b_waiting.set()
            threading.Event().wait(0.2)  # a gets its 429 meanwhile
        fake_time.sleep(seconds)

    session.get, client.sleep = get, sleep  # type: ignore[method-assign]
    a = threading.Thread(target=client.get, args=("https://x",), name="a")
    a.start()
    while not client._last_request:  # a has claimed its slot
        threading.Event().wait(0.001)
    b = threading.Thread(target=client.get, args=("https://x",), name="b")
    b.start()
    a.join()
    b.join()
    assert sent["a"][0] == 1000.0
    assert sent["b"] == [pytest.approx(1007.0)]  # not 1001: Retry-After held
    assert sent["a"][1] >= sent["b"][0] + 1.0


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


def test_long_retry_after_fails_at_once() -> None:
    """A Retry-After beyond max_retry_after (an exhausted quota) is not waited out."""
    client, session, fake_time = make_client(
        [FakeResponse(429, {"Retry-After": "3600"})], min_interval=0
    )
    with pytest.raises(SearchError, match="asked to wait 3600 s"):
        client.get("https://x")
    assert fake_time.sleeps == [] and len(session.calls) == 1


def test_retry_after_is_not_cut_to_max_backoff() -> None:
    """The server's delay is honoured even when it exceeds max_backoff."""
    client, _, fake_time = make_client(
        [FakeResponse(429, {"Retry-After": "120"}), FakeResponse(200)],
        min_interval=0,
        max_backoff=60.0,
    )
    client.get("https://x")
    assert fake_time.sleeps == [120.0]


def test_errors_never_contain_secrets() -> None:
    """Keys and contact details are kept out of every error message."""
    url_error = requests.ConnectionError("https://x?api_key=KEY123&mailto=me@x.org")
    client, _, _ = make_client([url_error], min_interval=0, max_retries=0)
    with pytest.raises(SearchError) as info:
        client.get("https://x", params={"api_key": "KEY123", "mailto": "me@x.org"})
    assert str(info.value) == "gave up after 1 attempts: ConnectionError"

    echo = FakeResponse(403, text="invalid key KEY123 for HDR456 me@x.org")
    client, _, _ = make_client([echo], min_interval=0)
    with pytest.raises(SearchError) as info:
        client.get(
            "https://x",
            params={"api_key": "KEY123", "mailto": "me@x.org"},
            headers={"x-api-key": "HDR456"},
        )
    message = str(info.value)
    assert "KEY123" not in message and "HDR456" not in message
    assert "me@x.org" not in message and "invalid key ***" in message


def test_retry_after_still_holds_after_retries_run_out() -> None:
    """The next request (e.g. the next query) still waits out the cooldown."""
    client, session, fake_time = make_client(
        [FakeResponse(429, {"Retry-After": "120"}), FakeResponse(200)],
        min_interval=1.0,
        max_retries=0,
    )
    with pytest.raises(SearchError, match="HTTP 429"):
        client.get("https://x")
    assert fake_time.sleeps == []  # nothing waits when no request follows
    assert client.get("https://x").status_code == 200
    assert fake_time.sleeps == [120.0]


def test_retry_after_as_http_date() -> None:
    """An HTTP-date Retry-After waits until that time."""
    date = "Wed, 09 Dec 2026 00:00:30 GMT"
    midnight = 1796774400.0  # 2026-12-09T00:00:00Z
    client, _, fake_time = make_client(
        [FakeResponse(503, {"Retry-After": date}), FakeResponse(200)],
        min_interval=0,
        wall_clock=lambda: midnight,
    )
    client.get("https://x")
    assert fake_time.sleeps == [30.0]


def test_secret_at_the_truncation_boundary_is_redacted() -> None:
    """The body is redacted before it is cut, so no prefix of a key leaks."""
    key = "KEY" + "9" * 37
    client, _, _ = make_client(
        [FakeResponse(403, text="x" * 280 + key)], min_interval=0
    )
    with pytest.raises(SearchError) as info:
        client.get("https://x", params={"api_key": key})
    assert "KEY9" not in str(info.value)


def test_long_retry_after_blocks_later_calls_without_requests() -> None:
    """After an exhausted quota, later calls fail without contacting the source."""
    client, session, fake_time = make_client(
        [FakeResponse(429, {"Retry-After": "3600"}), FakeResponse(200)],
        min_interval=0,
    )
    with pytest.raises(SearchError, match="asked to wait 3600 s"):
        client.get("https://x")
    with pytest.raises(SearchError, match="not retried"):
        client.get("https://x")
    assert len(session.calls) == 1
    fake_time.now += 3600
    assert client.get("https://x").status_code == 200


def test_invalid_request_errors_hide_their_text() -> None:
    """A malformed header (a key with a newline) never reaches the message."""
    error = requests.exceptions.InvalidHeader("Invalid header value b'KEY\\nX'")
    client, session, _ = make_client([error], min_interval=0)
    with pytest.raises(SearchError) as info:
        client.get("https://x", headers={"x-api-key": "KEY\nX"})
    assert "KEY" not in str(info.value) and "InvalidHeader" in str(info.value)
    assert info.value.__cause__ is None and len(session.calls) == 1


@pytest.mark.parametrize(
    "encoding", ["utf-8", "utf-16", "utf-16-be", "utf-32", "latin-1"]
)
def test_failed_bodies_are_redacted_in_any_encoding(encoding: str) -> None:
    """A key or address in a body that could not be read is hidden however
    the body is encoded, and URL-encoded forms too."""
    env = {"OPENALEX_API_KEY": "KEY123", "PAPERVISOR_CONTACT_EMAIL": "me@x.org"}
    body = "{bad ?api_key=KEY123&mailto=me%40x.org from me@x.org".encode(encoding)
    redacted = redact_bytes(body, env_secrets(env)).decode(encoding)
    assert redacted == "{bad ?api_key=***&mailto=*** from ***"


def test_on_retry_is_told_of_each_retry_but_not_of_giving_up() -> None:
    """The hook gets the problem and the wait; the last attempt has no retry."""
    seen: List[Any] = []
    outcomes = [FakeResponse(429, {"Retry-After": "7"}), FakeResponse(503)] + [
        FakeResponse(503)
    ]
    client, _, _ = make_client(
        outcomes,
        min_interval=0,
        max_retries=2,
        backoff=2.0,
        on_retry=lambda problem, wait: seen.append((problem, wait)),
    )
    with pytest.raises(SearchError, match="gave up after 3 attempts"):
        client.get("https://x")
    assert seen == [("HTTP 429", 7.0), ("HTTP 503", 4.0)]
