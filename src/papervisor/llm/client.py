"""One request to a large language model, and its answer kept as received.

Every LLM feature (the search review, #51; screening, #49) goes through
:class:`LLMClient`, so it can be tested with a fake and another provider
can be added behind the same interface. :class:`ClaudeClient` is the one
implementation: Anthropic's Claude through the official ``anthropic`` SDK,
installed with ``pip install 'papervisor[llm]'``.

Credentials are the SDK's business: ``ANTHROPIC_API_KEY``, or a profile
from ``ant auth login``. Papervisor never reads or stores them.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Protocol

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_TOKENS = 32_000
# On a policy decline, the API reruns the request on a fallback model.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
CREDENTIALS_HINT = (
    "no Anthropic credentials found: run 'ant auth login', or set ANTHROPIC_API_KEY"
)
INSTALL_HINT = (
    "the LLM features need the anthropic package: pip install 'papervisor[llm]'"
)


class LLMError(ValueError):
    """The model could not be asked, or its answer cannot be used.

    ``response`` is the answer when one came but cannot be used (a refusal,
    a cut-off answer), so the caller can still keep it.
    """

    def __init__(self, message: str, response: Optional["LLMResponse"] = None):
        """``message`` says what went wrong; ``response`` is any answer received."""
        super().__init__(message)
        self.response = response


@dataclass(frozen=True)
class LLMRequest:
    """What to ask: a fixed system prompt, the user content, an answer schema."""

    model: str
    system: str
    user: str
    schema: Mapping[str, Any]
    effort: str = DEFAULT_EFFORT
    max_tokens: int = MAX_TOKENS


@dataclass
class LLMResponse:
    """The answer: its text, and the whole response as received (``raw``)."""

    text: str
    model: str
    stop_reason: Optional[str]
    usage: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_record(self) -> Dict[str, Any]:
        """The answer as received, for a run's files (the text is in ``raw``)."""
        return {
            "model": self.model,
            "stop_reason": self.stop_reason,
            "usage": self.usage,
            "raw": self.raw,
        }


class LLMClient(Protocol):
    """Sends one request and returns the answer."""

    def complete(self, request: LLMRequest) -> LLMResponse:
        """Ask the model; raise :class:`LLMError` if no usable answer comes."""
        ...  # pragma: no cover


class ClaudeClient:
    """Claude through the Anthropic SDK, with a JSON schema for the answer."""

    def __init__(self, sdk_client: Any = None) -> None:
        """Use ``sdk_client`` (tests), or a default ``anthropic.Anthropic()``."""
        self._sdk = sdk_client

    def complete(self, request: LLMRequest) -> LLMResponse:
        """Stream the request and return the final message."""
        errors = _sdk_errors()
        try:
            if self._sdk is None:  # one client, reused (and shared by threads)
                self._sdk = _default_sdk_client()
            sdk = self._sdk
            with sdk.beta.messages.stream(**request_params(request)) as stream:
                message = stream.get_final_message()
        except errors as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc
        except TypeError as exc:  # the SDK's way to say no credentials were found
            if "authentication" not in str(exc):
                raise
            raise LLMError(CREDENTIALS_HINT) from exc
        return _response(message)


def request_params(request: LLMRequest) -> Dict[str, Any]:
    """The Messages API parameters for ``request``.

    Thinking is adaptive (the default on current models); ``effort`` sets
    how hard the model works. The answer must follow ``schema``.
    """
    return {
        "model": request.model,
        "max_tokens": request.max_tokens,
        "system": request.system,
        "messages": [{"role": "user", "content": request.user}],
        "output_config": {
            "effort": request.effort,
            "format": {"type": "json_schema", "schema": dict(request.schema)},
        },
        "betas": [FALLBACK_BETA],
        "fallbacks": "default",
    }


def _default_sdk_client() -> Any:
    """A new ``anthropic.Anthropic()``, which finds credentials by itself."""
    try:
        import anthropic
    except ImportError as exc:
        raise LLMError(INSTALL_HINT) from exc
    return anthropic.Anthropic()


def _sdk_errors() -> tuple[type[BaseException], ...]:
    """The SDK's error classes to report as LLMError (none if not installed)."""
    try:
        import anthropic
    except ImportError:
        return ()
    return (anthropic.AnthropicError,)


def _response(message: Any) -> LLMResponse:
    """Pull the answer's text, then check the stop reason.

    A refusal or a cut-off answer raises :class:`LLMError` carrying the
    response, so the message as received is not lost.
    """
    stop = getattr(message, "stop_reason", None)
    text = "".join(
        block.text for block in message.content if getattr(block, "type", "") == "text"
    )
    usage = message.usage.to_dict() if getattr(message, "usage", None) else {}
    response = LLMResponse(
        text=text,
        model=str(message.model),
        stop_reason=stop,
        usage=usage,
        raw=message.to_dict(),
    )
    if stop == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None)
        raise LLMError(
            f"the model declined the request (category: {category})", response
        )
    if stop == "max_tokens":
        raise LLMError("the answer was cut off at max_tokens", response)
    return response
