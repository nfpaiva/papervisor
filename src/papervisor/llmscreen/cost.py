"""A rough cost estimate for ``screen --dry-run``, made without asking anything.

Input tokens are estimated from the text's length (about 4 characters a
token); output tokens per record are an assumption (reasoning and a short
answer at low effort). Prices are Anthropic's list prices per million
tokens; a model not listed gets token counts only.
"""

from dataclasses import dataclass
from typing import Iterable, Optional

CHARS_PER_TOKEN = 4
OUTPUT_TOKENS_PER_RECORD = 400
# A full-text answer also quotes its evidence.
OUTPUT_TOKENS_PER_FULL_TEXT = 1000
# USD per million tokens (input, output), as listed in December 2026.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}


@dataclass(frozen=True)
class Estimate:
    """Estimated tokens for a run, and its cost when the model's price is known."""

    records: int
    input_tokens: int
    output_tokens: int
    cost: Optional[float]


def estimate(
    model: str,
    system: str,
    users: Iterable[str],
    output_per_record: int = OUTPUT_TOKENS_PER_RECORD,
) -> Estimate:
    """Estimate a run that sends ``system`` with each of ``users``."""
    texts = list(users)
    input_tokens = sum(_tokens(system) + _tokens(user) for user in texts)
    output_tokens = output_per_record * len(texts)
    price = PRICES.get(model)
    cost = None
    if price is not None:
        cost = (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000
    return Estimate(len(texts), input_tokens, output_tokens, cost)


def _tokens(text: str) -> int:
    """Estimated tokens in ``text``."""
    return len(text) // CHARS_PER_TOKEN + 1
