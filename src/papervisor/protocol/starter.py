"""A new review: its folder and a starter protocol (#64).

A review is a folder holding ``protocol.yaml``, under a folder of reviews.
:func:`new_review` creates one, named by the review's id, with a protocol
that is valid as it stands and meant to be edited: a single block holding a
placeholder term, and one query using it.
"""

import json
from pathlib import Path
from typing import Sequence

from .loader import load_protocol
from .model import SUPPORTED_SOURCES
from .validation import SLUG_HINT, SLUG_PATTERN

PROTOCOL_YAML = "protocol.yaml"
STARTER_BLOCK = "topic"
STARTER_TERM = "replace this term"

STARTER = """\
# Review protocol, started by papervisor. Edit it on the Protocol page of
# 'papervisor web', or here.

id: {id}
version: "0.1"                 # bump when the search strategy changes
title: {title}

# The questions the queries answer.
research_questions:
  RQ1: Replace this with your first research question

sources: [{sources}]

# Blocks are named lists of synonyms. Terms in a block are OR-ed together.
blocks:
  {block}:
    - {term}

# Each query ANDs its blocks together.
queries:
  q1:
    blocks: [{block}]
    rq: [RQ1]
"""


class NewReviewError(ValueError):
    """The review cannot be created; the message says why."""


def new_review(root: Path, review_id: str, title: str, sources: Sequence[str]) -> Path:
    """Create the review ``review_id`` under ``root``; return its protocol's path.

    The folder is ``root/review_id`` and must not exist. ``root`` is created
    if need be.

    Raises:
        NewReviewError: if the id is not a valid protocol id, would name a
            folder outside ``root``, or names one that exists; if the title
            is empty; or if a source is not one papervisor searches.
    """
    review_id, title = review_id.strip(), " ".join(title.split())
    if not SLUG_PATTERN.match(review_id):
        raise NewReviewError(f"the id {SLUG_HINT} (got {review_id!r})")
    if not title:
        raise NewReviewError("the review needs a title")
    unknown = [source for source in sources if source not in SUPPORTED_SOURCES]
    if unknown or not sources:
        raise NewReviewError(
            "choose at least one source among " + ", ".join(SUPPORTED_SOURCES)
        )
    root = Path(root).expanduser()
    folder = root / review_id
    # An id such as '..' fits the pattern and would leave the folder.
    if folder.resolve().parent != root.resolve():
        raise NewReviewError(f"the id {review_id!r} would leave {root}")
    if folder.exists():
        raise NewReviewError(f"{folder} exists already")
    root.mkdir(parents=True, exist_ok=True)
    folder.mkdir()
    path = folder / PROTOCOL_YAML
    path.write_text(
        STARTER.format(
            id=review_id,
            title=json.dumps(title, ensure_ascii=False),  # a YAML string too
            sources=", ".join(dict.fromkeys(sources)),
            block=STARTER_BLOCK,
            term=STARTER_TERM,
        ),
        encoding="utf-8",
    )
    load_protocol(path)  # the starter must be a protocol papervisor reads
    return path
