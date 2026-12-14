"""The kinds of run folder under ``runs/``, as ``run.json`` names them.

A search run has no ``kind``; a snowball run is ``snowball`` (#34); a search
review is ``search_review`` (#51) and holds no records.
"""

SNOWBALL = "snowball"
SEARCH_REVIEW = "search_review"
# Runs that hold no records for the corpus.
WITHOUT_RECORDS = frozenset({SEARCH_REVIEW})
