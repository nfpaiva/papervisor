"""What the search review sends: a fixed instruction and the protocol.

The user content is JSON: the review's title and research questions, its
blocks, queries and filters, and the exact query each source receives (so
source-specific syntax can be checked). Once a search has run, what each
query returned is added (see :mod:`.results`): its counts and, unless left
out, a small sample of its records' titles. When a seed check was run, the
papers it found no search finding are added, with their abstracts and the
reasons it gave, so the suggestions can aim at them. Nothing else from the
review folder (no other part of a corpus record, no full text) is sent.

``PROMPT_VERSION`` is stored with every run; change it with the text.
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..protocol.model import Protocol
from ..protocol.queries import build_source_queries
from .results import search_results
from .schema import HEADINGS

PROMPT_VERSION = "2"
SEED_CHECK_JSON = "seed_check.json"

SYSTEM_PROMPT = """\
You are an information specialist peer-reviewing the search strategy of a \
systematic literature review, following PRESS (Peer Review of Electronic \
Search Strategies). You receive the review's protocol as JSON: its research \
questions, its blocks (each a list of synonyms ORed together), its queries \
(each ANDs some blocks, or is a raw string written per source), its filters, \
and the exact query each source receives.

Review the strategy under these PRESS headings only:
- research_question: are concepts of the research questions missing from \
the queries, or is a block not needed?
- boolean_structure: is a block too narrow, or should two blocks be ORed \
rather than ANDed?
- text_words: missing synonyms, British and American spellings, \
abbreviations, plural forms, and older or newer terms for the same thing.
- limits_filters: are the years and the language justified, and would they \
lose relevant work?
- source_syntax: problems in the generated or raw queries of a particular \
source.

If "search_results" is given, it says what each query returned in its \
latest run. Per source: the records kept, how many the source has \
("available_on_source"), whether the result cap cut the list short \
("hit_cap"), and how many of the records contain a term of every block of \
the query in their title or abstract ("contain_query_terms"; \
"no_abstract_to_check" more could not be checked). After merging: the \
records of the query in the corpus ("in_corpus") and those no other query \
found ("only_this_query"). "sample_titles" are a few of the query's records \
chosen at random. Counts marked "edited_since_run" are those of an older \
wording of the query.
Treat a very large or a very small count as a finding, and name the query. \
A query that returns far more than the others, hits its cap, or has few \
records containing its terms, or whose sample titles are mostly off topic, \
is matched loosely by the source and is noisy: suggest how to narrow it, \
not more terms for it. A query that returns a handful of records has a \
block that is too narrow.

If "missed_papers" is given, those papers are known to be relevant and no \
search found them; suggest changes that would find them, and say which.

Rules:
- Suggest changes and give the reason for each; do not rewrite the whole \
strategy. The person decides; nothing changes without them.
- Each suggestion changes one thing. Give the exact YAML change in \
yaml_edit where you can, e.g. blocks.setting: add "customer care centre".
- Write terms plainly, without quotes, parentheses or commas: quoting and \
grouping are generated for each source.
- To add or remove terms of a block, set action to add_terms or \
remove_terms, block to the block's name and terms to the terms. To add a \
query that ANDs blocks the protocol already has, set action to add_query \
and query_blocks to those blocks' names. Otherwise set action to other. \
Leave block "", terms [] and query_blocks [] where they do not apply.
- Only suggest what would change which records are found. Prefer fewer, \
well-founded suggestions to many weak ones; it is fine to have none under \
a heading.
- In overall, say in two or three sentences how sound the strategy is."""


def user_content(
    protocol: Protocol, out_dir: Optional[Path], missed: bool, sample: bool = True
) -> str:
    """The JSON describing the protocol to review, with what its searches
    returned (``sample``: and sampled titles) and the ``missed`` papers."""
    content: Dict[str, Any] = {
        "headings": list(HEADINGS),
        "protocol": _protocol(protocol),
        "queries_per_source": [
            _source_query(q) for q in build_source_queries(protocol)
        ],
    }
    results = search_results(protocol, out_dir, sample) if out_dir else []
    if results:
        content["search_results"] = results
    papers = missed_papers(out_dir) if missed and out_dir is not None else []
    if papers:
        content["missed_papers"] = papers
    return json.dumps(content, indent=2, ensure_ascii=False)


def _protocol(protocol: Protocol) -> Dict[str, Any]:
    """The protocol's search strategy, as the model sees it."""
    return {
        "id": protocol.id,
        "version": protocol.version,
        "title": protocol.title,
        "research_questions": dict(protocol.research_questions),
        "sources": list(protocol.sources),
        "year_from": protocol.year_from,
        "year_to": protocol.year_to,
        "language": protocol.language,
        "max_results_per_query": protocol.max_results_per_query,
        "blocks": {name: list(terms) for name, terms in protocol.blocks.items()},
        "queries": {
            query.id: {
                "title": query.title,
                "rq": list(query.rq),
                "blocks": list(query.blocks),
                "raw": dict(query.raw),
            }
            for query in protocol.queries.values()
        },
    }


def _source_query(query: Any) -> Dict[str, Any]:
    """The exact request one source receives for one query."""
    return {
        "query_id": query.query_id,
        "source": query.source,
        "query": query.query,
        "filters": dict(query.filters),
        "not_applied": list(query.not_applied),
    }


def missed_papers(out_dir: Path) -> List[Dict[str, Any]]:
    """The papers the latest seed check found no search finding, if any."""
    path = Path(out_dir) / SEED_CHECK_JSON
    if not path.is_file():
        return []
    report = json.loads(path.read_text(encoding="utf-8"))
    return [
        _missed(paper) for paper in report.get("papers") or [] if not paper.get("found")
    ]


def _missed(paper: Dict[str, Any]) -> Dict[str, Any]:
    """One missed paper: what it is, and why the seed check thinks it was missed."""
    meta = paper.get("metadata") or {}
    return {
        "title": meta.get("title") or paper.get("title") or paper.get("label"),
        "doi": paper.get("doi"),
        "year": meta.get("year") or paper.get("year"),
        "abstract": meta.get("abstract"),
        "seed_check_reasons": [r.get("text") for r in paper.get("reasons") or []],
    }
