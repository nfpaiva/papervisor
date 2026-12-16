"""The kinds of run folder under ``runs/``, as ``run.json`` names them.

A search run has no ``kind``; a snowball run is ``snowball`` (#34); a search
review is ``search_review`` (#51) and an LLM screening run is
``llm_screening`` (#49): neither holds records.
"""

SNOWBALL = "snowball"
SEARCH_REVIEW = "search_review"
LLM_SCREENING = "llm_screening"
# Runs that hold no records for the corpus.
WITHOUT_RECORDS = frozenset({SEARCH_REVIEW, LLM_SCREENING})
