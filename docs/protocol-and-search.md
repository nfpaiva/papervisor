# Protocols and searches

Reference for writing a review protocol, changing it, having an LLM review the search, running the searches and checking them against papers you know. For a guided first run, see the [tutorial](tutorial.md).

## Review protocols

A protocol file describes a review's search once, so the search can be rerun and audited: sources, year range, language, named blocks of synonyms, the queries that combine them, and seed papers for snowballing. Start from [examples/protocol.example.yaml](../examples/protocol.example.yaml); the file can live anywhere.

```bash
# Check the file; every problem is reported with its location
papervisor protocol validate --protocol path/to/protocol.yaml

# Show the exact query each source receives (--source to filter, --json for the run.json form)
papervisor protocol queries --protocol path/to/protocol.yaml
```

Terms in a block are OR-ed and the blocks of a query are AND-ed, written in each source's own syntax (OpenAlex, Semantic Scholar, arXiv, Google Scholar). Constraints a source cannot apply, such as language on Semantic Scholar and arXiv, are listed as "not applied". Existing `search_queries.yaml` files are accepted too, with their query strings kept as-is.

## Changing a protocol

Edit the file by hand, in the browser (`papervisor web`, "Protocol"), or with a file of changes:

```bash
# Show what a file of changes would do to the protocol; --yes writes it
papervisor protocol edit --protocol path/to/protocol.yaml --changes changes.yaml --out ~/reviews/my_review --reason "added a block for chat"

# Count each term of a block on OpenAlex, on its own (sends the terms to OpenAlex)
papervisor protocol count-terms --protocol path/to/protocol.yaml --block setting
```

- **The changes file** holds the protocol keys to set, written as in the protocol; a key set to `null` is removed, and `rename_blocks: {old: new}` renames a block in its queries too. `id` and `version` cannot be set this way.
- **Comments and key order are kept.** What already has the value asked for is left as it is.
- **Nothing is written without `--yes`,** and an invalid result is never written: every problem is listed, as by `protocol validate`.
- **A change to the search** (a source would receive another query, filter or result cap) needs a new version, by default the next one, and a `--reason`. Both go to the change log, `protocol_changes.yaml` in the review folder, with what changed. `protocol review-apply` adds its line there too. Other changes, such as a title or a criterion, need no new version.

## Reviewing the search strategy

```bash
# Ask an LLM to review the search before you run it (--dry-run: print what would be sent, send nothing)
papervisor protocol review --protocol path/to/protocol.yaml --out ~/reviews/my_review

# Decide each suggestion in the browser (papervisor web, "Search review") or in the decisions file, then
# see what the accepted terms change in the protocol; --yes writes it (--version sets the new version)
papervisor protocol review-apply --decisions ~/reviews/my_review/reviews/search_review_2026-12-14.decisions.yaml --protocol path/to/protocol.yaml

# The counts and a sentence for the methods section
papervisor protocol review-summary --decisions ~/reviews/my_review/reviews/search_review_2026-12-14.decisions.yaml
```

The model reviews the protocol the way an information specialist would, under the PRESS headings (Peer Review of Electronic Search Strategies):

- whether the research questions are fully covered;
- the Boolean structure;
- missing synonyms, spellings and abbreviations;
- the limits and filters;
- each source's query syntax.

Each suggestion comes with a reason and, where possible, the exact YAML change. **Nothing in the protocol changes on its own.**

- **What is sent:** the protocol's title, `research_questions`, blocks, queries and filters, and the exact query each source receives. Once a search has run, what each query returned is sent too (see below). If `seed_check.json` is in `--out`, so are the papers no search found (title, abstract and the seed check's reasons; `--no-missed` leaves them out). Of the records found, only the sampled titles are sent: no abstract, no other field and no full text.
- **What each query returned:** per source, the records of its latest run, how many the source said it has, whether the result cap was hit, whether the query was edited since, and how many of the records contain the query's terms (see [Running the searches](#running-the-searches)). After `dedupe`, also how many of the corpus's records the query found, and how many only it found. With them go 10 titles per query, chosen at random among its latest results (the same runs give the same 10), so the reviewer can see a query that returns off-topic records. `--no-sample` leaves the titles out. The reviewer is told to treat a very large or very small count as a finding.
- **What comes back:** `reviews/search_review_{date}.md`, the report, and beside it `….decisions.yaml`, which lists every suggestion (S1, S2...) as `pending`.
- **Deciding:** in the browser (see [the search review page](web-ui.md#the-search-review-page)) or in the decisions file. Set each `decision` to `accepted` or `rejected`, with a `note` if you like. To take only some of a suggestion's terms, set it to `partial` and each term under `terms` to `accepted` or `rejected`. A suggestion that does not add or remove terms (say, a new query) is yours to make by hand; `applied_change` can record what you changed. Decisions files written before `partial` existed still load.
- **Applying:** `protocol review-apply` shows the change first: each block's terms added and removed, the new version (the last number plus one, or `--version`) and the file's diff. With `--yes` it writes `protocol.yaml`, keeping its comments and key order, keeps the file as it was in the review's run folder (`protocol_before_apply.yaml`) and marks the decisions as applied. It refuses when the protocol's version or blocks changed since the review was made, and says what changed. Nothing is searched: run `papervisor search` and `dedupe` again afterwards.
- **`review-summary`** counts the suggestions accepted, partly accepted, rejected and pending, lists the changes made by hand, and says whether the decisions were applied.
- **What is kept:** a `runs/{timestamp}/` folder (`kind: search_review`) with the model, the effort, the prompt version, the exact text sent and the raw answer. A rerun can give other suggestions, so this answer is the record.
- **`--count`:** OpenAlex is asked for counts only, with the protocol's filters applied. For a suggestion that adds terms to a block: how many more results each term brings to each query that uses the block. For a suggestion that adds a query made of existing blocks: how many results that query has. A count more than 10 times `max_results_per_query` is flagged in the report, since a search would keep only the first `max_results_per_query` of them.
- **Progress:** a line on stderr when the request is sent and when the answer arrives (a review can take a few minutes), and one per count request with `--count`. `--quiet` turns them off.
- **Model and access:** Anthropic's Claude, `claude-opus-5-5` by default (`--model`, `--effort`). Install the `llm` extra and sign in with `ant auth login`, or set `ANTHROPIC_API_KEY`. Each review is a paid API call; `--dry-run` shows exactly what it would send first. If Claude declines a request, the API retries it on a fallback model.

## Running the searches

```bash
# Run every query on every source in the protocol (--source to limit, --dry-run to only print the plan)
papervisor search --protocol path/to/protocol.yaml --out ~/reviews/my_review
```

Each run goes to a new `runs/{timestamp}/` folder under `--out`: the raw responses of every page (`{source}/{query}/page_NNN.json` or `.xml`), the mapped `records.jsonl` per query, and `run.json` with the protocol, the exact queries and parameters sent, counts and any errors. A failing source is recorded and the run carries on; the command then exits with status 1. A response that arrived but could not be read (malformed JSON or XML, arXiv's error entry) is kept as `page_NNN.failed.json` or `.xml`, with API keys and contact details replaced by `***`, and its request is listed in `run.json`. Keep `--out` outside the repository.

While it runs, the search prints its progress to stderr: a line when each query starts on a source and one when it ends, and a line for every request retried after HTTP 429, a server error or a timeout, with the wait.

```text
Run 20261219T101500Z: 21 searches, written to ~/reviews/my_review/runs/20261219T101500Z
[1/21] openalex q1 ...
[1/21] openalex q1 ... 298 records (2 pages)
[2/21] semantic_scholar q1 ...
  semantic_scholar: HTTP 429, retrying in 5 s
[2/21] semantic_scholar q1 ... 112 records (1 page)
```

The summary stays on stdout, so a script that reads it is unaffected; `--quiet` turns the progress lines off. A search stopped with Ctrl-C says which run folder it left: that folder has no `run.json`, and `dedupe` skips it.

A source may match a query more loosely than it reads (word stems, or the words of a quoted phrase near each other). So each search's records are checked against the terms of its query, and the summary warns when most of them lack the terms:

```text
Warning: most records of these searches do not contain the query's terms in the title or abstract. The source matched more loosely than the query reads; nothing was dropped.
  q7/openalex: 2 of 280 records contain a term of block 'behavioral_pairing'
```

- **A record matches** when its title or abstract contains at least one term of every block of the query, as plain text from the start of a word (so a plural matches); case, accents and hyphens are ignored.
- **Records without an abstract** that do not match are counted apart, since the term may be in the abstract the source did not give.
- **The warning** appears when fewer than half of the records that could be checked match, for a search with at least 10 of them. Raw queries are not checked.
- **Nothing is dropped.** The figures of every search are in `run.json` (`term_match` per query, `term_warnings` for the run); you decide whether to tighten the query.

| Source | Access | Notes |
|---|---|---|
| OpenAlex | `OPENALEX_API_KEY` (free key, recommended) | Searches **title and abstract** (`title_and_abstract.search`), not full text. Without a key: a small daily budget per IP and at most 10,000 results per query. |
| Semantic Scholar | `SEMANTIC_SCHOLAR_API_KEY` (optional) | Bulk search, up to 1,000 per request. Without a key requests are often throttled (HTTP 429) and retried. |
| arXiv | none | One request every 3 seconds, as arXiv asks. |
| Publish or Perish (`gscholar_pop`) | none | Google Scholar has no API: export each query from Publish or Perish to CSV and point the query's `pop_csv` at it (relative to the protocol file). Queries without an export are reported as `missing_import`. Rows dated outside `year_from`-`year_to` are left out and counted; rows without a year are kept. |
| Google Scholar through SerpApi (`gscholar_serpapi`) | `SERPAPI_API_KEY` (required; [SerpApi](https://serpapi.com) is a paid service with a free tier) | Each request returns at most 20 results and counts as one search of the plan, so a query costs `max_results` / 20 searches (50 for 1,000 results); cap this source alone with `max_results_per_source: {gscholar_serpapi: 200}` to spend less. Years and language are applied. Scholar gives no DOI, an excerpt in place of the abstract and abbreviated author names. HTTP 429 means the month's or the hour's searches are used up: the query fails and keeps what it has. |

API keys are read from the environment only and are never written to `run.json`. `gscholar_pop` and `gscholar_serpapi` are two ways to the same Google Scholar results: a protocol usually names one of them. `PAPERVISOR_CONTACT_EMAIL`, if set, is sent to OpenAlex as `mailto` and is not recorded either. See [.env.example](../.env.example).

To see what each query returned, per source and after merging:

```bash
papervisor search-status --protocol path/to/protocol.yaml --out ~/reviews/my_review
```

```text
query  openalex      arxiv  in corpus  only this  included/screened
q1     298           12     305        41         12/180 (7%)
q2     13 (was 280)  3 *    16         4          0/0
```

- **Per source:** the records of the latest run that ended well. `(was N)` is the count of the run before it, `*` a query edited since its last run, `cap` one that returned as many records as its cap allows, and `FAILED` one whose latest run failed.
- **In corpus** and **only this:** after `dedupe`, the records the query found and those no other query found, which is what the query adds.
- **Included/screened:** of the query's records with a screening decision, those whose current decision is include.

## Checking the search against known papers

```bash
# Is each paper known to be relevant found by the latest searches? (--fail-on-miss: exit 1 if not)
papervisor protocol check-seeds --protocol path/to/protocol.yaml --out ~/reviews/my_review
```

List the papers you knew to be relevant **before** searching (from an earlier review, an expert, a key paper) under `validation` in the protocol, written like `seeds`. Without that list the `seeds` are checked instead. That check is weaker: a seed you found by reading these very results tests nothing.

Each paper is looked for, by DOI and then by title and year (dedupe's rules), in the latest successful run of every query and source. The report is a table with one row per paper and one column per query and source, then **found by at least one search: N of M**. It is printed and written to `seed_check.md` and `seed_check.json` in `--out`, and ends with a sentence for the methods section. A column whose query was edited since its run is flagged, so you can search again.

For a paper no search found, the report says what it can about why:

- **Blocks:** a block of a query with none of its terms in the paper's title or abstract. Terms are matched as whole words, while the sources also match word stems, so treat this as a lead.
- **Filters:** a year outside `year_from`-`year_to`, or a language other than `language` (OpenAlex only).
- **Result cap:** a query and source that returned `max_results` records may have ranked the paper below the cap.
- **Indexing:** OpenAlex does not have the paper (by DOI or title). With `--lookup`, Semantic Scholar is asked about every missed paper too.
- Otherwise the cause is unknown.

The title, abstract and language come from the corpus (if snowballing added the paper) and from one OpenAlex lookup per missed paper. OpenAlex has some papers without their abstract, many arXiv preprints among them, and the blocks are then checked against the title alone. So a paper still without an abstract is looked up on arXiv (if it has an arXiv DOI, or no DOI) and then on Semantic Scholar, and the first abstract found is used. The search review reads these abstracts from `seed_check.json`. `--offline` skips every lookup. Each lookup prints a line to stderr with the source's answer (`--quiet` turns them off).
