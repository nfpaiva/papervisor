# The web UI

Reference for `papervisor web`: screening in the browser, and the pages for starting a review, editing the protocol, searching and reviewing the search. For a guided first run with screenshots, see the [tutorial](tutorial.md).

## Screening in the browser

```bash
papervisor web --protocol path/to/protocol.yaml --out ~/reviews/my_review --reviewer "your name"
# then open http://127.0.0.1:5000/
```

Started this way, one server shows one review, read from `corpus.jsonl` in `--out`; nothing about the review is kept anywhere else. To choose among your reviews in the browser, or to start a new one there, leave out `--protocol` and `--out` (see [the start page](#the-start-page)).

- **Overview:** counts by current decision, and the PRISMA flow.
- **Protocol:** edit the protocol, with a preview before anything is written (see [the protocol page](#the-protocol-page)).
- **Search:** what each query returned, and running the searches (see [the search page](#the-search-page)).
- **Records:** every record, filtered by decision (to screen, included, excluded, borderline, and, once `papervisor screen` has run, where you and the LLM disagree) and searched by title, author, venue or id.
- **A record:** its metadata, abstract and links, its decision at each stage, and its history. Records are addressed by `record_id`; an old id from `aliases` leads to the current record.
- **Full text:** its status, links to open the PDF and its text, and three ways to get it: find and download (as `papervisor fulltext`), download from a link you give, or upload a file.
- **Deciding:** include, exclude or borderline, with an optional criterion (chosen from the protocol's `criteria` when it has them) and reason, at title/abstract, or at full text once the record has its full text (`fulltext_path`). By default the next record awaiting a decision at the same stage opens after each decision: at title/abstract, one with no decision; at full text, one included or borderline at title/abstract that has its full text and no full-text decision yet. When none is left, the message says how many records still need their full text. The message at the top names the record just decided. Times are shown in UTC.
- **Criterion slips:** an exclusion saved without a criterion, or with a criterion of the other kind (an `IC` code for an exclusion, an `EC` code for an inclusion), is saved with a warning, and the record stays open so you can decide again. PRISMA counts an exclusion without a criterion as `(no criterion)`.

A decision made here goes through the same path as `import-decisions`: it is checked, kept in `screening_history` (source `web`), marked `human_override` with `--reviewer` as `screened_by`, and `prisma.json` is recomputed. Commands run while the server is up show at once. Commands that write the corpus and the web UI take turns through a lock file (`.corpus.lock`), so neither loses the other's changes. The server listens on this computer only, unless `--host` says otherwise. It also answers only requests addressed to this computer (`localhost`, `127.0.0.1`), to `--host`, or to names given with `--allow-host`, so a web page cannot reach it under another name (DNS rebinding).

### The start page

```bash
papervisor web --reviews-dir ~/reviews --reviewer "your name"
```

Without `--protocol` and `--out`, `papervisor web` opens on a list of your reviews: the folders of `--reviews-dir` that hold a `protocol.yaml`. The folder is `--reviews-dir`, else the `PAPERVISOR_REVIEWS_DIR` environment variable, else `~/reviews`. It is not remembered between runs, and the list is read from the folders each time.

- **The list** shows each review's title, version, number of records and how many are left to screen. A review whose protocol cannot be read is listed with the reason.
- **Open** makes a review the one the server shows. Its pages and addresses are those of `papervisor web --protocol ... --out ...`, with one more link, "All reviews", to come back.
- **One review at a time:** opening another review switches to it, in every tab. A search started in a review runs on while another is shown.
- **New review** asks for an id, a title and the sources. It creates the folder `--reviews-dir/id` with a starter `protocol.yaml` and opens its Protocol page. The starter holds one block with a placeholder term and one query: replace them, then run the searches on the Search page. The id names the folder and cannot be changed later.
- **Only under the folder:** a review is created only as a new folder directly under `--reviews-dir`. An id that is not letters, digits, `_`, `.` and `-`, or that names a folder that exists, is refused.

### The protocol page

"Protocol" shows the protocol as a form: title, research questions, criteria, filters, blocks, queries, seeds and validation papers.

- **Blocks** are one term per line, with the queries that use each. Renaming a block renames it in its queries.
- **Queries** tick the blocks they AND. The exact query each source would receive is shown below them and follows the form as you edit. A raw query has one text field per source.
- **Criteria:** the page says how many decisions and LLM answers were made under the current `criteria_version`, which changes with any code or sentence.
- **Preview, then confirm:** "Preview the change" shows what would change, in words and line by line. Nothing is written before you confirm. An invalid edit is not saved; the validator's problems appear next to the block, query or section they concern.
- **Version:** a change to the search asks for a new version and a one-line reason, added to the change log shown at the foot of the page.
- **A file changed on disk** while you were editing is not overwritten: the page shows what changed in the file and your edit.
- **Count on OpenAlex:** a button on each block counts its saved terms, one request per term, and shows the counts in place. Opening or editing the page sends nothing, and the counts are hidden once the saved protocol changes.
- **Seeds and validation papers** are one per line: a DOI, a title, `title | year`, or `DOI | title | year` where a part may be left empty.

The protocol's `id` is not edited here: the runs in the review folder are matched to the protocol by it.

### The search page

"Search" shows the table of `papervisor search-status`, with every count a link to those records, and runs the searches.

- **Run:** tick the sources and press the button. One job runs the searches, then the merge (`dedupe`), then the seed check (`protocol check-seeds`), through the same code as the commands. If no search ends well, nothing is merged.
- **While it runs:** a line per query and source (waiting, running with the page and records so far, done with its count, or failed with the error), and the retries. The page refreshes by itself, and a reload still shows the running job. One job runs at a time per review; a second start is refused.
- **Stop** ends the job after the request in flight. The run is left without `run.json` and is not merged, as after Ctrl-C on the command line. A job can be stopped while it searches; once the run is written, the merge and the seed check finish.
- **Paid sources:** `gscholar_serpapi` (Google Scholar through SerpApi) is left unticked, since each request spends a search of the SerpApi plan. Tick it to include it in the run.
- **Keys:** the page says which of `OPENALEX_API_KEY`, `SEMANTIC_SCHOLAR_API_KEY`, `SERPAPI_API_KEY` and `PAPERVISOR_CONTACT_EMAIL` the server's environment has, never their values. Set them before starting `papervisor web`.
- **Seed check:** the latest report as a table, with the reasons for each paper not found.
- **Records by query and source:** the records list has a filter for the query and the source that found a record, and "found only by" a query. They combine with the decision filter and the text search, so "to screen, found only by q3" is one link from the table. A count per source links to the records of its run only, since the corpus also keeps the records of earlier runs.

The job's state is kept in memory, and its outcome in `job.json` in the run folder. Stopping the server stops a running job.

### The search review page

"Search review" lists the reviews in `reviews/`, newest first, each with its decisions counted and whether it was applied. A review opens as one card per suggestion: its PRESS heading, priority, reason and proposed change.

- **Per term:** a suggestion that adds or removes terms has a checkbox per term, with the extra results each term would bring per query when the review was run with `--count`. Tick the terms to take and choose "Accept the ticked terms": all of them is accepted, some is partly accepted. Other suggestions have accept and reject, and a box for what you changed by hand. A suggestion that adds a query shows that query's count on OpenAlex, when the review was run with `--count`.
- **Save decisions** writes the decisions file only, so you can decide over several sittings. The protocol is not touched.
- **Preview:** each block before and after, the new version number (you can change it), the suggestions still pending and the file's diff. Nothing is written until you confirm there.
- **Write the protocol** does what `protocol review-apply --yes` does, through the same code. The page then says the review was applied, and that the searches were edited since their last run.
