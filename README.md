# papervisor
Papervisor is a modular, open-source pipeline for accelerating systematic literature reviews. It combines automation, NLP, and human-in-the-loop screening to help researchers move from raw academic search results to a curated, thematically structured review — fast and reproducibly.

**Tags:**
`literature-review` `systematic-review` `research` `open-source` `automation` `NLP` `PDF` `academic` `workflow` `bibliometrics` `data-extraction` `python` `web-dashboard`

## 🚀 Main Features (Step-by-Step, User-Guided)
Papervisor is designed as a stepwise, user-in-the-loop workflow. Each step is a command that reads and writes one review folder, so every step can be rerun and audited:

- 📋 **Review protocol**: one YAML file describes the search: sources, years, language, blocks of synonyms, queries and seed papers.
- 🔎 **Searches**: OpenAlex, Semantic Scholar and arXiv are searched directly; Publish or Perish (Google Scholar) exports are imported.
- 🧐 **Search review**: an LLM reviews the search strategy as an information specialist would (PRESS); you decide each suggestion.
- 🎯 **Seed check**: does the search find the papers you knew to be relevant? If not, which block or filter ruled them out.
- 🔄 **Deduplication**: every run merges into one corpus (`corpus.jsonl`) where each work has a stable `record_id`.
- 🌱 **Snowballing**: the references and citations of included papers and seeds are added to the corpus.
- 📥 **Full texts**: PDFs are found and downloaded, or given as a link or a file, and their text is extracted.
- 🌐 **Screening in the browser**: decide at title/abstract and full text, with a history of every decision and the PRISMA 2020 counts.
- 🤖 **LLM second screener**: an LLM screens every title and abstract against the protocol's criteria, next to you; your decision is always the final one.

Each step is transparent and user-driven, so you always know what’s happening and can intervene as needed.

## 🛠️ Installation

Papervisor requires Python 3.12+ and pip. To get started:

```bash
# Clone the repository
git clone https://github.com/yourusername/papervisor.git
cd papervisor

# Install core dependencies
pip install .

# (Recommended) Install development tools and extras
pip install .[dev]

# (Optional) The LLM features, such as the search review
pip install .[llm]
```

- For best results, use a virtual environment (e.g., `python -m venv .venv && source .venv/bin/activate`).
- See the [CI/CD section](#continuous-integration--code-quality) for details on running tests and code quality checks.

## 🧑‍💻 Quick Start User Guide

1. **Write a protocol**: copy [examples/protocol.example.yaml](examples/protocol.example.yaml) and set your sources, blocks and queries. Check it with `papervisor protocol validate`.
2. **Search**: `papervisor search --protocol protocol.yaml --out ~/reviews/my_review`. For Google Scholar, export each query from Publish or Perish as CSV and point the query's `pop_csv` at the file.
3. **Build the corpus**: `papervisor dedupe --protocol protocol.yaml --out ~/reviews/my_review`.
4. **Screen in the browser**: `papervisor web --protocol protocol.yaml --out ~/reviews/my_review`, then open http://127.0.0.1:5000/.
5. **Get full texts and snowball**: `papervisor fulltext` and `papervisor snowball`, then screen the new records.

Keep the review folder (`--out`) outside the repository. For a guided first run with screenshots, see the [tutorial](docs/tutorial.md); the sections below describe each command.

### Review protocols

A protocol file describes a review's search once, so the search can be rerun and audited: sources, year range, language, named blocks of synonyms, the queries that combine them, and seed papers for snowballing. Start from [examples/protocol.example.yaml](examples/protocol.example.yaml); the file can live anywhere.

```bash
# Check the file; every problem is reported with its location
papervisor protocol validate --protocol path/to/protocol.yaml

# Show the exact query each source receives (--source to filter, --json for the run.json form)
papervisor protocol queries --protocol path/to/protocol.yaml
```

Terms in a block are OR-ed and the blocks of a query are AND-ed, written in each source's own syntax (OpenAlex, Semantic Scholar, arXiv, Publish or Perish). Constraints a source cannot apply, such as language on Semantic Scholar and arXiv, are listed as "not applied". Existing `search_queries.yaml` files are accepted too, with their query strings kept as-is.

#### Changing a protocol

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

#### Reviewing the search strategy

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
- **Deciding:** in the browser (see [the search review page](#the-search-review-page)) or in the decisions file. Set each `decision` to `accepted` or `rejected`, with a `note` if you like. To take only some of a suggestion's terms, set it to `partial` and each term under `terms` to `accepted` or `rejected`. A suggestion that does not add or remove terms (say, a new query) is yours to make by hand; `applied_change` can record what you changed. Decisions files written before `partial` existed still load.
- **Applying:** `protocol review-apply` shows the change first: each block's terms added and removed, the new version (the last number plus one, or `--version`) and the file's diff. With `--yes` it writes `protocol.yaml`, keeping its comments and key order, keeps the file as it was in the review's run folder (`protocol_before_apply.yaml`) and marks the decisions as applied. It refuses when the protocol's version or blocks changed since the review was made, and says what changed. Nothing is searched: run `papervisor search` and `dedupe` again afterwards.
- **`review-summary`** counts the suggestions accepted, partly accepted, rejected and pending, lists the changes made by hand, and says whether the decisions were applied.
- **What is kept:** a `runs/{timestamp}/` folder (`kind: search_review`) with the model, the effort, the prompt version, the exact text sent and the raw answer. A rerun can give other suggestions, so this answer is the record.
- **`--count`:** OpenAlex is asked for counts only, with the protocol's filters applied. For a suggestion that adds terms to a block: how many more results each term brings to each query that uses the block. For a suggestion that adds a query made of existing blocks: how many results that query has. A count more than 10 times `max_results_per_query` is flagged in the report, since a search would keep only the first `max_results_per_query` of them.
- **Progress:** a line on stderr when the request is sent and when the answer arrives (a review can take a few minutes), and one per count request with `--count`. `--quiet` turns them off.
- **Model and access:** Anthropic's Claude, `claude-opus-5-5` by default (`--model`, `--effort`). Install the `llm` extra and sign in with `ant auth login`, or set `ANTHROPIC_API_KEY`. Each review is a paid API call; `--dry-run` shows exactly what it would send first. If Claude declines a request, the API retries it on a fallback model.

#### Running the searches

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
| Publish or Perish (`gscholar_pop`) | none | Google Scholar has no API: export each query from Publish or Perish to CSV and point the query's `pop_csv` at it (relative to the protocol file). Queries without an export are reported as `missing_import`. |

API keys are read from the environment only and are never written to `run.json`. `PAPERVISOR_CONTACT_EMAIL`, if set, is sent to OpenAlex as `mailto` and is not recorded either. See [.env.example](.env.example).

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

#### Building the corpus

```bash
# Merge the records of every run in --out into corpus.jsonl (--dry-run to only print the counts)
papervisor dedupe --protocol path/to/protocol.yaml --out ~/reviews/my_review
```

`corpus.jsonl` holds one record per publication, and `corpus.csv` is the same records as a flat table. Records are matched, strongest rule first:

1. **DOI**, after normalisation (case, `https://doi.org/`, `doi:`).
2. **Source id**: the same OpenAlex work, Semantic Scholar paper or arXiv id.
3. **Title and year**: the same title, ignoring case, accents, punctuation and spacing, for titles of at least three words.
4. **Title and first author**: years may differ by one (online-first vs issue year).

Each merged record takes its fields from the most complete source and fills the gaps from the others. `found_by` lists every source, query and run that found it.

- **Preprints:** an arXiv preprint and its published version stay two records, each pointing to the other in `related` (`preprint_of` / `published_as`).
- **Different DOIs** are never merged. Neither are two records already in the corpus. Such pairs are listed as possible duplicates for a person to check.

Rerun `dedupe` after every new search. Records already in the corpus are never dropped, and keep their `record_id` (an id that changed, say once a DOI turned up, is kept in `aliases`), their screening fields and any field another tool added. Running it twice on the same runs gives the same file.

`dedupe` prints a line to stderr for each run it reads and one when the merge starts (`--quiet` turns them off).

`dedupe_report.md` lists the merges between records with different ids (for spot checks), the preprint links and the possible duplicates. `dedupe_report.json` has the same data, with the counts, for tools.

#### Checking the search against known papers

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

#### Screening decisions and PRISMA counts

Screening happens outside papervisor, by people, scripts or agents. Its decisions come back through `import-decisions`:

```bash
# A CSV or JSON-lines file, one decision per row, keyed by record_id
papervisor import-decisions --protocol path/to/protocol.yaml --out ~/reviews/my_review decisions.csv

# Full-text decisions, and who made them when the file does not say
papervisor import-decisions --protocol ... --out ... fulltext.csv --stage full_text --screened-by ana

# PRISMA 2020 counts, printed and written to prisma.json
papervisor prisma --protocol path/to/protocol.yaml --out ~/reviews/my_review
```

Columns use the corpus field names:

| Column | Values |
|---|---|
| `record_id` | Required: a record's id, or one of its `aliases` |
| `screen_decision` | Required: `include`, `exclude` or `borderline` (rows without one are skipped) |
| `screen_stage` | `title_abstract` (default, or `--stage`) or `full_text` |
| `screen_criterion` | The exclusion criterion; PRISMA counts exclusions per criterion |
| `screen_reason`, `criteria_version`, `screened_by` | Free text |
| `human_override` | `true` for a person's decision |

- **Checked first:** the whole file is checked before anything changes. One unknown `record_id` or invalid value, and nothing is imported, with every problem listed by line.
- **Human decisions:** a decision marked `human_override` is only replaced by another human decision (`--force` overrides this).
- **History:** every decision, including replaced ones, stays in `screening_history`.
- **Idempotent:** importing the same file twice changes nothing.
- **Round trip:** `corpus.csv` itself can be edited in a spreadsheet and imported back.

A record's `screen_*` fields show its latest decision at the furthest stage reached, with `screen_stage` saying which.

`prisma.json` is recomputed by `dedupe`, `import-decisions`, `prisma` and `export`. It counts:
- **Identification:** records per source, duplicates removed, records added by snowballing.
- **Screening:** title/abstract screening, with exclusions per criterion, borderline records, and records awaiting a decision.
- **Eligibility:** full texts sought, not retrieved and assessed, with exclusions per criterion.
- **Included:** studies included.

`papervisor export` rewrites `corpus.csv` after another tool has edited `corpus.jsonl`. It also flags invalid screening values (exit status 1) and, with `--to`, writes a copy elsewhere.

#### An LLM as second screener

```bash
# See the prompt, the number of records and a rough cost; nothing is sent
papervisor screen --protocol path/to/protocol.yaml --out ~/reviews/my_review --dry-run

# Try a few records first, then screen the rest (a rerun skips records already answered)
papervisor screen --protocol path/to/protocol.yaml --out ~/reviews/my_review --limit 20
papervisor screen --protocol path/to/protocol.yaml --out ~/reviews/my_review

# Screen in the browser as usual; then look again at the records where you and the LLM disagree
papervisor web --protocol path/to/protocol.yaml --out ~/reviews/my_review

# Agreement, kappa, recall and a draft methods paragraph
papervisor screen-report --protocol path/to/protocol.yaml --out ~/reviews/my_review
```

To try this on a review you already have, follow the [tutorial](docs/tutorial-llm-screener.md), from writing the criteria to reading kappa and recall, for titles and abstracts and then for full texts.

Many reviews have two people screen every record and settle their disagreements. Here one of the two is an LLM, so it adds a check instead of replacing a person: it can catch records excluded too quickly, and it never decides a record. This follows the 2025 position of Cochrane, the Campbell Collaboration, JBI and CEE on AI in evidence synthesis: the reviewers stay accountable for every decision and report the tool's use.

- **Criteria:** list the inclusion and exclusion criteria under `criteria` in the protocol, each a code (`IC1`, `EC2`...) and one sentence (see [the example](examples/protocol.example.yaml)). The LLM screens against that text, and every answer records its `criteria_version`, which changes whenever the wording does.
- **What it answers:** for each record, `include`, `exclude` (naming the exclusion criterion) or `borderline`, with a short reason. It is told to answer `borderline` when unsure, since a wrong exclusion is the costly error. An answer that names no valid criterion is an error, kept in the run and retried by the next run.
- **Where it goes:** into the record's `llm_screen` field, never into the decisions. PRISMA, `screen_decision` and the browser's "To screen" list show only your decisions.
- **What is sent:** each record's title, year, venue and abstract, with the criteria and a fixed instruction. Never a full text, unless you ask for the full-text stage (see [below](#an-llm-as-second-screener-of-full-texts)).
- **What is kept:** a `runs/{timestamp}/` folder (`kind: llm_screening`) with the model, the effort, the prompt and criteria versions, and `responses.jsonl`: per record, the text sent and the answer as received. A rerun can give other answers, so this file is the record.
- **Model and access:** Anthropic's Claude, `claude-opus-5-5` at effort `low` by default (`--model`, `--effort`). Install the `llm` extra and sign in with `ant auth login`, or set `ANTHROPIC_API_KEY`. Each record is a paid API call: `--dry-run` estimates the cost first. `--workers` (default 4) sets how many records are asked about at once.
- **Reruns:** a record is skipped when the same model already answered it from the same text: the same prompt, criteria and record. A record whose text changed (say an abstract found by a later search) is asked again; `--redo` asks for every record. Ctrl-C stops a run: requests not yet sent are dropped, and the answers to those already sent are kept.
- **Reading its answers:** in the browser (`papervisor web`), screening is blind. A record's page says the LLM has answered, but shows the answer only once you have decided at that stage, so it cannot sway you. The "Person and LLM disagree" list then gathers the records where one of you excluded and the other did not (include and borderline count as the same side), for you to look at again; change your decision there if you agree with the LLM. `papervisor web --show-llm` shows the answers at once, for a review that chooses not to screen blind.
- **Reporting it:** `papervisor screen-report` compares the records both of you screened, with include and borderline counted as one side and exclude as the other. It gives percent agreement, Cohen's kappa and the 3×3 table, all on your *first* decision at each stage: made before the LLM's answer was shown, it is your independent judgement, so decisions you change after looking at the disagreements do not inflate the agreement (the report counts them apart). Recall uses your current decisions: of the records you include, how many the LLM let through (and, once you have full-text decisions, how many of your full-text includes it let through at title/abstract). Recall is the figure to watch, since a record the LLM would have excluded is one it would have lost. Answers given against an earlier wording of the criteria are left out of every figure and counted apart; `papervisor screen` asks again for them. It writes `reviews/screening_report_{date}.md` in the review folder, ending with a draft paragraph for your methods section: model, effort, prompt and criteria versions, dates, records screened and the figures. The overview page in the browser shows agreement and recall as you go. `--stage full_text` reports at full text instead.


##### An LLM as second screener of full texts

```bash
# What would be sent, which records cannot be, and a rough cost. Sends nothing.
papervisor screen --protocol path/to/protocol.yaml --out ~/reviews/my_review --stage full_text --dry-run

# Send the full texts. Check first that the papers' licences allow it.
papervisor screen --protocol path/to/protocol.yaml --out ~/reviews/my_review --stage full_text --allow-remote-fulltext
```

At the full-text stage the LLM reads each paper's extracted text and must quote the passages its answer rests on. As at title and abstract, its answer is never a decision: it goes to `llm_screen.full_text` in the record, and yours stay the only ones.

- **Licences:** sending a full text to an online model may break the publisher's licence, even for a paper you may read. `--stage full_text` refuses to send anything without `--allow-remote-fulltext`. There is no exception for open access papers, and no local model.
- **Which records:** those with an extracted text that you did not exclude at title/abstract, including those you have not decided there yet.
- **What is sent:** the paper's title, year and venue, then its whole extracted text with a mark where each page starts, with the criteria and a fixed instruction.
- **Evidence:** an exclusion must quote for the criterion that excludes the paper. An inclusion must quote for each inclusion criterion the paper meets. Each quote names its page.
- **The quote check:** papervisor looks for every quote in the text that was sent, comparing letters and digits only, so line breaks and hyphenation do not matter. A quote that is not there, is on another page, or is too short to tell, flags the answer, and so does a decision without the quote it owes. A flagged answer is kept as it is, with its `flags`: read it with care.
- **Long papers:** a text over 400,000 characters (about 100,000 tokens) loses its references and appendices, from the first such heading in its second half. If it is still too long the record is not screened. What was cut is kept with the answer.
- **Not screened:** listed by the dry run and after a run, never excluded: a record you passed at title/abstract that has no extracted text (no PDF, or a scan), a text extracted before pages were marked (run `papervisor fulltext --reextract`), and a text that is too long.
- **What is kept:** as for titles and abstracts, except that `responses.jsonl` names each text by its path and hash and does not copy it.
- **Tables and figures** are a known limit: extraction often breaks them, so evidence that is only in a table can be missed. Say so in your methods.
- **Reading its answers:** blind, as for titles and abstracts. Once you have decided at full text, the record page shows the LLM's decision with each quote, its page, a link that opens the PDF at that page, and whether the quote was found. A flagged answer says "Check this answer". The "Person and LLM disagree" list covers the full-text stage too.
- **Reporting it:** `papervisor screen-report --stage full_text` gives the same agreement figures, and adds how many answers were flagged, how many texts were cut and which records the LLM could not screen. Its methods paragraph states them, and the limit on tables and figures.

#### Snowballing

```bash
# Follow the references (backward) and citations (forward) of every included record and protocol seed
papervisor snowball --protocol path/to/protocol.yaml --out ~/reviews/my_review --dry-run
papervisor snowball --protocol path/to/protocol.yaml --out ~/reviews/my_review

# Then merge what it found into the corpus, as after a search
papervisor dedupe --protocol path/to/protocol.yaml --out ~/reviews/my_review
```

Seeds are the corpus records whose `screen_decision` is `include` (at any stage), plus the protocol's `seeds`. A protocol seed already in the corpus (same DOI, or same title and year) is expanded as that record. One that is not is looked up and added to the corpus too, so it gets screened.

| Option | Default | |
|---|---|---|
| `--source` | the protocol's OpenAlex and Semantic Scholar, else OpenAlex | Repeat for several |
| `--direction` | `both` | `backward`: the works a seed cites; `forward`: the works citing it |
| `--max-per-record` | 200 | Records per seed, source and direction. OpenAlex keeps the most cited. |
| `--depth` | 1 | Above 1, the new records each level finds are expanded in turn, before anyone screens them |

The usual cycle is depth 1, then screen, then snowball again: each run expands the records included since. Records already in the corpus are never expanded through `--depth`; they are seeds already, or were screened.

Each run is a `runs/{timestamp}/` folder like a search run: the raw responses, `{source}/snowball/records.jsonl`, and `run.json` (`kind: snowball`), which lists every seed with the pages of its lookups, each expansion's count and pages, and any error. As in a search run, a response that could not be read is kept as `page_NNNN.failed.json`. Found records have no `found_by`. Instead, their `snowball` field holds one `{from_record_id, direction, source}` entry per seed that led to them (`seed` for a protocol seed itself). PRISMA counts them as "added by snowballing" unless a search found them too.

- **Lookups:** a seed without the source's id is found by DOI, then arXiv id (Semantic Scholar), then exact title.
- **Withheld lists:** Semantic Scholar has no reference lists for some publishers. Such an expansion is noted in the summary and in `run.json`; OpenAlex usually has the list.
- **Errors:** as with `search`, a failed lookup or expansion is recorded, the run carries on, and the command exits with status 1.

#### Full texts

```bash
# Download the PDFs of records included or borderline at title/abstract, and extract their text
papervisor fulltext --protocol path/to/protocol.yaml --out ~/reviews/my_review --dry-run
papervisor fulltext --protocol path/to/protocol.yaml --out ~/reviews/my_review
```

Each PDF goes to `{out}/fulltext/`, named after its `record_id`, with its text next to it (`.txt`). The text has a form feed (`\f`, as `pdftotext` writes) between two pages, so a passage can be traced to its page. Links are tried cheapest first:
1. the record's open-access link (for HAL, its `/document` too);
2. arXiv;
3. by DOI: OpenAlex, Semantic Scholar, and Unpaywall (only if `PAPERVISOR_CONTACT_EMAIL` is set, since Unpaywall asks for a real address);
4. the record's own page.

A download counts only if it really is a PDF (under 100 MB, arriving within 2 minutes).

| Option | |
|---|---|
| `--select all` | Every record, not only those sought |
| `--record ID` | Only this record (repeatable), even if it has a PDF already |
| `--retry` | Also records whose PDF was not found last time |
| `--reextract` | Download nothing: extract the text of every PDF already there again (or of the `--record` ones). Texts extracted before pages were marked have no `fulltext_pages`; this marks their pages. If a PDF is replaced meanwhile, that record is left as it is. |

The record's fields say what happened:
- **`fulltext_status`:** `extracted` (PDF and text), `retrieved` (a PDF without text, such as a scan), `not_found` (no link anywhere) or `not_retrieved` (links, but none gave a PDF). PRISMA counts the last two as "reports not retrieved".
- **Other fields:** `fulltext_path` and `fulltext_text_path` (relative to `--out`), `fulltext_pages` (the PDF's page count), `fulltext_source` (the link, or `upload`), `fulltext_error` and `fulltext_at`.

A record that already has a PDF keeps it if a new attempt finds none. When nothing is found, give a link or upload the file in the browser.

#### Screening in the browser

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
- **Deciding:** include, exclude or borderline, with an optional criterion (chosen from the protocol's `criteria` when it has them) and reason, at title/abstract, or at full text once the record has its full text (`fulltext_path`). By default the next record to screen opens after each decision.

A decision made here goes through the same path as `import-decisions`: it is checked, kept in `screening_history` (source `web`), marked `human_override` with `--reviewer` as `screened_by`, and `prisma.json` is recomputed. Commands run while the server is up show at once. Commands that write the corpus and the web UI take turns through a lock file (`.corpus.lock`), so neither loses the other's changes. The server listens on this computer only, unless `--host` says otherwise. It also answers only requests addressed to this computer (`localhost`, `127.0.0.1`), to `--host`, or to names given with `--allow-host`, so a web page cannot reach it under another name (DNS rebinding).

##### The start page

```bash
papervisor web --reviews-dir ~/reviews --reviewer "your name"
```

Without `--protocol` and `--out`, `papervisor web` opens on a list of your reviews: the folders of `--reviews-dir` that hold a `protocol.yaml`. The folder is `--reviews-dir`, else the `PAPERVISOR_REVIEWS_DIR` environment variable, else `~/reviews`. It is not remembered between runs, and the list is read from the folders each time.

- **The list** shows each review's title, version, number of records and how many are left to screen. A review whose protocol cannot be read is listed with the reason.
- **Open** makes a review the one the server shows. Its pages and addresses are those of `papervisor web --protocol ... --out ...`, with one more link, "All reviews", to come back.
- **One review at a time:** opening another review switches to it, in every tab. A search started in a review runs on while another is shown.
- **New review** asks for an id, a title and the sources. It creates the folder `--reviews-dir/id` with a starter `protocol.yaml` and opens its Protocol page. The starter holds one block with a placeholder term and one query: replace them, then run the searches on the Search page. The id names the folder and cannot be changed later.
- **Only under the folder:** a review is created only as a new folder directly under `--reviews-dir`. An id that is not letters, digits, `_`, `.` and `-`, or that names a folder that exists, is refused.

##### The protocol page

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

##### The search page

"Search" shows the table of `papervisor search-status`, with every count a link to those records, and runs the searches.

- **Run:** tick the sources and press the button. One job runs the searches, then the merge (`dedupe`), then the seed check (`protocol check-seeds`), through the same code as the commands. If no search ends well, nothing is merged.
- **While it runs:** a line per query and source (waiting, running with the page and records so far, done with its count, or failed with the error), and the retries. The page refreshes by itself, and a reload still shows the running job. One job runs at a time per review; a second start is refused.
- **Stop** ends the job after the request in flight. The run is left without `run.json` and is not merged, as after Ctrl-C on the command line. A job can be stopped while it searches; once the run is written, the merge and the seed check finish.
- **Keys:** the page says which of `OPENALEX_API_KEY`, `SEMANTIC_SCHOLAR_API_KEY` and `PAPERVISOR_CONTACT_EMAIL` the server's environment has, never their values. Set them before starting `papervisor web`.
- **Seed check:** the latest report as a table, with the reasons for each paper not found.
- **Records by query and source:** the records list has a filter for the query and the source that found a record, and "found only by" a query. They combine with the decision filter and the text search, so "to screen, found only by q3" is one link from the table. A count per source links to the records of its run only, since the corpus also keeps the records of earlier runs.

The job's state is kept in memory, and its outcome in `job.json` in the run folder. Stopping the server stops a running job.

##### The search review page

"Search review" lists the reviews in `reviews/`, newest first, each with its decisions counted and whether it was applied. A review opens as one card per suggestion: its PRESS heading, priority, reason and proposed change.

- **Per term:** a suggestion that adds or removes terms has a checkbox per term, with the extra results each term would bring per query when the review was run with `--count`. Tick the terms to take and choose "Accept the ticked terms": all of them is accepted, some is partly accepted. Other suggestions have accept and reject, and a box for what you changed by hand. A suggestion that adds a query shows that query's count on OpenAlex, when the review was run with `--count`.
- **Save decisions** writes the decisions file only, so you can decide over several sittings. The protocol is not touched.
- **Preview:** each block before and after, the new version number (you can change it), the suggestions still pending and the file's diff. Nothing is written until you confirm there.
- **Write the protocol** does what `protocol review-apply --yes` does, through the same code. The page then says the review was applied, and that the searches were edited since their last run.


#### Migrating a project of the older web UI

```bash
papervisor migrate --project data/literature_reviews/my_review --out ~/reviews/my_review
papervisor web --protocol ~/reviews/my_review/protocol.yaml --out ~/reviews/my_review
```

The older web UI kept its projects under `data/literature_reviews/`, listed in `projects_index.yaml`; it has been removed, and `data/` is no longer part of the repository. Migrating turns such a project into a review folder for `papervisor web`. It runs once, into a new empty folder (keep it outside the repository). The old project is not changed. In `--out` you get:
- **A backup:** `legacy/` holds a full copy of the old project. Everything below is taken from it.
- **A protocol:** `protocol.yaml` holds the old queries, with their Publish or Perish exports in `legacy/results`. A query without a `results_file` uses `results/{id}.csv` if it is there.
- **A corpus:** the search and dedupe steps build `corpus.jsonl` from those exports, as for any review. Papers the old UI listed twice become one record.
- **Records found:** each old row (`paper_id` 0, 1, …) is found by its DOI, or by its title and year.
- **Full texts:** each record takes the first usable PDF among its old papers, from `pdfs/manual` first and then `pdfs/automatic`. The text is extracted again, and `fulltext_source` names the file used.
- **Decisions:** old screening actions (include or exclude, set on the text-extraction page) become full-text decisions with source `migration`.

`migration_report.json` lists each old `paper_id` with its `record_id`. It also lists what was not migrated, and why: a PDF that cannot be read, a file name without a paper number, or a query whose export is missing. The command exits with 1 if a query could not be searched or a decision could not be migrated.

---

> 💡 **Want to contribute?**
>
> See [CONTRIBUTING.md](CONTRIBUTING.md) for details on how to participate, the contribution workflow, and our CI/code quality process.

---

## 📊 Feature Comparison: Papervisor vs. Other Tools

Papervisor fills a unique space in the literature review ecosystem by combining open-source transparency, automation, and user-in-the-loop control. Here’s how it compares to other tools:

| Feature / Tool                | Papervisor (OSS) | Publish or Perish (OSS) | Rayyan (Proprietary) | Covidence (Proprietary) | ResearchRabbit (Proprietary) |
|-------------------------------|:----------------:|:----------------------:|:--------------------:|:-----------------------:|:----------------------------:|
| Many reviews, one folder each |       ✅         |           ❌           |         ✅           |           ✅            |             ✅               |
| Web dashboard                 |       ✅         |           ❌           |         ✅           |           ✅            |             ✅               |
| Import CSV search results     |       ✅         |           ✅           |         ✅           |           ✅            |             ✅               |
| Deduplication (auto/suggest)  |       ✅         |           ❌           |         ✅           |           ✅            |             ❌               |
| PDF download automation       |       ✅         |           ❌           |         ❌           |           ❌            |             ❌               |
| Manual PDF upload/fix         |       ✅         |           ❌           |         ✅           |           ✅            |             ❌               |
| Text extraction from PDFs     |       ✅         |           ❌           |         ❌           |           ❌            |             ❌               |
| LLM-powered screening         |   (WIP) 🤖       |           ❌           |         ❌           |           ❌            |             ❌               |
| Bibliometric analytics        |   (Planned) 📊   |           ✅           |         ❌           |           ❌            |             ✅               |
| User-in-the-loop workflow     |       ✅         |           ❌           |         ✅           |           ✅            |             ❌               |
| Open source                   |       ✅         |           ✅           |         ❌           |           ❌            |             ❌               |
| Free to use                   |       ✅         |           ✅           |         ❌           |           ❌            |             ❌               |

*Want to see more features compared? Suggest or track additional features (e.g., advanced analytics, integrations, export formats) by opening an issue or PR!*

**Why Papervisor?**
- 🛠️  100% open source and extensible: no vendor lock-in, full transparency.
- 🧑‍💻  Designed for researchers who want automation but also full control at every step.
- 🔄  Handles the full pipeline: from searches and imports, deduplication, snowballing, PDF download and extraction, to screening and PRISMA counts, and (soon) LLM-powered screening.
- 💸  Free to use, with no paywalls or data lock-in.
- 🧩  Easily integrates with other tools and workflows.

Papervisor is ideal for researchers, labs, and teams who want a transparent, customizable, and automated literature review pipeline—without sacrificing control or paying for proprietary platforms.
