"""The LLM client (#51): the request sent to Claude, and what counts as an answer."""

import re
import sys
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from papervisor.llm import ClaudeClient, LLMError, LLMRequest

REQUEST = LLMRequest(
    model="claude-opus-5-5",
    system="Review the strategy.",
    user='{"protocol": {}}',
    schema={"type": "object"},
    effort="high",
)


class FakeMessage:
    """A final message as the SDK returns it."""

    def __init__(
        self, text: str = '{"ok": true}', stop: str = "end_turn", category: Any = None
    ) -> None:
        self.stop_reason = stop
        self.stop_details = SimpleNamespace(category=category)
        self.model = "claude-opus-5-5"
        self.content = [
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ]
        self.usage = SimpleNamespace(to_dict=lambda: {"output_tokens": 12})

    def to_dict(self) -> Dict[str, Any]:
        return {"id": "msg_1", "stop_reason": self.stop_reason}


class FakeStream:
    """The SDK's stream context manager."""

    def __init__(self, message: FakeMessage, error: Optional[BaseException]) -> None:
        self.message, self.error = message, error

    def __enter__(self) -> "FakeStream":
        if self.error is not None:
            raise self.error
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def get_final_message(self) -> FakeMessage:
        return self.message


class FakeSDK:
    """Stands in for ``anthropic.Anthropic()``; records each request."""

    def __init__(
        self, message: Optional[FakeMessage] = None, error: Any = None
    ) -> None:
        self.calls: List[Dict[str, Any]] = []
        message = message or FakeMessage()

        def stream(**params: Any) -> FakeStream:
            self.calls.append(params)
            return FakeStream(message, error)

        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=stream))


def test_the_request_asks_for_json_with_effort_and_fallback() -> None:
    """The schema constrains the answer; effort is explicit; refusals fall back."""
    sdk = FakeSDK()
    response = ClaudeClient(sdk).complete(REQUEST)
    params = sdk.calls[0]
    assert params["model"] == "claude-opus-5-5"
    assert params["system"] == "Review the strategy."
    assert params["messages"] == [{"role": "user", "content": '{"protocol": {}}'}]
    assert params["output_config"] == {
        "effort": "high",
        "format": {"type": "json_schema", "schema": {"type": "object"}},
    }
    assert params["fallbacks"] == "default"
    assert params["betas"] == ["server-side-fallback-2026-07-01"]
    assert "thinking" not in params and "temperature" not in params
    assert response.text == '{"ok": true}'
    assert response.raw == {"id": "msg_1", "stop_reason": "end_turn"}
    assert response.usage == {"output_tokens": 12}


@pytest.mark.parametrize(
    "stop, category, message",
    [
        ("refusal", "cyber", "declined the request (category: cyber)"),
        ("max_tokens", None, "cut off at max_tokens"),
    ],
)
def test_a_refusal_or_a_cut_answer_is_an_error(
    stop: str, category: Any, message: str
) -> None:
    """Only a finished answer is used, but the answer received is kept."""
    sdk = FakeSDK(FakeMessage(stop=stop, category=category))
    with pytest.raises(LLMError, match=re.escape(message)) as info:
        ClaudeClient(sdk).complete(REQUEST)
    response = info.value.response
    assert response is not None
    assert response.raw == {"id": "msg_1", "stop_reason": stop}
    assert response.model == "claude-opus-5-5"
    assert response.usage == {"output_tokens": 12}


def test_missing_credentials_say_how_to_sign_in() -> None:
    """The SDK's TypeError for missing credentials becomes a hint."""
    error = TypeError("Could not resolve authentication method. Expected one of ...")
    with pytest.raises(LLMError, match="ant auth login"):
        ClaudeClient(FakeSDK(error=error)).complete(REQUEST)
    with pytest.raises(TypeError, match="unrelated"):
        ClaudeClient(FakeSDK(error=TypeError("unrelated"))).complete(REQUEST)


def test_sdk_errors_become_llm_errors() -> None:
    """Any error of the SDK is reported with its class name."""
    anthropic = pytest.importorskip("anthropic")
    sdk = FakeSDK(error=anthropic.AnthropicError("overloaded"))
    with pytest.raises(LLMError, match="AnthropicError: overloaded"):
        ClaudeClient(sdk).complete(REQUEST)


def test_without_the_sdk_installed_the_error_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The base install has no anthropic package."""
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(LLMError, match=r"pip install 'papervisor\[llm\]'"):
        ClaudeClient().complete(REQUEST)
