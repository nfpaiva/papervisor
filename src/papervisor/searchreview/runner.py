"""``papervisor protocol review``: an LLM reviews the search strategy (#51).

The model reviews the protocol as an information specialist would, under
the PRESS headings, and suggests changes. Nothing changes on its own: the
person decides each suggestion in the decisions file and edits the
protocol. Each review is a run folder, as a search is::

    runs/{run_id}/run.json     kind "search_review": protocol identity, model,
                               effort, prompt version, the exact text sent, the
                               raw answer, the suggestions and any counts
    reviews/search_review_{date}.md               the report
    reviews/search_review_{date}.decisions.yaml   one decision per suggestion

A rerun can give other suggestions, so the answer kept in run.json is the
record of what was suggested.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .. import __version__
from ..dedupe.corpus import atomic_write
from ..llm import (
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    LLMClient,
    LLMError,
    LLMRequest,
    LLMResponse,
)
from ..protocol.model import Protocol
from ..protocol.queries import run_metadata
from ..runkinds import SEARCH_REVIEW
from ..search.runner import new_run_dir
from .counts import CountFn, SuggestionCounts, count_terms
from .decisions import write_decisions
from .prompt import PROMPT_VERSION, SYSTEM_PROMPT, missed_papers, user_content
from .report import to_markdown
from .schema import REVIEW_SCHEMA, Review, parse_review

REVIEWS_DIR = "reviews"


@dataclass(frozen=True)
class ReviewSettings:
    """How to review: which model, how hard, and with what."""

    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    missed: bool = True


@dataclass
class ReviewResult:
    """Where the review went, and its suggestions (or why there are none)."""

    run_id: str
    run_dir: Path
    review: Optional[Review] = None
    counts: Dict[str, SuggestionCounts] = field(default_factory=dict)
    report: Optional[Path] = None
    decisions: Optional[Path] = None
    error: Optional[str] = None


def build_request(
    protocol: Protocol, out_dir: Optional[Path], settings: ReviewSettings
) -> LLMRequest:
    """The exact request the review sends."""
    return LLMRequest(
        model=settings.model,
        system=SYSTEM_PROMPT,
        user=user_content(protocol, out_dir, settings.missed),
        schema=REVIEW_SCHEMA,
        effort=settings.effort,
    )


def run_search_review(
    protocol: Protocol,
    protocol_path: Path,
    out_dir: Path,
    client: LLMClient,
    settings: ReviewSettings = ReviewSettings(),
    count: Optional[CountFn] = None,
    now: Optional[datetime] = None,
) -> ReviewResult:
    """Ask for the review, and write the run, the report and the decisions.

    ``count`` (None: no counts) counts on OpenAlex the results each
    suggested term would add. A failed request or an unusable answer is
    recorded in run.json and returned as ``error``; nothing else is written.
    """
    out_dir = Path(out_dir)
    started = now or datetime.now(timezone.utc)
    request = build_request(protocol, out_dir, settings)
    run_id, run_dir = new_run_dir(out_dir, started)
    result = ReviewResult(run_id=run_id, run_dir=run_dir)
    run = _run_record(protocol, protocol_path, out_dir, request, settings, started)
    run["run_id"] = run_id
    try:
        response = client.complete(request)
        run["response"] = _response_record(response)
        result.review = parse_review(response.text)
    except LLMError as exc:
        if exc.response is not None:
            run["response"] = _response_record(exc.response)
        result.error = run["error"] = str(exc)
        _write_run(run_dir, run)
        return result
    if count is not None:
        result.counts = count_terms(protocol, result.review.suggestions, count)
    run["suggestions"] = [s.to_dict() for s in result.review.suggestions]
    run["counts"] = {key: value.to_dict() for key, value in result.counts.items()}
    _write_run(run_dir, run)
    _write_outputs(result, result.review, out_dir, run, response, started)
    return result


def _run_record(
    protocol: Protocol,
    protocol_path: Path,
    out_dir: Path,
    request: LLMRequest,
    settings: ReviewSettings,
    started: datetime,
) -> Dict[str, Any]:
    """run.json before the answer: what was asked, of which model."""
    missed = len(missed_papers(out_dir)) if settings.missed else 0
    return {
        "kind": SEARCH_REVIEW,
        "papervisor_version": __version__,
        "started_at": started.isoformat(),
        "protocol": run_metadata(protocol, protocol_path, sources=[])["protocol"],
        "model": request.model,
        "effort": request.effort,
        "max_tokens": request.max_tokens,
        "prompt_version": PROMPT_VERSION,
        "missed_papers_sent": missed,
        "request": {
            "system": request.system,
            "user": request.user,
            "schema": dict(request.schema),
        },
    }


def _response_record(response: LLMResponse) -> Dict[str, Any]:
    """The answer as received, with the model that gave it."""
    return {
        "model": response.model,
        "stop_reason": response.stop_reason,
        "usage": response.usage,
        "raw": response.raw,
    }


def _write_outputs(
    result: ReviewResult,
    review: Review,
    out_dir: Path,
    run: Dict[str, Any],
    response: LLMResponse,
    started: datetime,
) -> None:
    """Write the report and the decisions file under ``out_dir/reviews``."""
    report, decisions = _free_paths(out_dir / REVIEWS_DIR, started)
    info = {
        "run": result.run_id,
        "protocol": {
            "id": run["protocol"]["id"],
            "version": run["protocol"]["version"],
        },
        "model": response.model,
        "effort": run["effort"],
        "date": started.date().isoformat(),
        "decisions": decisions.name,
    }
    with atomic_write(report) as handle:
        handle.write(to_markdown(review, info, result.counts))
    decision_info = {k: info[k] for k in ("run", "protocol", "model", "date")}
    write_decisions(decisions, decision_info, review.suggestions)
    result.report, result.decisions = report, decisions


def _free_paths(reviews: Path, started: datetime) -> Tuple[Path, Path]:
    """``search_review_{date}`` (then ``-2``, ``-3``...) report and decisions paths.

    The report file is created empty here, exclusively, so two reviews
    finishing at once cannot take the same name.
    """
    reviews.mkdir(parents=True, exist_ok=True)
    base = f"search_review_{started.date().isoformat()}"
    number = 0
    while True:
        number += 1
        stem = base if number == 1 else f"{base}-{number}"
        report, decisions = reviews / f"{stem}.md", reviews / f"{stem}.decisions.yaml"
        if decisions.exists():
            continue
        try:
            report.open("x").close()
        except FileExistsError:
            continue
        return report, decisions


def _write_run(run_dir: Path, run: Dict[str, Any]) -> None:
    """Write run.json, with the time it finished."""
    run["finished_at"] = datetime.now(timezone.utc).isoformat()
    with atomic_write(run_dir / "run.json") as handle:
        json.dump(run, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
