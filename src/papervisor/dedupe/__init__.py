"""Deduplication of search records into the review corpus (issue #33)."""

from .corpus import DedupeError
from .runner import DedupeResult, run_dedupe

__all__ = ["DedupeError", "DedupeResult", "run_dedupe"]
